#!/usr/bin/env python3
"""Admin tool: delete one tenant and its data.

Usage:
  scripts/delete_tenant.py <tenant_id>                  # delete the tenant (one step)
  scripts/delete_tenant.py <tenant_id> --dry-run        # only show what would be deleted
  scripts/delete_tenant.py <tenant_id> --keep-audit     # keep the audit records

Order: the Tenants item is deleted first, so the tenant is blocked (403) immediately.
Then Calendar (bookings + LOCK# items), Preferences and Audit rows are deleted.
Each table is read with Query on tenant_id = :t. Scan is never used.

Table names come from the Agent Lambda's environment (looked up through the CloudFormation
stack), or from TENANTS_TABLE / CALENDAR_TABLE / PREFS_TABLE / AUDIT_TABLE if all are set.
The tenant is also removed from seed/tenants.json so a later deploy does not re-add it.
"""
import argparse
import json
import os
import re
import sys

import boto3
from boto3.dynamodb.conditions import Key

TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
ENV_KEYS = ("TENANTS_TABLE", "CALENDAR_TABLE", "PREFS_TABLE", "AUDIT_TABLE")


def resolve_tables(region, stack):
    if all(os.environ.get(k) for k in ENV_KEYS):
        return {k: os.environ[k] for k in ENV_KEYS}
    cfn = boto3.client("cloudformation", region_name=region)
    lam = boto3.client("lambda", region_name=region)
    pager = cfn.get_paginator("list_stack_resources")
    for page in pager.paginate(StackName=stack):
        for r in page["StackResourceSummaries"]:
            if r["ResourceType"] == "AWS::Lambda::Function" and r["LogicalResourceId"].startswith("Agent"):
                env = lam.get_function_configuration(FunctionName=r["PhysicalResourceId"])["Environment"]["Variables"]
                return {k: env[k] for k in ENV_KEYS}
    sys.exit(f"Could not find the Agent Lambda in stack {stack}")


def tenant_rows(table, tenant_id):
    """Yield the key of every row in this tenant's partition."""
    key_names = [k["AttributeName"] for k in table.key_schema]
    kwargs = {"KeyConditionExpression": Key("tenant_id").eq(tenant_id)}
    while True:
        resp = table.query(**kwargs)
        for item in resp["Items"]:
            yield {k: item[k] for k in key_names}
        if "LastEvaluatedKey" not in resp:
            return
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def remove_from_seed(tid):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "seed", "tenants.json")
    with open(path) as f:
        data = json.load(f)
    data["tenants"] = [t for t in data["tenants"] if t.get("tenant_id") != tid]
    data["preferences"] = [p for p in data["preferences"] if p.get("tenant_id") != tid]
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    print("  seed/tenants.json: entries removed")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tenant_id")
    ap.add_argument("--dry-run", action="store_true", help="show what would be deleted, change nothing")
    ap.add_argument("--keep-audit", action="store_true", help="do not delete the tenant's audit records")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--stack", default="MultiTenantScheduler")
    ap.add_argument("--profile")
    args = ap.parse_args()

    tid = args.tenant_id
    if not TENANT_RE.match(tid):
        sys.exit(f"Invalid tenant_id: {tid!r}")
    if args.profile:
        boto3.setup_default_session(profile_name=args.profile)

    names = resolve_tables(args.region, args.stack)
    ddb = boto3.resource("dynamodb", region_name=args.region)
    tenants = ddb.Table(names["TENANTS_TABLE"])

    if "Item" not in tenants.get_item(Key={"tenant_id": tid}):
        print(f"Note: tenant '{tid}' is not in the Tenants table (already blocked). Cleaning data only.")

    plan = [("Calendar", names["CALENDAR_TABLE"]), ("Preferences", names["PREFS_TABLE"])]
    if not args.keep_audit:
        plan.append(("Audit", names["AUDIT_TABLE"]))

    mode = "DELETING" if (not args.dry_run) else "DRY RUN for"
    print(f"{mode} tenant '{tid}' in {args.region}")

    if (not args.dry_run):
        tenants.delete_item(Key={"tenant_id": tid})
    print("  Tenants: config item" + (" deleted" if (not args.dry_run) else " would be deleted"))

    for label, tname in plan:
        table = ddb.Table(tname)
        rows = list(tenant_rows(table, tid))
        if (not args.dry_run) and rows:
            with table.batch_writer() as batch:
                for key in rows:
                    batch.delete_item(Key=key)
        print(f"  {label}: {len(rows)} row(s)" + (" deleted" if (not args.dry_run) else " would be deleted"))

    if args.keep_audit:
        print("  Audit: kept")
    if args.dry_run:
        print("Dry run only. Nothing was changed.")
    else:
        remove_from_seed(tid)
        print("Done.")


if __name__ == "__main__":
    main()
