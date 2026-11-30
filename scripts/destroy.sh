#!/usr/bin/env bash
# Delete the MultiTenantScheduler stack and everything in it.
# This permanently deletes the DynamoDB tables (tenants, calendar, preferences, audit log).
#
# Usage:  scripts/destroy.sh          asks you to type the stack name to confirm
#         scripts/destroy.sh --yes    skips the prompt (for automation)
# Settings (environment variables, all optional): DEPLOY_PROFILE, EXPECTED_ACCOUNT, AWS_REGION
# (same defaults as deploy.sh)
#
# Not removed: the CDK bootstrap stack (CDKToolkit), which other CDK apps in the account may use,
# and any SES identity that this stack did not create.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STACK="MultiTenantScheduler"
export AWS_PROFILE="${DEPLOY_PROFILE:-team-a-705}"  # ignores any AWS_PROFILE already set in the shell
EXPECTED_ACCOUNT="${EXPECTED_ACCOUNT:-705229834629}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_REGION="$AWS_REGION"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
if [[ "$ACCOUNT" != "$EXPECTED_ACCOUNT" ]]; then
  echo "ERROR: profile '$AWS_PROFILE' is account $ACCOUNT, expected $EXPECTED_ACCOUNT. Nothing destroyed." >&2
  exit 1
fi
export CDK_DEFAULT_ACCOUNT="$ACCOUNT"

if ! aws cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  echo "Stack $STACK does not exist in account $ACCOUNT / $AWS_REGION. Nothing to do."
  exit 0
fi

echo "About to DELETE stack $STACK in account $ACCOUNT, region $AWS_REGION, including all DynamoDB data."
if [[ "${1:-}" != "--yes" ]]; then
  read -r -p "Type the stack name ($STACK) to confirm: " answer
  [[ "$answer" == "$STACK" ]] || { echo "Cancelled."; exit 1; }
fi

cd "$ROOT/cdk"
[[ -d node_modules ]] || npm ci
npx cdk destroy "$STACK" --force
echo "Stack $STACK deleted."
