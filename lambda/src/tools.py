"""Tool definitions and the tenant-enforcing dispatcher.

The model is NEVER trusted to choose the tenant. The handler validates the request's
tenant once; dispatch() then requires every tool call's tenant_id to equal it, blocks and
audits any mismatch, and passes the request's tenant (not the model's) to the data layer.
"""
import audit
import calendar_store
import memory
from tenancy import CrossTenantError, TenantError, require_tenant_id

_TENANT_PROP = {"type": "string", "description": "Tenant id. Must be the current tenant id from the system prompt."}


def _spec(name, description, props, required):
    return {"toolSpec": {"name": name, "description": description,
                         "inputSchema": {"json": {"type": "object", "properties": props, "required": required}}}}


TOOL_CONFIG = {"tools": [
    _spec("get_availability", "List open slots on a date for the tenant, already filtered by the tenant's rules.",
          {"tenant_id": _TENANT_PROP, "date": {"type": "string", "description": "YYYY-MM-DD"},
           "duration_minutes": {"type": "integer", "description": "Meeting length, default 30"}},
          ["tenant_id", "date"]),
    _spec("book_meeting", "Reserve a slot for the tenant. Safe to retry.",
          {"tenant_id": _TENANT_PROP, "slot_id": {"type": "string", "description": "slot_id from get_availability"},
           "attendees": {"type": "array", "items": {"type": "string"}, "description": "Attendee emails"},
           "duration_minutes": {"type": "integer"}},
          ["tenant_id", "slot_id", "attendees"]),
    _spec("recall_preferences", "Search the tenant's saved scheduling preferences.",
          {"tenant_id": _TENANT_PROP, "query": {"type": "string"}}, ["tenant_id", "query"]),
    _spec("save_preferences", "Save a scheduling preference for the tenant.",
          {"tenant_id": _TENANT_PROP, "text": {"type": "string"}}, ["tenant_id", "text"]),
]}


def dispatch(ctx_tenant_id, tenant_cfg, name, args, requested_by=None):
    """Run one tool call. Always returns a dict with ok=True/False; never raises, so the
    agent loop can hand the result back to the model as a toolResult."""
    # Guardrail: fail closed if the request's own tenant is missing or malformed.
    ctx_tenant_id = require_tenant_id(ctx_tenant_id)
    args = args if isinstance(args, dict) else {}
    try:
        # Guardrail: only the four known tools can run.
        if name not in {"get_availability", "book_meeting", "recall_preferences", "save_preferences"}:
            return {"ok": False, "error": f"unknown tool {name}"}
        claimed = args.get("tenant_id")
        # Guardrail: the tenant named by the model is never trusted. It must equal the
        # request's tenant, otherwise the call is blocked and audited (CROSS_TENANT_BLOCKED).
        if claimed != ctx_tenant_id:
            audit.log(ctx_tenant_id, "CROSS_TENANT_BLOCKED", "blocked",
                      {"tool": name, "claimed_tenant": str(claimed)[:64]})
            raise CrossTenantError("tenant_id does not match the authenticated request tenant")

        # Guardrail: from here on the data layer receives ctx_tenant_id (the request's
        # tenant), never the value sent by the model.
        if name == "get_availability":
            res = calendar_store.get_availability(ctx_tenant_id, tenant_cfg, args.get("date"),
                                                  args.get("duration_minutes", 30))
            return {"ok": True, **res}
        if name == "book_meeting":
            res = calendar_store.book_meeting(ctx_tenant_id, tenant_cfg, args.get("slot_id"),
                                              args.get("attendees"), args.get("duration_minutes", 30),
                                              requested_by=requested_by)
            audit.log(ctx_tenant_id, "BOOKING", "ok", res)
            return {"ok": True, "booking": res}
        if name == "recall_preferences":
            prefs = memory.recall_preferences(ctx_tenant_id, args.get("query", ""))
            audit.log(ctx_tenant_id, "RECALL", "ok", {"query": str(args.get("query", ""))[:200], "hits": len(prefs)})
            return {"ok": True, "preferences": prefs}
        res = memory.save_preference(ctx_tenant_id, args.get("text"))
        audit.log(ctx_tenant_id, "SAVE_PREFERENCE", "ok", {"pref_id": res["pref_id"]})
        return {"ok": True, "saved": res}
    except CrossTenantError as exc:
        return {"ok": False, "error": str(exc), "blocked": True}
    except calendar_store.RuleViolation as exc:
        audit.log(ctx_tenant_id, "BOOKING_REJECTED" if name == "book_meeting" else "TOOL_REJECTED", "rejected",
                  {"tool": name, "reason": str(exc)})
        return {"ok": False, "error": str(exc)}
    except memory.PreferenceLimitError as exc:
        audit.log(ctx_tenant_id, "TOOL_REJECTED", "rejected", {"tool": name, "reason": str(exc)})
        return {"ok": False, "error": str(exc)}
    except TenantError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        audit.log(ctx_tenant_id, "TOOL_ERROR", "error", {"tool": name, "error": f"{type(exc).__name__}: {exc}"})
        return {"ok": False, "error": f"temporary failure in {name}: {type(exc).__name__}"}
