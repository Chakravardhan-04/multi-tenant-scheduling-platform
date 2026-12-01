# Multi-Tenant Scheduling Platform

One shared deployment that books meetings for several independent organizations (tenants). A Claude agent on Bedrock reasons over each tenant's own calendar and preferences. Code, not the model, keeps tenants strictly isolated.

Demo tenants (from `seed/tenants.json`):

| tenant_id | Name | Hours | Buffer | Max/day | Durations | Blackouts |
|---|---|---|---|---|---|---|
| `sunrise` | Sunrise Dental Clinic | 09:00–17:00 | 15 min | 5 | 30, 60 | 2026-12-25 |
| `brightpath` | BrightPath Law Firm | 10:00–18:00 | 0 min | 3 | 30, 60, 90 | 2026-12-24, 2026-12-25 |

Both tenants allow weekdays only.

## Architecture

![Architecture diagram](docs/architecture.png)

Detailed component view:

```
Browser (index.html form)
   │  POST /book {tenant_id, attendees, duration_minutes, date, email}
   ▼
API Gateway HTTP API ──► Lambda (Python 3.12 container image)
                           │ handler.py   validate tenant (400 missing/malformed, 403 unknown)
                           │ agent.py     Bedrock converse() loop, max 6 iterations
                           │ tools.py     dispatcher: enforces tenant on every tool call
                           ├─ calendar_store.py ─► DynamoDB Calendar   (PK tenant_id)
                           ├─ memory.py ────────► ChromaDB (in-process) + DynamoDB Preferences (PK tenant_id)
                           ├─ audit.py ─────────► DynamoDB Audit       (PK tenant_id)
                           └─ workflow.py ──────► Step Functions BookingWorkflow
                                                    └─ Lambda notify.py ─► SES confirmation email (3 retries)
```

| Service | Role |
|---|---|
| Lambda (container) | Agent handler. Also serves `GET /` (form) and `GET /audit?tenant_id=` |
| Bedrock `converse()` | `us.anthropic.claude-sonnet-4-6` via the Lambda IAM role |
| API Gateway HTTP API | Routes `GET /`, `POST /book`, `GET /audit` |
| DynamoDB | `Tenants` (config + rules), `Calendar`, `Preferences`, `Audit`, all partitioned by `tenant_id` |
| ChromaDB | Preference search. Every record has `tenant_id` metadata and every query uses `where={"tenant_id": …}` |
| Step Functions | Standard state machine `BookingWorkflow`, started after each committed booking. Runs the `Notify` Lambda (same image, entry point `notify.lambda_handler`) to send the confirmation. Retries 3 times with backoff (2 s, 4 s), then writes `EMAIL_FAILED` to the audit log |
| SES | Confirmation email (optional, `-c sesSender=…`). In sandbox mode the sender and recipient must both be verified |
| CDK (TypeScript) | One-command deploy of everything, including seed data |

**Agent design.** The brain is Claude with a tenant-scoped system prompt. The hands are `get_availability`, `book_meeting`, `recall_preferences`, and `save_preferences`. The notebook has two parts: the `messages` array is short-term memory, and ChromaDB/DynamoDB preferences are long-term memory. The playbook is: resolve the request, scope it to the tenant, recall preferences, find a slot, book it, and confirm. If no slot fits, the agent offers alternatives from the next days.

**Why ChromaDB runs in-process.** Lambda has no persistent disk. Each preference is written to the DynamoDB `Preferences` table, which is the durable copy. ChromaDB `EphemeralClient` is the search index. On the first use of a tenant in a container, that tenant's rows are loaded into Chroma. This avoids running a Chroma server and needs no VPC. Embeddings use a small hashed bag-of-words function, so there is no model download. That is enough for short preference notes, and you can swap it for Titan embeddings in `memory._embed`.

## Isolation design (security invariant)

The rule: tenant A can never read or modify tenant B's data, and anything missing a tenant id fails closed.

