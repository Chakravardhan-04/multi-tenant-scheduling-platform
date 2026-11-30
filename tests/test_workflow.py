"""Step Functions post-booking workflow: starter, idempotency, fallback, tenant checks."""
import json

import boto3
import pytest

import audit
import config
import handler
import notify
import workflow
from tenancy import TenantError

BOOKING = {"booking_id": "bk123", "start": "2026-12-01T09:00", "duration_minutes": 30, "attendees": ["a@x.com"]}


@pytest.fixture
def state_machine(monkeypatch):
    iam = boto3.client("iam", region_name="us-east-1")
    role = iam.create_role(RoleName="r", AssumeRolePolicyDocument="{}")["Role"]["Arn"]
    sfn = boto3.client("stepfunctions", region_name="us-east-1")
    definition = json.dumps({"StartAt": "P", "States": {"P": {"Type": "Pass", "End": True}}})
    arn = sfn.create_state_machine(name="sm", definition=definition, roleArn=role)["stateMachineArn"]
    monkeypatch.setattr(config, "WORKFLOW_ARN", arn)
    return sfn, arn


def _events(tenant_id):
    return [r["event"] for r in audit.list_records(tenant_id)]


def test_start_confirmation_queues_and_is_idempotent(state_machine):
    sfn, arn = state_machine
    assert workflow.start_confirmation("sunrise", "me@x.com", BOOKING) == "queued"
    assert workflow.start_confirmation("sunrise", "me@x.com", BOOKING) == "queued"
    assert len(sfn.list_executions(stateMachineArn=arn)["executions"]) == 1
    assert "WORKFLOW_STARTED" in _events("sunrise")


def test_start_confirmation_rejects_missing_tenant(state_machine):
    with pytest.raises(TenantError):
        workflow.start_confirmation(None, "me@x.com", BOOKING)


def test_falls_back_to_inline_email_when_workflow_cannot_start(monkeypatch):
    monkeypatch.setattr(config, "WORKFLOW_ARN", "arn:aws:states:us-east-1:123456789012:stateMachine:missing")
    monkeypatch.setattr(config, "SES_SENDER", "s@x.com")
    sent = []
    monkeypatch.setattr(notify, "send_confirmation", lambda *a: sent.append(a))
    cfg = {"name": "Sunrise"}
    assert handler._send_email("sunrise", cfg, "me@x.com", BOOKING) == "sent"
    assert sent
    assert "WORKFLOW_START_FAILED" in _events("sunrise")


def test_notify_rejects_unknown_and_missing_tenant():
    with pytest.raises(TenantError):
        notify.lambda_handler({"action": "send", "tenant_id": "nope", "booking": BOOKING}, None)
    with pytest.raises(TenantError):
        notify.lambda_handler({"action": "send", "booking": BOOKING}, None)


def test_notify_failure_is_audited_under_the_tenant_only():
    notify.lambda_handler({"action": "record_failure", "tenant_id": "sunrise", "booking": BOOKING,
                           "error": {"Error": "X", "Cause": "y"}}, None)
    assert "EMAIL_FAILED" in _events("sunrise")
    assert "EMAIL_FAILED" not in _events("brightpath")
