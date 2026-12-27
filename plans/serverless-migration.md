# Moving OneNote MCP off always-on infrastructure

**Draft for review · 2026-12-27.** Start with a stateless MCP transport. Keep Railway
serving production until a staging deployment passes the tests below. This first
change creates no cloud resources and moves no user data.

## Decision

Use Terraform to deploy two Python 3.12 Lambda functions and keep PostgreSQL on
Neon. Start with SnapStart off. Enable it for the API only if measured cold starts
justify the cache charge. Leave the frontend hosting and retrieval behavior alone.

The starting point is a Railway projection of $5.77/month, almost all memory.
The largest possible saving is about $69/year at that rate. Keep the migration
small. Stop after the staging experiment if latency, quotas or operational costs
make the trade unattractive.

```text
MCP clients / web UI -> API Gateway HTTP API -> API Lambda -> Neon Postgres
                                                  |              ^
                                        after commit             | sync_jobs,
                                                  v              | checkpoints
EventBridge Scheduler -> daily discovery -> worker Lambda -------+
                                                |
                                         Graph / Vision
```

The API sends an asynchronous wake-up to the worker after committing a manual job.
The daily schedule targets the same worker with a discovery event. The worker
drains due jobs on either trigger. Postgres owns job state. Events carry identifiers
and intent only. Keep the daily schedule disabled in staging.

## Budget and latency experiment

Illustrative US pricing for 30 days in USD. Reprice in the selected region before
applying. Model 1,000 HTTP requests at 512 MiB for one second each and eight
minutes of sync per day at 2 GiB. These are test assumptions, not a usage forecast.

| Item | Calculation | Monthly |
| --- | --- | ---: |
| API compute | 500 GB-s at $0.0000166667 | $0.008 |
| Worker compute | 28,800 GB-s at the same rate | $0.48 |
| HTTP API and Lambda requests | Approximately 1,000 small requests plus worker triggers | < $0.01 |
| Neon Free | Within 1 GB storage, 100 CU-hours and 5 GB transfer per project | $0 |
| Optional SnapStart | One active 512 MiB version, 30 days at $0.0000015046/GB-s | +$1.95 |
| Optional restores | 100 restores at $0.0001397998/GB | +$0.007 |

Core compute and request estimate before AWS free allowances is about $0.50,
or $2.45 with SnapStart. Excludes logs, artifacts, state, scheduler, DNS, secrets,
data transfer, retries, bulk imports and existing OCR charges. Budget for the
overlap with Railway. Monitor Neon usage since a quota suspension would also
prevent authentication. Avoid a NAT gateway, provisioned concurrency, frequent
database polling and scheduled keep-warm requests. Retire unused SnapStart versions.

Benchmark identical builds with and without SnapStart using the same region and
memory. Record end-to-end initialize, list, search and expand latency, errors,
Lambda init/restore duration, database connection time and billed duration.
Collect at least 30 samples per configuration, separating warm requests, cold
Lambda with warm DB, and both cold. Confirm actual cold starts from logs.
Proposed gates are warm search p95 below 1 s, cold first search p95 below 3 s
and projected monthly infrastructure under $2.50. If Neon wake time dominates,
SnapStart is unlikely to help. Revisit the budget before enabling it.

