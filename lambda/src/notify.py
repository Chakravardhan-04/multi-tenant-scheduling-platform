"""Booking-confirmation steps run by the Step Functions state machine.

Every invocation re-validates the tenant from the execution input (fails closed) and writes
audit records under that tenant only.
  action "send"            send the SES confirmation; raises on failure so Step Functions retries
  action "record_failure"  audit EMAIL_FAILED after retries are exhausted
"""
import boto3

import audit
import config
from tenancy import load_tenant


def send_confirmation(tenant_id, tenant_cfg, to_addr, booking):
    """Send the email. Raises on failure."""
    boto3.client("ses", region_name=config.REGION).send_email(
        Source=config.SES_SENDER, Destination={"ToAddresses": [to_addr]},
        Message={"Subject": {"Data": f"Booking confirmed: {tenant_cfg.get('name', tenant_id)}"},
                 "Body": {"Text": {"Data": (
                     f"Your meeting is booked.\nOrganization: {tenant_cfg.get('name', tenant_id)}\n"
                     f"Start: {booking['start']}\nDuration: {booking['duration_minutes']} minutes\n"
                     f"Attendees: {', '.join(booking['attendees'])}\nReference: {booking['booking_id']}\n")}}})
    audit.log(tenant_id, "EMAIL_SENT", "ok", {"to": to_addr, "booking_id": booking["booking_id"]})


def lambda_handler(event, context):
    tenant_cfg = load_tenant(event.get("tenant_id"))  # raises TenantError on missing/unknown
    tenant_id = tenant_cfg["tenant_id"]
    booking = event.get("booking") or {}
    if event.get("action") == "record_failure":
        err = event.get("error") or {}
        audit.log(tenant_id, "EMAIL_FAILED", "error",
                  {"booking_id": booking.get("booking_id"), "error": str(err.get("Error", ""))[:300],
                   "cause": str(err.get("Cause", ""))[:300]})
        return {"status": "failed"}
    if not config.SES_SENDER or not event.get("email"):
        audit.log(tenant_id, "EMAIL_SKIPPED", "skipped", {"reason": "no sender or recipient configured"})
        return {"status": "skipped"}
    send_confirmation(tenant_id, tenant_cfg, event["email"], booking)
    return {"status": "sent"}
