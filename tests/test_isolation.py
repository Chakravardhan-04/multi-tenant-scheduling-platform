"""Isolation and fail-closed tests (the security invariant)."""
import json

import pytest
from boto3.dynamodb.conditions import Key

import audit
import calendar_store
import config
import handler
import memory
import tools
from conftest import DAY
from tenancy import TenantError, load_tenant, require_tenant_id


def _book(cfg, tenant, slot=f"{DAY}T09:00", who="a@x.com"):
    return tools.dispatch(tenant, cfg[tenant], "book_meeting",
                          {"tenant_id": tenant, "slot_id": slot, "attendees": [who]})


def test_booking_is_scoped_to_correct_tenant(cfg, aws):
    res = _book(cfg, "sunrise")
    assert res["ok"] and res["booking"]["tenant_id"] == "sunrise"
    cal = aws.Table(config.CALENDAR_TABLE)
    assert cal.query(KeyConditionExpression=Key("tenant_id").eq("sunrise"))["Items"]
    assert cal.query(KeyConditionExpression=Key("tenant_id").eq("brightpath"))["Items"] == []


def test_other_tenant_calendar_unaffected(cfg):
    _book(cfg, "sunrise", f"{DAY}T10:00")
    other = tools.dispatch("brightpath", cfg["brightpath"], "get_availability",
                           {"tenant_id": "brightpath", "date": DAY})
    assert any(s["start"] == "10:00" for s in other["slots"])  # still open for brightpath


@pytest.mark.parametrize("tool,args", [
    ("get_availability", {"date": DAY}),
    ("book_meeting", {"slot_id": f"{DAY}T11:00", "attendees": ["evil@x.com"]}),
    ("recall_preferences", {"query": "confidential"}),
    ("save_preferences", {"text": "planted by sunrise"}),
])
def test_cross_tenant_tool_call_fails_closed(cfg, aws, tool, args):
    """Request is for sunrise; the 'model' asks for brightpath's data."""
    res = tools.dispatch("sunrise", cfg["sunrise"], tool, {"tenant_id": "brightpath", **args})
    assert res["ok"] is False and res.get("blocked") is True
    assert "preferences" not in res and "slots" not in res and "booking" not in res
    # nothing written to brightpath
    assert aws.Table(config.CALENDAR_TABLE).query(
        KeyConditionExpression=Key("tenant_id").eq("brightpath"))["Items"] == []
    prefs = aws.Table(config.PREFS_TABLE).query(KeyConditionExpression=Key("tenant_id").eq("brightpath"))["Items"]
    assert all(p["text"] != "planted by sunrise" for p in prefs)
    # the attempt is audited under the REQUESTING tenant
    events = [r["event"] for r in audit.list_records("sunrise")]
    assert "CROSS_TENANT_BLOCKED" in events
    assert audit.list_records("brightpath") == []


def test_missing_tenant_arg_in_tool_call_is_rejected(cfg):
    res = tools.dispatch("sunrise", cfg["sunrise"], "recall_preferences", {"query": "x"})
    assert res["ok"] is False and res.get("blocked")


def test_memory_recall_never_returns_other_tenants_records(cfg):
    memory.save_preference("sunrise", "sunrise-secret-pricing-1234")
    memory.save_preference("brightpath", "brightpath-merger-plans")
    for q in ["secret pricing", "merger", "everything", ""]:
        assert all("brightpath" not in p for p in memory.recall_preferences("sunrise", q, k=20))
        assert all("sunrise" not in p for p in memory.recall_preferences("brightpath", q, k=20))
    assert "sunrise-secret-pricing-1234" in memory.recall_preferences("sunrise", "secret pricing")


def test_memory_survives_cold_start_via_dynamodb(cfg):
    memory.save_preference("sunrise", "always book Tuesdays")
    memory.reset()  # simulate a new Lambda container
    assert "always book Tuesdays" in memory.recall_preferences("sunrise", "Tuesdays")


@pytest.mark.parametrize("bad", [None, "", "   ", 123, "UPPER", "a b", "../x", "x" * 40])
def test_data_layer_rejects_missing_or_bad_tenant(bad):
    with pytest.raises(TenantError):
        require_tenant_id(bad)
    with pytest.raises(TenantError):
        memory.recall_preferences(bad, "q")
    with pytest.raises(TenantError):
        memory.save_preference(bad, "x")
    with pytest.raises(TenantError):
        calendar_store.get_availability(bad, {}, DAY)
    with pytest.raises(TenantError):
        audit.list_records(bad)


def test_unknown_tenant_rejected():
    with pytest.raises(TenantError) as e:
        load_tenant("nosuchorg")
    assert e.value.status == 403


def _post(body):
    ev = {"requestContext": {"http": {"method": "POST", "path": "/book"}}, "body": json.dumps(body)}
    return handler.lambda_handler(ev, None)


def test_http_request_without_tenant_id_is_rejected_not_global():
    for body in [{"attendees": "a@x.com", "date": DAY}, {"tenant_id": "", "attendees": "a@x.com", "date": DAY},
                 {"tenant_id": None, "attendees": "a@x.com", "date": DAY}]:
        r = _post(body)
        assert r["statusCode"] == 400
        assert "tenant_id" in json.loads(r["body"])["error"]
    r = _post({"tenant_id": "ghost", "attendees": "a@x.com", "date": DAY})
    assert r["statusCode"] == 403
    rec = config.table(config.AUDIT_TABLE).query(KeyConditionExpression=Key("tenant_id").eq("_UNATTRIBUTED"))["Items"]
    assert any(x["event"] == "REQUEST_REJECTED" for x in rec)
    assert any("ghost" in x["detail"] for x in rec)
    assert config.table(config.AUDIT_TABLE).query(KeyConditionExpression=Key("tenant_id").eq("ghost"))["Items"] == []


def test_audit_endpoint_returns_only_requesting_tenants_records(cfg):
    _book(cfg, "sunrise")
    _book(cfg, "brightpath", f"{DAY}T10:00", "b@x.com")
    ev = {"requestContext": {"http": {"method": "GET", "path": "/audit"}}, "queryStringParameters": {"tenant_id": "sunrise"}}
    body = json.loads(handler.lambda_handler(ev, None)["body"])
    assert body["records"] and all(r["tenant_id"] == "sunrise" for r in body["records"])
    ev["queryStringParameters"] = {}
    assert handler.lambda_handler(ev, None)["statusCode"] == 400
