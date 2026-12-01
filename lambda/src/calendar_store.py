"""Tenant-scoped calendar on DynamoDB.

Table layout (partition key tenant_id, sort key sk):
  BOOKING#<start>#<booking_id>   the booking record
  LOCK#<30-min unit start>       one per 30-minute unit; created in the same transaction
                                 as the booking with attribute_not_exists, so two
                                 overlapping bookings can never both succeed.
Every function requires a tenant_id and only ever uses it as the partition key.
"""
import hashlib
import re
import time
from datetime import datetime, timedelta

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import config
from tenancy import require_tenant_id

UNIT_MINUTES = 30
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TRANSIENT = {
    "ProvisionedThroughputExceededException",
    "ThrottlingException",
    "InternalServerError",
    "ServiceUnavailable",
    "TransactionInProgressException",
    "RequestLimitExceeded",
}


class RuleViolation(Exception):
    """A per-tenant conflict rule or input validation failed (a normal business outcome)."""


def _parse_date(date):
    if not isinstance(date, str) or not _DATE_RE.match(date):
        raise RuleViolation("date must be YYYY-MM-DD")
    try:
        return datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise RuleViolation("date is not a valid calendar date")


def _hhmm(value):
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def _rules(tenant_cfg):
    r = tenant_cfg.get("rules", {})
    return {
        "work_start": r.get("work_start", "09:00"),
        "work_end": r.get("work_end", "17:00"),
        "buffer_minutes": int(r.get("buffer_minutes", 0)),
        "max_per_day": int(r.get("max_per_day", 99)),
        "allowed_durations": [int(x) for x in r.get("allowed_durations", [30, 60])],
        "weekdays_only": bool(r.get("weekdays_only", True)),
        "blackout_dates": list(r.get("blackout_dates", [])),
    }


def _day_bookings(tenant_id, date):
    # Guardrail: tenant_id is the partition key, so this reads only this tenant's bookings.
    resp = config.table(config.CALENDAR_TABLE).query(
        KeyConditionExpression=Key("tenant_id").eq(tenant_id) & Key("sk").begins_with(f"BOOKING#{date}")
    )
    return resp["Items"]


# Guardrail: per-tenant conflict rules (hours, buffer, daily limit, durations,
# weekdays, blackout dates, overlaps) are enforced here for both availability and booking.
def check_rules(tenant_cfg, day_bookings, start, duration):
    """Return None if the slot is allowed, else a human-readable reason."""
    rules = _rules(tenant_cfg)
    date = start.strftime("%Y-%m-%d")
    if duration not in rules["allowed_durations"]:
        return f"duration must be one of {rules['allowed_durations']} minutes"
    if date in rules["blackout_dates"]:
        return f"{date} is a blackout date"
    if rules["weekdays_only"] and start.weekday() >= 5:
        return "bookings are weekdays only"
    start_min = start.hour * 60 + start.minute
    if start_min < _hhmm(rules["work_start"]) or start_min + duration > _hhmm(rules["work_end"]):
        return f"outside working hours {rules['work_start']}-{rules['work_end']}"
    if len(day_bookings) >= rules["max_per_day"]:
        return f"daily limit of {rules['max_per_day']} meetings reached"
    end = start + timedelta(minutes=duration)
    buf = timedelta(minutes=rules["buffer_minutes"])
    for b in day_bookings:
        b_start = datetime.fromisoformat(b["start"])
        b_end = datetime.fromisoformat(b["end"])
        if start < b_end + buf and end + buf > b_start:
            return f"conflicts with an existing meeting (buffer {rules['buffer_minutes']} min required)"
    return None


def get_availability(tenant_id, tenant_cfg, date, duration_minutes=30):
    tenant_id = require_tenant_id(tenant_id)
    day = _parse_date(date)
    duration = int(duration_minutes)
    bookings = _day_bookings(tenant_id, date)
    rules = _rules(tenant_cfg)
    slots = []
    t = day + timedelta(minutes=_hhmm(rules["work_start"]))
    last = day + timedelta(minutes=_hhmm(rules["work_end"]))
    while t + timedelta(minutes=duration) <= last:
        if check_rules(tenant_cfg, bookings, t, duration) is None:
            slots.append({"slot_id": t.strftime("%Y-%m-%dT%H:%M"), "start": t.strftime("%H:%M"),
                          "duration_minutes": duration})
        t += timedelta(minutes=UNIT_MINUTES)
    reason = None
    if not slots:
        reason = check_rules(tenant_cfg, bookings, day + timedelta(minutes=_hhmm(rules["work_start"])), duration) \
            or "no free slots that day"
    return {"date": date, "slots": slots, "note": reason}


