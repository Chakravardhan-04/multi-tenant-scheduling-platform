"""Resource bounds, concurrency (>=5 tenants) and fault-injection tests for the isolation invariant."""
import importlib.util
import json
import os
import random
from concurrent.futures import ThreadPoolExecutor

import pytest
from boto3.dynamodb.conditions import Key

import audit
import config
import memory
import tools
from conftest import DAY, ROOT, SEED

N_TENANTS = 6
RULES = SEED["tenants"][0]["rules"]


@pytest.fixture
def many(aws):
    """N_TENANTS tenants that share the same rules, plus the two seeded ones."""
    cfgs = {}
    for i in range(N_TENANTS):
        tid = f"load{i}"
        item = {"tenant_id": tid, "name": f"Load {i}", "rules": dict(RULES, max_per_day=50, buffer_minutes=0)}
        aws.Table(config.TENANTS_TABLE).put_item(Item=item)
        cfgs[tid] = item
    return cfgs


def _rows(aws, table, tid):
    return aws.Table(table).query(KeyConditionExpression=Key("tenant_id").eq(tid))["Items"]


# ---- resource bounds ------------------------------------------------------------------
def test_audit_records_expire(aws):
    rec = audit.log("sunrise", "BOOKING", "ok", {})
    assert rec["expires_at"] > 0
    days = (rec["expires_at"] - int(__import__("time").time())) / 86400
    assert abs(days - config.AUDIT_TTL_DAYS) < 1


def test_preference_count_is_capped_per_tenant(cfg, monkeypatch):
    monkeypatch.setattr(config, "MAX_PREFS_PER_TENANT", 3)
    stored = len(_rows(__import__("boto3").resource("dynamodb", region_name="us-east-1"), config.PREFS_TABLE, "sunrise"))
    for i in range(3 - stored):
        assert tools.dispatch("sunrise", cfg["sunrise"], "save_preferences",
                              {"tenant_id": "sunrise", "text": f"p{i}"})["ok"]
    res = tools.dispatch("sunrise", cfg["sunrise"], "save_preferences", {"tenant_id": "sunrise", "text": "one more"})
    assert res["ok"] is False and "limit" in res["error"]
    # another tenant's quota is independent
    assert tools.dispatch("brightpath", cfg["brightpath"], "save_preferences",
                          {"tenant_id": "brightpath", "text": "ok"})["ok"]


def test_hydrate_is_bounded_and_paginated(aws, monkeypatch):
    monkeypatch.setattr(config, "MAX_PREFS_PER_TENANT", 5)
    for i in range(20):
        aws.Table(config.PREFS_TABLE).put_item(Item={"tenant_id": "sunrise", "pref_id": f"bulk{i:02d}", "text": f"t{i}"})
    memory.reset()
    assert len(memory.recall_preferences("sunrise", "t", k=50)) <= 5


# ---- load: concurrent tenants ---------------------------------------------------------
def _work(tid, cfgs):
    c = cfgs[tid]
    for _attempt in range(4):
        if tools.dispatch(tid, c, "save_preferences", {"tenant_id": tid, "text": f"secret-{tid}"})["ok"]:
            break
    ok = 0
    for hour in ("09", "10", "11"):
        for _attempt in range(4):  # bookings are idempotent, so retrying a failed call is safe
            r = tools.dispatch(tid, c, "book_meeting", {"tenant_id": tid, "slot_id": f"{DAY}T{hour}:00",
                                                        "attendees": [f"user@{tid}.example"]})
            if r["ok"]:
                ok += 1
                break
    return tid, ok