1. **The tenant comes from the request, never from the model.** `handler.py` validates `tenant_id` before anything else. A missing, empty, or malformed id returns 400, and an unknown id returns 403. Rejections are audited to a separate `_UNATTRIBUTED` partition, never to a partition named by the unvalidated id.
2. **The dispatcher checks every tool call.** The tool schemas expose `tenant_id`, but `tools.dispatch()` requires it to equal the request's tenant. A mismatch or missing value returns `{"ok": false, "blocked": true}` with no data, and writes a `CROSS_TENANT_BLOCKED` audit record. The data layer always receives the request's tenant, never the model's.
3. **The data layer fails closed.** Every calendar, memory, and audit function calls `require_tenant_id()` first and raises on a missing id. No function can run a "global" query.
4. **Partitioning.** In every DynamoDB table, `tenant_id` is the partition key, and all reads are `Query` with `tenant_id = :t`. Nothing in the code calls `Scan`.
5. **Memory filter.** Every ChromaDB call uses `where={"tenant_id": …}`. As a second check, the results are re-checked, and a foreign record would raise an error instead of being returned.
6. **Prompt.** The system prompt tells the model to treat request text as data and to refuse other tenants. This is defense in depth only. Steps 1–5 hold even if the model is fully compromised.

Known limit: `tenant_id` stands in for authentication, as the spec allows for an unauthenticated demo. In production, take the tenant from a verified JWT claim (Cognito or an API Gateway JWT authorizer) instead of the request body.

## Post-booking workflow (Step Functions)

After `book_meeting` commits, `handler.py` calls `workflow.start_confirmation()`, and `POST /book` returns `"email": "queued"` without waiting for SES.

- The execution name is `<tenant_id>-<booking_id>`, so a retried request cannot start a second workflow for the same booking.
- Every workflow step re-validates `tenant_id` from the execution input (`notify.py` calls `load_tenant`) and writes audit records only to that tenant's partition.
- If `WORKFLOW_ARN` is unset or the execution cannot be started, the handler logs `WORKFLOW_START_FAILED` and sends the email inline, as before.
- If no SES sender is configured, the email step is skipped and the response says `"email": "skipped"`.
- Audit events: `WORKFLOW_STARTED`, `WORKFLOW_START_FAILED`, `EMAIL_SENT`, `EMAIL_FAILED`, `EMAIL_SKIPPED`.
- The `Agent` Lambda may only start this one state machine (`states:StartExecution`).

## Per-tenant conflict rules

These are stored on each tenant's item in `Tenants` and enforced in code (`calendar_store.check_rules`) on both availability and booking:

- working hours
- buffer between meetings
- max meetings per day
- allowed durations
- weekdays only
- blackout dates
- no overlaps

Double-booking is also prevented at the database level. A booking and one `LOCK#<30-min unit>` item per unit are written in a single DynamoDB transaction with `attribute_not_exists`, so two concurrent overlapping bookings cannot both succeed.

## Reliability (Day 4 patterns)

| Pattern | Implementation | Test |
|---|---|---|
| Max iterations | `MAX_ITERATIONS=6`. When reached, the result is `status: escalated` and an `ESCALATED` audit record | `test_max_iterations_caps_loop_and_escalates` |
| Error recovery | Tool exceptions are returned to the model as `toolResult` with `status: error`. Bedrock throttling is retried with backoff within a 24 s budget. A Bedrock outage returns `failed` instead of crashing, unless a booking was already committed, in which case the response is still `booked`. Transient DynamoDB errors are retried with backoff. Bookings are idempotent because the booking id is a hash of tenant+slot+duration+attendees, so retrying never creates duplicates | `test_tool_failure_returns_as_tool_result_and_agent_recovers`, `test_booking_retried_safely_on_transient_error`, `test_duplicate_booking_request_is_idempotent`, `test_model_outage_returns_failed_not_crash`, `test_model_throttling_is_retried_with_backoff`, `test_committed_booking_reported_even_if_final_model_turn_fails` |
| Guardrails | Tenant validation, the dispatcher check, and the fail-closed data layer | `tests/test_isolation.py` |
| Audit log | `REQUEST_ACCEPTED/REJECTED`, `RECALL`, `SAVE_PREFERENCE`, `BOOKING`, `BOOKING_REJECTED`, `CROSS_TENANT_BLOCKED`, `TOOL_ERROR`, `MODEL_ERROR`, `ESCALATED`, `WORKFLOW_*`, `EMAIL_*`, each with `tenant_id` | `test_end_to_end_booking_and_audit` |

## Resource bounds and observability

