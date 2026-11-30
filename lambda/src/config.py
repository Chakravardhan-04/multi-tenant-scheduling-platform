"""Runtime configuration (all values come from environment variables set by CDK)."""
import os
import threading

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-1")
MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-sonnet-4-6")
TENANTS_TABLE = os.environ.get("TENANTS_TABLE", "mt-tenants")
CALENDAR_TABLE = os.environ.get("CALENDAR_TABLE", "mt-calendar")
PREFS_TABLE = os.environ.get("PREFS_TABLE", "mt-preferences")
AUDIT_TABLE = os.environ.get("AUDIT_TABLE", "mt-audit")
SES_SENDER = os.environ.get("SES_SENDER", "")
WORKFLOW_ARN = os.environ.get("WORKFLOW_ARN", "")  # empty: send the confirmation inline (tests, local)
MAX_ITERATIONS = int(os.environ.get("MAX_ITERATIONS", "6"))
AUDIT_TTL_DAYS = int(os.environ.get("AUDIT_TTL_DAYS", "90"))  # audit rows expire after this many days
MAX_PREFS_PER_TENANT = int(os.environ.get("MAX_PREFS_PER_TENANT", "200"))  # bounds memory per tenant

_resources = {}
_local = threading.local()  # boto3 resources are not thread-safe, so keep one per thread


def ddb():
    """Lazily created DynamoDB resource (reset_clients() lets tests swap in moto)."""
    if getattr(_local, "gen", None) != _resources.get("gen", 0) or not hasattr(_local, "ddb"):
        _local.ddb = boto3.resource("dynamodb", region_name=REGION)
        _local.gen = _resources.get("gen", 0)
    return _local.ddb


def table(name):
    return ddb().Table(name)


def reset_clients():
    _resources["gen"] = _resources.get("gen", 0) + 1