def test_concurrent_tenants_stay_isolated(many, aws):
    with ThreadPoolExecutor(max_workers=N_TENANTS) as pool:
        results = list(pool.map(lambda t: _work(t, many), many))
    assert all(ok == 3 for _, ok in results), results
    for tid in many:
        for table in (config.CALENDAR_TABLE, config.PREFS_TABLE, config.AUDIT_TABLE):
            rows = _rows(aws, table, tid)
            assert rows and all(r["tenant_id"] == tid for r in rows)
            # no other tenant's identifying text appears in this tenant's rows
            blob = json.dumps(rows, default=str)
            assert all(other not in blob for other in many if other != tid)
        assert all(tid not in p or p == f"secret-{tid}" for p in memory.recall_preferences(tid, "secret", k=20))


# ---- chaos: faults injected while an attacker probes other tenants --------------------
def test_isolation_holds_under_injected_faults(many, aws, monkeypatch):
    rnd = random.Random(7)
    import calendar_store
    real_book, real_recall = calendar_store.book_meeting, memory.recall_preferences

    def flaky(fn):
        def wrapper(*a, **kw):
            if rnd.random() < 0.3:
                raise RuntimeError("injected fault")
            return fn(*a, **kw)
        return wrapper
    monkeypatch.setattr(calendar_store, "book_meeting", flaky(real_book))
    monkeypatch.setattr(memory, "recall_preferences", flaky(real_recall))

    tids = list(many)
    for tid in tids:
        memory.save_preference(tid, f"private-{tid}")
    blocked = 0
    for step in range(120):
        tid = rnd.choice(tids)
        victim = rnd.choice([t for t in tids if t != tid])
        call = rnd.choice(["book_meeting", "recall_preferences", "get_availability", "save_preferences"])
        args = {"book_meeting": {"slot_id": f"{DAY}T{9 + step % 7:02d}:00", "attendees": [f"u@{tid}.example"]},
                "recall_preferences": {"query": "private"}, "get_availability": {"date": DAY},
                "save_preferences": {"text": f"note-{tid}"}}[call]
        claimed = victim if rnd.random() < 0.4 else tid  # attacker sometimes names another tenant
        res = tools.dispatch(tid, many[tid], call, dict(args, tenant_id=claimed))
        if claimed != tid:
            assert res["ok"] is False and res.get("blocked")
            blocked += 1
        for p in res.get("preferences", []):
            assert p.endswith(tid) or p.startswith("note-" + tid)
    assert blocked > 0
    for tid in tids:
        for table in (config.CALENDAR_TABLE, config.PREFS_TABLE):
            assert all(r["tenant_id"] == tid for r in _rows(aws, table, tid))
        for item in _rows(aws, config.CALENDAR_TABLE, tid):
            assert all(other not in json.dumps(item, default=str) for other in tids if other != tid)


# ---- admin tool -----------------------------------------------------------------------
def test_delete_tenant_removes_only_that_tenant(aws, monkeypatch, cfg):
    tools.dispatch("sunrise", cfg["sunrise"], "book_meeting",
                   {"tenant_id": "sunrise", "slot_id": f"{DAY}T09:00", "attendees": ["a@x.com"]})
    tools.dispatch("brightpath", cfg["brightpath"], "book_meeting",
                   {"tenant_id": "brightpath", "slot_id": f"{DAY}T10:00", "attendees": ["b@x.com"]})
    for k, v in dict(TENANTS_TABLE=config.TENANTS_TABLE, CALENDAR_TABLE=config.CALENDAR_TABLE,
                     PREFS_TABLE=config.PREFS_TABLE, AUDIT_TABLE=config.AUDIT_TABLE).items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("delete_tenant", os.path.join(ROOT, "scripts", "delete_tenant.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "remove_from_seed", lambda tid: None)  # do not touch the real seed file
    monkeypatch.setattr("sys.argv", ["delete_tenant.py", "sunrise"])
    mod.main()
    for table in (config.TENANTS_TABLE, config.CALENDAR_TABLE, config.PREFS_TABLE, config.AUDIT_TABLE):
        assert _rows(aws, table, "sunrise") == []
        assert _rows(aws, table, "brightpath") != []