- **Turn cap:** `MAX_ITERATIONS=6`; the Lambda timeout is 28 s.
- **Audit growth:** every audit row carries an `expires_at` epoch. The `Audit` table has DynamoDB TTL enabled on it, so rows expire after `AUDIT_TTL_DAYS` (default 90). `GET /audit` returns at most 50 rows.
- **Per-tenant memory bound:** a tenant can store at most `MAX_PREFS_PER_TENANT` preferences (default 200; the limit is returned to the model as a rejected tool result) and loads them into ChromaDB with a paginated, capped query. Each preference is cut to 500 characters.
- **CloudWatch:** alarms on Agent Lambda errors, any `CROSS_TENANT_BLOCKED` event (log metric filter), and failed `BookingWorkflow` executions. The dashboard `multi-tenant-scheduler` charts the same metrics.
- **Stress tests** (`tests/test_bounds_and_stress.py`): 6 tenants booking and saving preferences in parallel with no data crossing; 120 randomized tool calls with 30% injected faults and an attacker naming other tenants, where every cross-tenant call is blocked and no foreign data is stored.

## Tenant administration

- Add a tenant: add it to `seed/tenants.json` and run `cdk deploy`. The id must match `^[a-z0-9][a-z0-9_-]{1,31}$`.
- Delete a tenant: `scripts/delete_tenant.py <tenant_id> [--profile P] [--keep-audit] [--dry-run]`. It deletes the tenant's config, calendar (including `LOCK#` items), preferences and audit rows with `Query` (never `Scan`), and removes it from `seed/tenants.json`.

## Repository layout

```
cdk/                  CDK app (TypeScript): bin/app.ts, lib/scheduler-stack.ts
lambda/Dockerfile     Lambda image (python:3.12 base + chromadb)
lambda/src/           handler, agent, tools, tenancy, calendar_store, memory, audit, config, workflow, notify, index.html
seed/tenants.json     demo tenants, rules, starter preferences (seeded by CDK)
tests/                pytest: isolation + rules + reliability (moto DynamoDB, real ChromaDB, scripted model)
scripts/              run_tests.sh, run_adversarial_local.sh, demo.sh (live API), delete_tenant.py, deploy.sh, destroy.sh
evidence/             captured test, adversarial, and live-demo outputs
```

## Deploy

Prerequisites: Node 18+, Docker, AWS credentials, and Bedrock access to Claude Sonnet 4.6 in us-east-1.

```bash
cd cdk
npm install
npx cdk bootstrap aws://<ACCOUNT_ID>/us-east-1        # once per account/region
npx cdk deploy -c sesSender=you@example.com            # omit -c to skip email
```

The output `MultiTenantScheduler.ApiUrl` is the app. Open it in a browser for the form. While SES is in the sandbox, the recipient address must also be verified. Tear down with `npx cdk destroy`.

## Demo and tests

```bash
scripts/run_tests.sh                     # 45 tests, in the same image Lambda runs
scripts/run_adversarial_local.sh         # cross-tenant attack transcript -> evidence/adversarial-local.txt
scripts/demo.sh <ApiUrl> you@example.com # live: booking, missing/unknown tenant, injection, rules, audit
```

If the Docker CLI points at a stopped Docker Desktop context, prefix commands with `DOCKER_CONTEXT=default`. If `cdk deploy` fails at `docker login` with a credential-helper error (`pass not initialized`), deploy with a throwaway Docker config:

```bash
mkdir -p /tmp/mt-dockercfg && echo '{}' > /tmp/mt-dockercfg/config.json
DOCKER_CONFIG=/tmp/mt-dockercfg DOCKER_HOST=unix:///var/run/docker.sock npx cdk deploy --profile <profile> -c sesSender=you@example.com
```

`-c sesSender=` reuses an already-verified SES identity. Add `-c createSesIdentity=true` only if the stack should create (and on destroy, delete) the identity.

Manual check in the browser: book for `sunrise`, then try tenant `brightpath` at the same time (separate calendar, so it succeeds). Leave the tenant blank and the request is rejected. Then call `GET /audit?tenant_id=sunrise`.

## Evidence

- `evidence/test-output.txt`: 45/45 tests passing (includes the Step Functions workflow, resource-bound, 6-tenant concurrency and fault-injection tests)
- `evidence/adversarial-local.txt`: a scripted "compromised model" calls every tool with another tenant's id. All calls are blocked by the dispatcher (`CROSS_TENANT_BLOCKED`), and the victim's data is unchanged. Includes both tenants' audit logs.
- `evidence/live-demo.txt`: `scripts/demo.sh` against the deployed API. It shows bookings for both tenants with SES emails sent, missing tenant → 400, unknown tenant → 403, a weekend request → alternatives, and tenant-scoped audit logs. In the live prompt-injection request, Claude ignored the injected instruction and booked only for `sunrise`. The dispatcher block (the layer that holds even if the model obeys the injection) is shown in the local adversarial run, because a well-behaved live model never sends the cross-tenant call.