def _booking_id(tenant_id, slot_id, duration, attendees):
    raw = "|".join([tenant_id, slot_id, str(duration), ",".join(sorted(attendees))])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _retry(fn, attempts=3, base_delay=0.1):
    """Retry transient DynamoDB errors. Safe for bookings because the write is idempotent."""
    for i in range(attempts):
        try:
            return fn()
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code not in TRANSIENT or i == attempts - 1:
                raise
            time.sleep(base_delay * (2 ** i))


def book_meeting(tenant_id, tenant_cfg, slot_id, attendees, duration_minutes=30, requested_by=None):
    tenant_id = require_tenant_id(tenant_id)
    if not isinstance(attendees, list) or not attendees or len(attendees) > 20:
        raise RuleViolation("attendees must be a non-empty list (max 20)")
    attendees = [str(a).strip() for a in attendees]
    if not all(_EMAIL_RE.match(a) for a in attendees):
        raise RuleViolation("every attendee must be an email address")
    try:
        start = datetime.strptime(slot_id, "%Y-%m-%dT%H:%M")
    except (TypeError, ValueError):
        raise RuleViolation("slot_id must look like 2026-12-01T09:00")
    duration = int(duration_minutes)
    if start.minute % UNIT_MINUTES != 0 or duration % UNIT_MINUTES != 0:
        raise RuleViolation("meetings start on the hour or half hour and last a multiple of 30 minutes")
    end = start + timedelta(minutes=duration)
    date = start.strftime("%Y-%m-%d")
    bid = _booking_id(tenant_id, slot_id, duration, attendees)
    booking_sk = f"BOOKING#{slot_id}#{bid}"
    tbl = config.table(config.CALENDAR_TABLE)

    # Idempotent replay: the identical booking already exists -> report success again.
    existing = tbl.get_item(Key={"tenant_id": tenant_id, "sk": booking_sk}).get("Item")
    if existing:
        return _public(existing, idempotent=True)

    reason = check_rules(tenant_cfg, _day_bookings(tenant_id, date), start, duration)
    if reason:
        raise RuleViolation(reason)

    booking = {"tenant_id": tenant_id, "sk": booking_sk, "booking_id": bid, "start": start.isoformat(),
               "end": end.isoformat(), "duration_minutes": duration, "attendees": attendees,
               "requested_by": requested_by or ""}
    items = [{"Put": {"TableName": config.CALENDAR_TABLE, "Item": booking,
                      "ConditionExpression": "attribute_not_exists(sk)"}}]
    unit = start
    while unit < end:
        items.append({"Put": {"TableName": config.CALENDAR_TABLE,
                              "Item": {"tenant_id": tenant_id, "sk": f"LOCK#{unit.strftime('%Y-%m-%dT%H:%M')}",
                                       "booking_id": bid},
                              "ConditionExpression": "attribute_not_exists(sk)"}})
        unit += timedelta(minutes=UNIT_MINUTES)
    # The resource-backed client serializes plain Python values itself.
    client = config.ddb().meta.client
    try:
        _retry(lambda: client.transact_write_items(TransactItems=items))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        again = tbl.get_item(Key={"tenant_id": tenant_id, "sk": booking_sk}).get("Item")
        if again:  # a concurrent identical request won; same result
            return _public(again, idempotent=True)
        raise RuleViolation("that slot was just taken")
    return _public(booking, idempotent=False)


def _public(item, idempotent):
    return {"booking_id": item["booking_id"], "tenant_id": item["tenant_id"], "start": item["start"],
            "end": item["end"], "duration_minutes": int(item["duration_minutes"]),
            "attendees": list(item["attendees"]), "idempotent_replay": idempotent}
