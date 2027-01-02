# OneNote MCP offline migration

**Progress · 2026-12-29.** The app is offline. The Neon restore was verified,
including the existing OCR data. A local encrypted backup was retained and the
Railway Hobby subscription was cancelled. Keep account details, backup manifests
and measurements from the live database outside this public repository.

**Ready for review, no application deployment.** The [runbook](../infra/README.md)
covers the staged plans, configuration and recovery. The restricted CLI identity
can plan against the private, versioned and encrypted S3 state bucket in Ohio.
The `alerts` stage is live. After test cleanup its plan reported no changes.
From that state the API-only plan proposed 14 additions. The manual-sync
plan proposed 30 additions and one SNS topic policy update to allow the
additional alarms. Both application plans remain unapplied and propose no deletions.
The login, state bucket and budget are managed outside this stack.

| Check | Evidence |
| --- | --- |
| Linux ARM64 packages | Both Python 3.12 ZIPs ran locally. Synthetic HTTP API v2 calls exercised auth, MCP, CORS, redirects and OAuth metadata. Worker smoke covered native PDF rendering and a paused drain. |
| Neon | Read-only pooled TLS connections, prepared statements and transaction-local timeouts passed. No live migration was run. |
| Schema and retained data | An earlier draft passed a migration rehearsal on a PostgreSQL 18 restore with matching data digests. The consolidated revision `d40af8956b31` passed upgrade, downgrade and re-upgrade on disposable PostgreSQL with seeded notes and jobs. |
| Worker | Disposable Postgres tests covered stale ownership, duplicate delivery, missed dispatch, throttle recovery, page resume, job retention and incomplete listings. Graph and Vision were simulated. |
| Alarm delivery | On 2026-12-29 a synthetic failed job entered a dedicated log group at 09:53:17 UTC. CloudWatch counted one failure, entered ALARM and delivered the matching SNS email to the inbox at 09:54:47 UTC. The test alarm, filter, log group and publisher permission were removed. The subscription remained confirmed. |

