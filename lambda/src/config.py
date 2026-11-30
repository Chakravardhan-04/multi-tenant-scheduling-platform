"""Runtime configuration (all values come from environment variables set by CDK)."""
import os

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

_resources = {}


def ddb():
    """Lazily created DynamoDB resource (reset_clients() lets tests swap in moto)."""
    if "ddb" not in _resources:
        _resources["ddb"] = boto3.resource("dynamodb", region_name=REGION)
    return _resources["ddb"]


def table(name):
    return ddb().Table(name)


def reset_clients():
    _resources.clear()
