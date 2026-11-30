#!/usr/bin/env bash
# Deploy the whole stack (DynamoDB, Lambdas, API Gateway, Step Functions) with CDK.
#
# Usage:  scripts/deploy.sh
# Settings (environment variables, all optional):
#   DEPLOY_PROFILE    AWS CLI profile to use            (default: team-a-705)
#   EXPECTED_ACCOUNT  account id the profile must be in (default: 705229834629)
#   AWS_REGION        region                            (default: us-east-1)
#   SES_SENDER        verified SES sender address; unset = confirmation emails are skipped
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export AWS_PROFILE="${DEPLOY_PROFILE:-team-a-705}"  # ignores any AWS_PROFILE already set in the shell
EXPECTED_ACCOUNT="${EXPECTED_ACCOUNT:-705229834629}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_REGION="$AWS_REGION"

for cmd in aws node npx docker; do
  command -v "$cmd" >/dev/null || { echo "ERROR: $cmd is not installed" >&2; exit 1; }
done

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
if [[ "$ACCOUNT" != "$EXPECTED_ACCOUNT" ]]; then
  echo "ERROR: profile '$AWS_PROFILE' is account $ACCOUNT, expected $EXPECTED_ACCOUNT. Nothing deployed." >&2
  exit 1
fi
export CDK_DEFAULT_ACCOUNT="$ACCOUNT"
echo "Deploying to account $ACCOUNT, region $AWS_REGION (profile $AWS_PROFILE)"

# A throwaway Docker config avoids credential-helper errors (e.g. "pass not initialized") during image push.
export DOCKER_CONFIG="$(mktemp -d)"
echo '{}' > "$DOCKER_CONFIG/config.json"
trap 'rm -rf "$DOCKER_CONFIG"' EXIT
[[ -S /var/run/docker.sock ]] && export DOCKER_HOST="${DOCKER_HOST:-unix:///var/run/docker.sock}"
docker info >/dev/null 2>&1 || { echo "ERROR: Docker is not running (needed to build the Lambda image)" >&2; exit 1; }

cd "$ROOT/cdk"
[[ -d node_modules ]] || npm ci

# One-time per account/region. Skipped when the bootstrap stack already exists.
if ! aws cloudformation describe-stacks --stack-name CDKToolkit >/dev/null 2>&1; then
  echo "Bootstrapping CDK in aws://$ACCOUNT/$AWS_REGION"
  npx cdk bootstrap "aws://$ACCOUNT/$AWS_REGION"
fi

ARGS=(--require-approval never)
if [[ -n "${SES_SENDER:-}" ]]; then
  ARGS+=(-c "sesSender=$SES_SENDER")
  echo "SES sender: $SES_SENDER (in sandbox mode the recipient must be verified too)"
else
  echo "WARNING: SES_SENDER not set. Bookings work but confirmation emails are skipped."
fi

npx cdk deploy "${ARGS[@]}"
echo "Done. Open the MultiTenantScheduler.ApiUrl output above in a browser."
