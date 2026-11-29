"""API Gateway HTTP API entry point.
  GET  /            the web form
  POST /book        run the scheduling agent for one tenant
  GET  /audit       audit records for ?tenant_id=
"""
import json
import os
import re
from datetime import datetime

import boto3

import agent
import audit
import config
from tenancy import TenantError, load_tenant

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _resp(status, body, content_type="application/json"):
    return {"statusCode": status, "headers": {"content-type": content_type},
            "body": body if isinstance(body, str) else json.dumps(body, default=str)}


def _send_email(tenant_id, tenant_cfg, to_addr, booking):
    if not config.SES_SENDER or not to_addr:
        audit.log(tenant_id, "EMAIL_SKIPPED", "skipped", {"reason": "no sender or recipient configured"})
        return "skipped"
    try:
        boto3.client("ses", region_name=config.REGION).send_email(
            Source=config.SES_SENDER, Destination={"ToAddresses": [to_addr]},
            Message={"Subject": {"Data": f"Booking confirmed: {tenant_cfg.get('name', tenant_id)}"},
                     "Body": {"Text": {"Data": (
                         f"Your meeting is booked.\nOrganization: {tenant_cfg.get('name', tenant_id)}\n"
                         f"Start: {booking['start']}\nDuration: {booking['duration_minutes']} minutes\n"
                         f"Attendees: {', '.join(booking['attendees'])}\nReference: {booking['booking_id']}\n")}}})
        audit.log(tenant_id, "EMAIL_SENT", "ok", {"to": to_addr, "booking_id": booking["booking_id"]})
        return "sent"
    except Exception as exc:
        audit.log(tenant_id, "EMAIL_FAILED", "error", {"error": f"{type(exc).__name__}: {exc}"[:300]})
        return "failed"


def _book(body):
    # 1. Guardrail: tenant must be present, well-formed, and known. Reject otherwise.
    try:
        tenant_cfg = load_tenant(body.get("tenant_id"))
    except TenantError as exc:
        # Never write into a partition named by an unvalidated id; keep the claim as detail only.
        audit.log(None, "REQUEST_REJECTED", "rejected",
                  {"reason": str(exc), "status": exc.status, "claimed_tenant": str(body.get("tenant_id"))[:64]})
        return _resp(exc.status, {"error": str(exc)})
    tenant_id = tenant_cfg["tenant_id"]

    # 2. Validate the rest of the form.
    attendees = body.get("attendees")
    if isinstance(attendees, str):
        attendees = [a.strip() for a in attendees.split(",") if a.strip()]
    date = body.get("date")
    email = body.get("email") or ""
    try:
        duration = int(body.get("duration_minutes", 30))
    except (TypeError, ValueError):
        return _resp(400, {"error": "duration_minutes must be a number"})
    if not isinstance(attendees, list) or not attendees or not all(_EMAIL_RE.match(str(a)) for a in attendees):
        return _resp(400, {"error": "attendees must be one or more valid email addresses"})
    if not isinstance(date, str) or not _DATE_RE.match(date):
        return _resp(400, {"error": "date must be YYYY-MM-DD"})
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return _resp(400, {"error": "date is not a valid calendar date"})
    if email and not _EMAIL_RE.match(email):
        return _resp(400, {"error": "email is not valid"})

    # 3. Run the agent scoped to this tenant.
    request = {"attendees": attendees, "duration_minutes": duration, "preferred_date": date,
               "notes": str(body.get("notes", ""))[:500]}
    audit.log(tenant_id, "REQUEST_ACCEPTED", "ok", {"date": date, "attendees": len(attendees)})
    result = agent.run_agent(tenant_id, tenant_cfg, request, requested_by=email)
    result["tenant_id"] = tenant_id
    if result.get("status") == "booked":
        result["email"] = _send_email(tenant_id, tenant_cfg, email, result["booking"])
    return _resp(200, result)


def lambda_handler(event, context):
    http = event.get("requestContext", {}).get("http", {})
    method, path = http.get("method", ""), http.get("path", "")
    try:
        if method == "GET" and path == "/":
            with open(os.path.join(_HERE, "index.html"), encoding="utf-8") as f:
                return _resp(200, f.read(), "text/html; charset=utf-8")
        if method == "GET" and path == "/audit":
            tid = (event.get("queryStringParameters") or {}).get("tenant_id")
            tenant_cfg = load_tenant(tid)
            return _resp(200, {"tenant_id": tenant_cfg["tenant_id"],
                               "records": audit.list_records(tenant_cfg["tenant_id"])})
        if method == "POST" and path == "/book":
            try:
                body = json.loads(event.get("body") or "{}")
            except json.JSONDecodeError:
                return _resp(400, {"error": "body must be JSON"})
            if not isinstance(body, dict):
                return _resp(400, {"error": "body must be a JSON object"})
            return _book(body)
        return _resp(404, {"error": "not found"})
    except TenantError as exc:
        return _resp(exc.status, {"error": str(exc)})
    except Exception as exc:
        print(f"UNHANDLED {type(exc).__name__}: {exc}")
        return _resp(500, {"error": "internal error"})
