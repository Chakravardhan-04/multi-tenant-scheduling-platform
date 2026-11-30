"""Starts the post-booking Step Functions workflow (confirmation email with retries)."""
import json
import re

import boto3

import audit
import config
from tenancy import require_tenant_id


def start_confirmation(tenant_id, email, booking):
    """Start one execution. Returns "queued", or "unavailable" if it could not be started
    (the caller then falls back to sending directly). The execution name is the booking id,
    so a retried request cannot start a second workflow for the same booking."""
    tenant_id = require_tenant_id(tenant_id)
    name = re.sub(r"[^A-Za-z0-9_-]", "-", f"{tenant_id}-{booking['booking_id']}")[:80]
    sfn = boto3.client("stepfunctions", region_name=config.REGION)
    try:
        sfn.start_execution(stateMachineArn=config.WORKFLOW_ARN, name=name,
                            input=json.dumps({"tenant_id": tenant_id, "email": email, "booking": booking},
                                             default=str))
    except sfn.exceptions.ExecutionAlreadyExists:
        pass
    except Exception as exc:
        audit.log(tenant_id, "WORKFLOW_START_FAILED", "error", {"error": f"{type(exc).__name__}: {exc}"[:300]})
        return "unavailable"
    audit.log(tenant_id, "WORKFLOW_STARTED", "ok", {"booking_id": booking["booking_id"]})
    return "queued"
