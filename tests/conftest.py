import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda", "src"))
os.environ.update(AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", AWS_DEFAULT_REGION="us-east-1",
                  AWS_REGION="us-east-1", ANONYMIZED_TELEMETRY="False")

import config  # noqa: E402
import memory  # noqa: E402

SEED = json.load(open(os.path.join(ROOT, "seed", "tenants.json")))
DAY = "2026-12-01"  # a Tuesday


def _create_tables(d):
    for name, sk in [(config.TENANTS_TABLE, None), (config.CALENDAR_TABLE, "sk"), (config.PREFS_TABLE, "pref_id"),
                     (config.AUDIT_TABLE, "sk")]:
        keys = [{"AttributeName": "tenant_id", "KeyType": "HASH"}]
        attrs = [{"AttributeName": "tenant_id", "AttributeType": "S"}]
        if sk:
            keys.append({"AttributeName": sk, "KeyType": "RANGE"})
            attrs.append({"AttributeName": sk, "AttributeType": "S"})
        d.create_table(TableName=name, KeySchema=keys, AttributeDefinitions=attrs, BillingMode="PAY_PER_REQUEST")


@pytest.fixture(autouse=True)
def aws():
    with mock_aws():
        config.reset_clients()
        memory.reset()
        d = boto3.resource("dynamodb", region_name="us-east-1")
        _create_tables(d)
        for t in SEED["tenants"]:
            d.Table(config.TENANTS_TABLE).put_item(Item=t)
        for p in SEED["preferences"]:
            d.Table(config.PREFS_TABLE).put_item(Item=p)
        yield d
    config.reset_clients()


@pytest.fixture
def cfg():
    return {t["tenant_id"]: t for t in SEED["tenants"]}


# ---- fake Bedrock helpers -------------------------------------------------------------
def tool_use(name, args, uid="t1"):
    return {"output": {"message": {"role": "assistant", "content": [
        {"toolUse": {"toolUseId": uid, "name": name, "input": args}}]}}, "stopReason": "tool_use"}


def text(t):
    return {"output": {"message": {"role": "assistant", "content": [{"text": t}]}}, "stopReason": "end_turn"}


def scripted(steps):
    """steps: list of callables(messages)->response, or plain responses."""
    it = iter(steps)

    def converse(**kw):
        step = next(it)
        return step(kw["messages"]) if callable(step) else step
    return converse
