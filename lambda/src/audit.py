"""Audit log. Partition key is tenant_id, so a tenant's records are physically separate.
Events that cannot be attributed to a valid tenant go to the _UNATTRIBUTED partition."""
import json
import sys
import uuid
from datetime import datetime, timezone

from boto3.dynamodb.conditions import Key

import config
from tenancy import require_tenant_id

UNATTRIBUTED = "_UNATTRIBUTED"


def log(tenant_id, event, outcome="ok", detail=None):
    """Write one audit record. Never raises: a logging failure must not break a booking,
    but it is printed to CloudWatch."""
    try:
        pk = require_tenant_id(tenant_id)
    except Exception:
        # Guardrail: events without a valid tenant go to the _UNATTRIBUTED partition,
        # never to a partition named by an unvalidated id.
        pk = UNATTRIBUTED
    moment = datetime.now(timezone.utc)
    now = moment.isoformat()
    record = {
        "tenant_id": pk,
        "sk": f"{now}#{uuid.uuid4().hex[:8]}",
        "event": event,
        "outcome": outcome,
        "detail": json.dumps(detail or {}, default=str)[:2000],
        # DynamoDB TTL attribute (epoch seconds): keeps audit growth bounded per tenant.
        "expires_at": int(moment.timestamp()) + config.AUDIT_TTL_DAYS * 86400,
    }
    print("AUDIT " + json.dumps(record))
    try:
        config.table(config.AUDIT_TABLE).put_item(Item=record)
    except Exception as exc:  # pragma: no cover
        print(f"AUDIT_WRITE_FAILED {type(exc).__name__}: {exc}", file=sys.stderr)
    return record


def list_records(tenant_id, limit=50):
    tenant_id = require_tenant_id(tenant_id)
    resp = config.table(config.AUDIT_TABLE).query(
        KeyConditionExpression=Key("tenant_id").eq(tenant_id),
        ScanIndexForward=False,
        Limit=limit,
    )
    return resp["Items"]
