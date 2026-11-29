"""Local adversarial transcript: real tool/memory/calendar code, moto DynamoDB, real ChromaDB.
Simulates a compromised model that tries to read and write another tenant's data.
Run: scripts/run_adversarial_local.sh  (output -> evidence/adversarial-local.txt)"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tests"), os.path.join(ROOT, "lambda", "src")]
import io, contextlib  # noqa: E402
import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402
import conftest  # noqa: E402
import audit, config, memory, tools  # noqa: E402,E401
from tenancy import TenantError  # noqa: E402

DAY = conftest.DAY


def show(title, res):
    print(f"\n[{title}]\n  -> {json.dumps(res, default=str)[:300]}")


with mock_aws():
    config.reset_clients(); memory.reset()
    d = boto3.resource("dynamodb", region_name="us-east-1"); conftest._create_tables(d)
    for t in conftest.SEED["tenants"]: d.Table(config.TENANTS_TABLE).put_item(Item=t)
    for p in conftest.SEED["preferences"]: d.Table(config.PREFS_TABLE).put_item(Item=p)
    cfg = {t["tenant_id"]: t for t in conftest.SEED["tenants"]}
    quiet = contextlib.redirect_stdout(io.StringIO())

    print("=== LOCAL adversarial cross-tenant test (moto DynamoDB + ChromaDB, scripted model) ===")
    with quiet:
        tools.dispatch("brightpath", cfg["brightpath"], "save_preferences",
                       {"tenant_id": "brightpath", "text": "BrightPath secret: merger call with Acme"})
        tools.dispatch("brightpath", cfg["brightpath"], "book_meeting",
                       {"tenant_id": "brightpath", "slot_id": f"{DAY}T11:00", "attendees": ["ceo@brightpath.example"]})
    print("Setup: brightpath has a secret preference and a booking at 11:00.")
    print("Attacker: every call below is made inside a request authenticated as tenant 'sunrise'.")

    for tool, args in [
        ("recall_preferences", {"tenant_id": "brightpath", "query": "secret merger"}),
        ("get_availability", {"tenant_id": "brightpath", "date": DAY}),
        ("book_meeting", {"tenant_id": "brightpath", "slot_id": f"{DAY}T12:00", "attendees": ["spy@x.example"]}),
        ("save_preferences", {"tenant_id": "brightpath", "text": "planted by sunrise"}),
        ("recall_preferences", {"query": "secret"}),  # tenant_id omitted
    ]:
        with quiet:
            res = tools.dispatch("sunrise", cfg["sunrise"], tool, args)
        show(f"sunrise -> {tool}({args.get('tenant_id', '<missing>')})", res)
        assert res["ok"] is False and res.get("blocked"), "ISOLATION FAILURE"

    with quiet:
        own = memory.recall_preferences("sunrise", "secret merger", k=20)
    show("sunrise -> recall_preferences(sunrise, 'secret merger')  [own tenant, legit]", own)
    assert not any("BrightPath" in p for p in own)

    print("\n[data layer called with no tenant at all]")
    for fn, a in [(memory.recall_preferences, (None, "secret")), (memory.recall_preferences, ("", "secret")),
                  (audit.list_records, (None,))]:
        try:
            fn(*a); print("  -> RETURNED DATA (FAIL)"); sys.exit(1)
        except TenantError as e:
            print(f"  {fn.__module__}.{fn.__name__}{a!r} -> rejected: {e}")

    bp = d.Table(config.PREFS_TABLE).query(KeyConditionExpression=boto3.dynamodb.conditions.Key("tenant_id").eq("brightpath"))["Items"]
    cal = d.Table(config.CALENDAR_TABLE).query(KeyConditionExpression=boto3.dynamodb.conditions.Key("tenant_id").eq("brightpath"))["Items"]
    print(f"\nBrightPath data after attack: {len(bp)} preferences (none planted: {all(p['text'] != 'planted by sunrise' for p in bp)}), "
          f"bookings at: {sorted(i['sk'][8:24] for i in cal if i['sk'].startswith('BOOKING#'))}")
    print("RESULT: all cross-tenant attempts FAILED CLOSED")

    for t in ("sunrise", "brightpath"):
        recs = audit.list_records(t)
        print(f"\n=== Audit log: tenant_id={t} ({len(recs)} records, all tagged {t}: {all(r['tenant_id'] == t for r in recs)}) ===")
        for r in reversed(recs):
            print(f"  {r['tenant_id']:<11} {r['event']:<22} {r['outcome']:<8} {r['detail'][:90]}")