See [Lambda pricing](https://aws.amazon.com/lambda/pricing/),
[API Gateway pricing](https://aws.amazon.com/api-gateway/pricing/),
[Neon plans](https://neon.com/pricing).

## Delivery sequence

### 1. Verify the transport on Railway-compatible code

FastMCP 3.2.4 normally ties a session ID to an in-process HTTP transport.
Set `stateless_http=True` to accept independent requests and `json_response=True`
for buffered JSON responses. The current tools require no server-initiated stream.
The bearer verifier still resolves scope per request. The OAuth login flow and
walkthrough state already live in Postgres.

From `backend/` run `uv run python -m scripts.smoke_mcp_transport`.
It recreates the session manager between initialize, discovery and tool execution,
with fake token lookups and search results. Before production rollout, test an actual
OAuth connector and a bearer client, including reconnect, unauthorized access,
walkthrough, list, search and expansion. Check that clients tolerate an unavailable
standalone GET stream. Revert the two flags if a required client breaks.

### 2. Build a staging API with Terraform

- Put configuration under `infra/`. Pin Terraform and the AWS provider, commit the
  provider lockfile and use separate encrypted, access-controlled, locked state
  per environment. Require a reviewed plan before apply.
- Manage API Gateway HTTP API with a default proxy route, Lambda permissions, API
  and worker functions, published versions and aliases, least-privilege roles,
  Scheduler, failed-event destinations, log retention and billing/error alarms.
  Use [Lambda SnapStart configuration](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/lambda_function)
  on published API versions and direct traffic through an alias.
- Build Linux artifacts outside Terraform from `backend/uv.lock`. Keep PyMuPDF
  and Pillow in the worker package where possible. Run cold import checks for
  both artifacts. Run Alembic once per release through a direct connection.
- Start with an ASGI adapter that drives [FastAPI lifespan](../backend/app/main.py)
  and the nested MCP lifespan. Test repeated warm invocations for event-loop and
  connection reuse. Keep `SYNC_WORKER_IN_PROCESS=False`. Open DB and HTTP connections
  lazily and validate or recreate them [after restore](https://docs.aws.amazon.com/lambda/latest/dg/snapstart-best-practices.html).
- Store secret references in infrastructure configuration. Inject values through
  a separate secure path. Disable logging of raw MCP arguments and results before
  sending production calls to CloudWatch. Retain timings, sizes and error codes.
- Verify the trailing slash on `/mcp/`, root OAuth discovery, forwarded host/scheme,
  cookies, CORS, WorkOS audience, Microsoft callbacks and frontend API origin.
  Plan for existing connectors to reconnect if the public host changes.

### 3. Rehearse the Postgres move

Use synthetic data first. For an approved private copy, check database size,
Postgres versions and [pg_trgm](https://neon.com/docs/extensions/pg_trgm) availability.
Use a [custom-format dump and restore](https://neon.com/docs/import/migrate-from-postgres)
over TLS with direct endpoints into an empty database. Exclude source ownership
and ACLs. Keep credentials out of command history and protect any temporary dump.
Disable Graph, OCR, outbound sync and user traffic on the copy.

Compare Alembic revision, table counts, sequences, GIN indexes, full-text and
trigram rankings, notebook scopes and encrypted token readability. Preserve
`TOKEN_ENCRYPTION_KEY` for cutover. A copied queue must never run alongside the
Railway worker.

Add TLS and safe URL construction to [database configuration](../backend/app/core/config.py).
Test the [pooled endpoint](https://neon.com/docs/connect/connection-pooling)
with SQLAlchemy/asyncpg, including prepared statements and reconnect after sleep.
The [engine](../backend/app/core/database.py) currently passes two session timeouts
at startup. Use transaction-local settings if the pooler rejects them. Start
with bounded concurrency and no client-side pool. Retain a direct endpoint for
migrations and dump/restore.

### 4. Run bounded sync jobs

Reuse [job leases, retries and reaping](../backend/app/repositories/sync_job_repository.py).
Replace the perpetual [poll loop](../backend/sync/worker.py) with a bounded drain.
Keep worker reserved concurrency at one. Persist per-connection Graph budgets and
retry deadlines across cold starts. Include live notebook listing in that budget.

1. Claim a job with a lease generation. Require the same generation for all
   checkpoint and completion writes so a timed-out owner cannot overwrite a retry.
2. Commit each batch with its cursor and source version. Track completed pages
   and cache expensive OCR by content identity. On expired cursors, repeat discovery
   and skip unchanged completed pages. Delete stale records only after a complete scan.
3. Stop before the invocation deadline. Commit progress, release the lease and
   schedule a continuation. A planned yield must not consume a failure attempt.
   Use [one-time schedules](https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html)
   for deferred retries with automatic cleanup. Avoid recursive Lambda invocation.
4. Reap expired leases on entry. A missed wake-up after a commit is recoverable
   on the next daily sweep or manual drain. Alert on failed delivery and provide
   an operator-triggered drain. Decide whether up to a day of delay is acceptable.

Test duplicate events, interruption before and after commit, rate limits, an
expired cursor, a long PDF and a failed wake-up. Verify no duplicate pages,
cross-user reads, premature deletion or unbounded retry loops.

### 5. Cut over with a single writer

Pause Railway producers, drain active jobs, block writes including auth touches,
take a final backup and restore into a fresh target. Repeat validation. Switch
the API and connector configuration, check login and retrieval, then enable only
the AWS scheduler and worker. Retain Railway paused through a short rollback window.

Before new writes, rollback means restoring routing and restarting Railway.
After new writes, freeze AWS first and reconcile or restore the newer data back
to Railway before resuming. Never switch to a stale copy. Decommission Railway
only after a successful daily sync, manual sync, restore rehearsal and cost review.