**AWS setup.** The deployment user has a passkey. AWS Budgets shows the email
verified for the $1, $3 and $10 alerts. The [deployment policies](../infra/README.md#deployment-permissions)
are configured. IAM simulation allowed updating the API function, denied its
deletion and denied both actions on an unrelated function. Narrow the API
Gateway permissions once AWS assigns an API ID.

**Next release gates.** Review the API plan with the bounded roles and named
artifact bucket. Approve the API-only release before changing the live schema,
creating SSM parameters or deploying application resources. Check the live
API alarm before opening traffic and the three additional alarms before
starting sync. The [isolated delivery test](../infra/README.md#verify-alarm-delivery-before-release)
exercised the shared filter and email path. It did not run the actual worker.
Leave sync disabled until real OAuth, MCP, latency and cost checks pass.
The new API can still refresh notebook names from Graph during live listing.

## Who does what

| Order | Codex can handle | Naeem handles |
| --- | --- | --- |
| 1. Prepare | Checked source size, schema, configured secret names and sync history. Tested the backup tools on synthetic data. | Choose two private backup locations and retain the recovery key. Create or sign in to Neon Free and choose a region. |
| 2. Take offline | Stop the cron and API, drain the worker, back up Postgres and verify the restore in Neon. | Give the go-ahead to take the app offline and transfer private data. Complete sign-in prompts if needed. |
| 3. Retire Railway | Present verification results, check for other projects on the plan and retire the approved resources. Verify billing status afterward. | Review the evidence and approve retiring the database and cancelling Hobby. Complete any account-owner confirmation. |
| 4. Pause | Prepare Terraform, packaging, worker changes and local tests without AWS credentials. | Nothing until ready to host again. Student verification is optional. |
| 5. Deploy | Install the CLI and Terraform, prepare the plan, configure alerts, deploy after approval and benchmark. | Create or sign in to AWS, handle billing and MFA, authorize limited deployment access and review expected spend. |
| 6. Resume | Verify connectors, run one incremental sync and check OCR usage before enabling the schedule. | Reconnect Microsoft or MCP clients if prompted and decide when nightly sync should resume. |

Keep passwords, encryption keys, payment cards and verification codes out of chat,
Git, Terraform state and logs. Use local sign-in and secure credential storage.

## First milestone — preserve the data and end Railway billing

1. **Test the destination first.** Source size fits the published [Neon Free limits](https://neon.com/docs/introduction/plans).
   Choose [PostgreSQL 18](https://neon.com/docs/postgresql/postgres-version-support).
   Check target capacity, direct TLS access and [pg_trgm](https://neon.com/docs/extensions/pg_trgm)
   privileges with a disposable fixture. Test decryption with the chosen backup key.
   Preserve service settings, callback URLs, deployed commit, provider credentials
   and `TOKEN_ENCRYPTION_KEY` securely outside Railway. The app key protects
   Microsoft tokens. A separate recovery key protects the archive.
2. **Freeze once.** Disable cron and new API traffic, let in-flight jobs finish,
   then stop the worker. Disable automatic redeploys. Keep Railway Postgres
   available until verification passes. Record pending jobs and confirm there
   are no active writers, including authentication updates.
3. **Back up all tables.** Keep Postgres private. Use temporary authorized
   [Railway SSH access](https://docs.railway.com/cli/ssh) to run the matching
   `pg_dump -Fc` via the database service's local socket. Test binary transfer
   with a schema-only dump first. Stream over SSH without a pseudo-terminal into
   local age encryption. Keep stderr separate, avoid text conversion and verify
   both exit codes. Check the encrypted archive checksum on two independent
   copies. Verify decryption and revoke temporary SSH access. Keep credentials
   out of command history. Custom dump format alone provides no encryption.
4. **Restore once.** Use [Neon's dump and restore procedure](https://neon.com/docs/import/migrate-from-postgres)
   with `pg_restore --exit-on-error --no-owner --no-acl` into an empty private
   database over its direct endpoint. Restore before running Alembic and recreate
   least-privilege runtime grants separately. Keep all schedulers, workers, Graph and
   Vision calls disabled. Run the checks below against the frozen source and target.
5. **Retire Railway only after the checks pass.** If anything differs, preserve
   the source, fix the problem and restore into a fresh target. If Railway resumes writes, repeat the export.
   Confirm no other project depends on the plan. Once approved,
   retire the services and volume, cancel the [Railway Hobby subscription](https://docs.railway.com/pricing/plans)
   and verify the effective end date and final charges. Stopping compute alone
   leaves the subscription fee. No AWS deployment is required to reach this point.

### Evidence required before retiring the source

- [ ] Record matching schema revisions, table counts, sequence positions, notebook
  ownership, sync settings, MCP scopes, pending jobs and valid search indexes.
  Recompute the baseline after freezing. Compare ordered per-table digests of
  stored fields, excluding generated vectors. Keep the manifest private.
- [ ] Compare every page by stable ID and a digest of `pages.content`, distinguishing
  null from empty. This field holds the extracted text, including OCR and PDF text.
  Compare nonempty counts and totals per notebook. Report mismatches without logging notes.
- [ ] Compare [page status and notebook sync timestamps](../backend/app/services/sync_service.py).
  Test the unchanged-page path with a fixture. The current code reprocesses failed
  pages, pages newer than the last sync, or pages with no notebook sync timestamp.
  A forced sync would bypass this protection.
- [ ] Track pre-existing null and empty pages separately. A fresh notebook
  can contain pending pages that normal incremental selection skips. Preserve
  those IDs in the private manifest. Investigate only confirmed gaps after
  restore. Some empty pages may contain no recognizable text.
- [ ] Run representative full-text and trigram queries directly against both copies.
  Check that handwritten and PDF examples return the expected page IDs and text.
- [ ] Confirm encrypted Microsoft token caches decrypt with the saved key without
  printing values or refreshing credentials. Expired credentials may still need
  reauthorization. Confirm the archive can be restored using only the saved materials.

**Safe pause point.** Keep Neon Free and the encrypted backups. Leave sync off.
Target $0/month while dormant within free limits, excluding any backup storage.
Recheck quotas and backup readability before resuming. After Railway retirement,
recover from Neon or restore the archive into fresh Postgres. Take a new backup
before schema changes and refresh backups after writes resume.

## AWS account logistics for a Waterloo student

The account is on the Free plan. Check the console for the remaining credit
balance and the plan end date before deployment. A student login or AWS Builder
ID is separate from a hosting account.

- **Optional student benefit.** I could not verify a Waterloo-wide AWS hosting
  grant for personal projects. [AWS Student Rewards](https://builder.aws.com/content/3I1qkUtKhwU6K1VaGkfYRwtbz3o/introducing-student-rewards-on-aws-builder-center)
  is available to eligible students aged 18+ subject to verification. Sign in to
  Builder Center, select University of Waterloo in SheerID if listed, verify
  enrollment and complete the profile. AWS lists $10 at seven badges and another
  $20 at fourteen. Check redemption terms before counting either credit.
  [AWS Educate](https://aws.amazon.com/education/awseducate/) provides practice labs.
- **New AWS customer.** Follow [AWS signup](https://docs.aws.amazon.com/accounts/latest/reference/getting-started.html)
  with a personal email you will retain after graduation. Complete the contact,
  payment method and phone checks, select Basic support and enable root MFA.
  Under the [Free Tier terms](https://aws.amazon.com/free/free-tier-faqs/), eligible
  new customers get $100 on [either plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)
  and can earn up to $100 more.
  The **Free plan** ends after six months or when credits run out, whichever
  happens first. AWS suspends access at expiry even with credits left.
  Decide in month five whether to upgrade or shut down. Check the account's
  credit expiration date in AWS before relying on credits after an upgrade.
- **Existing or former AWS customer.** Do not assume eligibility for introductory
  credits. Check Billing for actual allowances. The [paid plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)
  can incur charges beyond allowances, including services credits do not cover.
- **Access and spending.** Naeem signs in with a non-root deployment identity via
  [AWS CLI temporary credentials](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html).
  Codex checks the account and region using the [Terraform preflight](../infra/README.md).
  The recurring $10 AWS budget tracks monthly unblended costs across services,
  excluding credits. Its three actual-cost email thresholds are $1, $3 and $10.
  Confirm the [recipient is active](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-email-recipients.html)
  before deploying. [Budget alerts](https://docs.aws.amazon.com/cost-management/latest/userguide/bcm-lite-view-budget.html)
  can lag and do not cap spending. Limit concurrency and log retention as well.

## Architecture when the app resumes

Use one environment, two Python 3.12 Lambda functions and Neon PostgreSQL.
Start with SnapStart off and manual sync only. Leave the frontend hosting and
retrieval behavior alone. The previous Railway estimate was $5.77/month, so
the maximum annual saving is about $69 at that rate.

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
and intent only. Create the daily schedule disabled by default.

## Active-use budget and latency experiment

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

**Where the 29,300 GB-seconds come from.** Multiply configured memory by
billed duration for each function. These are example inputs.

- API — 1,000 requests × 1 second × 0.5 GB = 500 GB-s.
- Worker — 30 days × 8 minutes × 60 seconds × 2 GB = 28,800 GB-s.
- Total — 500 + 28,800 = 29,300 GB-s. At two minutes per day the total
  would be 7,700 GB-s. With scheduled sync off, only manual jobs run.

Use historical job times as a proxy until we have billed durations. CPU speed,
Graph latency, retries and startup time can change the estimate.
[Lambda's monthly free tier](https://aws.amazon.com/lambda/pricing/)
includes 400,000 GB-seconds and one million requests. If available on this account,
that covers the modeled Lambda requests and compute. Check other workloads and
budget separately for SnapStart, API Gateway and other services.

Before free allowances, core compute and requests cost about $0.50, or $2.45
with SnapStart. This excludes logs, artifacts, state, scheduler, DNS, secrets,
data transfer, retries, bulk imports and existing OCR charges. Monitor Neon
usage since a quota suspension would also prevent authentication.
Avoid a NAT gateway, provisioned concurrency, frequent
database polling and scheduled keep-warm requests. Retire unused SnapStart versions.

Benchmark without SnapStart first. If Lambda initialization dominates cold latency,
compare identical builds with and without SnapStart in the same region at equal memory.
Record end-to-end initialize, list, search and expand latency, errors,
Lambda init/restore duration, database connection time and billed duration.
Collect at least 30 samples per configuration, separating warm requests, cold
Lambda with warm DB, and both cold. Confirm actual cold starts from logs.
Proposed gates are warm search p95 below 1 s, cold first search p95 below 3 s
and projected monthly infrastructure under $2.50. If Neon wake time dominates,
SnapStart is unlikely to help. Revisit the budget before enabling it.

See [Lambda pricing](https://aws.amazon.com/lambda/pricing/),
[API Gateway pricing](https://aws.amazon.com/api-gateway/pricing/),
[Neon plans](https://neon.com/pricing).

## Implementation after the backup

### 1. Verify the stateless transport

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

### 2. Build the API with Terraform

Implemented in [infra](../infra/) and [the build script](../backend/scripts/build_lambda.py).
These are the design and verification criteria. Use the runbook for the current commands.

- Put configuration under `infra/`. Pin Terraform and the AWS provider, commit the
  provider lockfile and use encrypted, access-controlled state with locking.
  Use a local deploy script and review the plan before applying.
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

### 3. Connect the API to the restored Neon database

The [database configuration](../backend/app/core/config.py) uses an SQLAlchemy
URL object and verifies hostnames with a bundled CA list. Lambda uses the
[pooled endpoint](https://neon.com/docs/connect/connection-pooling) with
asyncpg, NullPool and transaction-local timeouts. Alembic rejects pooled hosts.
Use the direct endpoint for migration and dump/restore. Measure wake latency
on the deployed path with the database asleep.

### 4. Run bounded sync jobs

The [Lambda drain](../backend/sync/drain.py) saves completed section IDs
and the source version of each completed OneNote page. On resume it lists
the unfinished section again and skips unchanged completed pages. An
interrupted page starts over, including any OCR of attached PDF sheets.
Monitor `sync_page` durations and interruptions during the first deployed
sync. Revisit per-image checkpoints if individual pages repeatedly exceed
the worker budget or repeated OCR costs become significant.

[Daily discovery](../infra/worker.tf) also removes successful jobs seven days
after completion and failed or cancelled jobs after 30 days. Manual drains
and API-only deployments do not trigger cleanup.

The pending job itself records dispatch intent. The operating limits and
remaining delivery risks are in the [worker runbook](../infra/README.md#worker-operations).

Reuse [job leases, retries and reaping](../backend/app/repositories/sync_job_repository.py).
Replace the perpetual [poll loop](../backend/sync/worker.py) with a bounded drain.
Check [regional concurrency quotas](https://docs.aws.amazon.com/lambda/latest/dg/configuration-concurrency.html)
before setting reserved concurrency to one. Use a database lease with a fencing
token to prevent concurrent drains. Per-job leases alone allow different jobs
to run at once.

### Graph rate limits

The API, live MCP notebook listing and sync worker share one Neon row per
[Microsoft connection](connection-data-model.md). Search and snippet expansion read stored notes and spend
no Graph quota. No Redis service or periodic cleanup job is required.

- The [Graph client](../backend/app/clients/graph_client.py) asks for a slot
  before every HTTP attempt, including retries and subsequent pages.
- The [limiter](../backend/app/services/graph_rate_limiter.py) opens a short
  transaction and asks the [repository](../backend/app/repositories/graph_budget_repository.py)
  to read the connection's budget with `FOR UPDATE`. If the row is missing,
  the limiter creates it and rereads it under lock. Using the database clock,
  the limiter checks rolling limits of 100 starts per minute and 400 per hour.
  It saves the new start and commits before HTTP, releasing the lock. Failed
  attempts still count. A crash before sending can cost one unused slot.
- Graph 429 and 503 responses extend the shared cooldown using the numeric
  `Retry-After` delay, defaulting to 60 seconds on Lambda. A shorter cooldown
  cannot replace a longer one. The REST API returns 429 with a retry delay.
  The worker keeps committed progress and reschedules without sleeping.
- Local development and read-only probes use the same rolling limits in memory.
  They wait in-process and cannot coordinate across separate processes.

In a live predeployment check, the shared limiter used a temporary local
Postgres table and up to five concurrent OneNote reads. It started 100 requests
in 40.11 seconds, including 73 image downloads. There were 99 HTTP 200 responses,
one read timeout and no observed 429s. This was a single burst. Monitor timeouts
and throttling during the first deployed sync before tuning further.

### Worker recovery

1. Claim a job with a lease generation. Require the same generation for all
   checkpoint and completion writes so a timed-out owner cannot overwrite a retry.
2. Commit each completed page with its source version. Record a section only
   after all of its pages finish. Delete stale records only after a complete scan.
3. Stop before the invocation deadline. Commit progress, release the lease and
   schedule a continuation. A planned yield must not consume a failure attempt.
   Use [one-time schedules](https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html)
   for deferred retries with automatic cleanup. Avoid recursive Lambda invocation.
4. Reap expired leases on entry. With daily discovery disabled, a missed
   dispatch can remain pending indefinitely. Record pending dispatches in the
   job transaction, surface delivery failures and provide an idempotent manual
   drain. Test recovery after a crash between commit and dispatch.

Test duplicate events, interruption before and after commit, rate limits, an
expired cursor, a long PDF and a failed wake-up. Verify no duplicate pages,
cross-user reads, premature deletion or unbounded retry loops.

### 5. Resume on demand

Test login, search and expansion before starting the worker. Inspect pending jobs
and retry flags from the restored queue. Preview the pages eligible for processing
before allowing any Vision calls. Run a normal incremental sync on one notebook
with known unchanged content. Do not force a full refresh. If unchanged successful
pages trigger OCR, stop and investigate timestamps, IDs and status before continuing.
Pages edited during downtime and previous failures may legitimately need OCR.

Verify the results, worker retries and actual spend. Enable daily discovery only
when requested. If problems arise, disable triggers, stop writes, preserve the
current database and [pin the affected live aliases in Terraform](../infra/README.md#roll-back-a-lambda-release).
Keep the deployment stage unchanged and verify that another plan preserves
the rollback. Restore a backup into a separate
database for recovery if needed. Do not overwrite newer notes with the initial dump.
