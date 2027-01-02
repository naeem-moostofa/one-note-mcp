# OneNote MCP on Lambda

The [migration plan](../plans/serverless-migration.md) describes the cutover.
The existing state bucket is private, versioned and encrypted with SSE-S3 in
Ohio (`us-east-2`). Terraform uses S3 locking on `prod/terraform.tfstate.tflock`
in the default workspace. The IAM login, state bucket and AWS budget are
managed separately. This stack creates a separate private artifact bucket.

| Stage | Desired resources |
| --- | --- |
| `bootstrap` | Identity check only, for empty state before the first deployment |
| `alerts` | SNS topic, publisher policy and email subscription only. Optional disposable delivery test. |
| `api` | HTTP API, published Lambda with live alias, runtime role, logs and error alarm. No worker. |
| `manual` | API plus worker, continuation schedules, failure queue, alarms and a disabled daily schedule |
| `scheduled` | Same as manual with discovery enabled daily at 07:00 UTC |

**Stages describe the entire environment.** Moving backwards may destroy resources.
Keep the current stage for [code rollbacks](#roll-back-a-lambda-release). Never apply
bootstrap to an existing deployment. SnapStart is off unless `api_snapstart` is explicitly enabled.

## Roll back a Lambda release

Terraform owns both `live` aliases. By default each follows its function's newest
published version. A console-only rollback can be reversed by the next apply.
Record the desired versions in the tracked [releases.tf](releases.tf) file so
other checkouts and future plans retain them.

1. Pause releases. Record the current stage, live versions and configuration.
   Use `aws lambda get-alias --function-name onenote-mcp-api --name live --query FunctionVersion --profile onenote-mcp --region us-east-2`
   and repeat for the worker if deployed. Use `list-versions-by-function` and
   release records to identify a known-good version of each affected function.
   Each function has its own version numbers.
2. Verify compatibility with the live schema, SSM configuration and queued
   jobs. Pause triggers and let in-flight work settle if the worker is affected.
   An alias switch does not stop existing invocations or undo writes.
3. Edit the `release_versions` default in `releases.tf` and commit the change.
   For example, `default = { api = "12" }` keeps the API on version 12 while
   the worker follows new publishes. Preserve any other pins. Use the updated
   revision for every plan. A one-off CLI flag or an ignored local file will
   not carry over to another checkout.
4. Run `./infra/plan.ps1 -Stage <current-stage>` with the deployed build and
   settings. Terraform reads each pinned version and checks its sync flags
   and worker alias. Reject unexpected publishes, replacements, deletions or
   changes to other aliases. Apply the reviewed rollback at the same stage.
   If an emergency console switch already moved the alias, expect no alias diff.
5. Read back the aliases, smoke-test the affected paths and replan. Confirm
   there is no move back to the faulty version. Keep the pins until a fixed
   release has been reviewed. New versions can still publish while pinned.
   To promote, change the pin to a specific verified version or remove that
   key to resume following the newest publication. Verify the resulting plan
   and live versions again. An empty map resumes automatic promotion for both.

## Local checks

Run from the repository root with uv, Python 3.12 and Terraform 1.17.x.
Build before testing plans because the hashes are computed from the ZIPs.
The build targets Linux ARM64, uses hashed wheels from `backend/uv.lock`,
and writes to ignored `infra/dist/`. The worker exceeds the inline upload limit.
Only application Python files and selected dependencies enter the archives.

```powershell
Push-Location backend
uv sync --locked
uv run --locked python -m scripts.smoke_mcp_transport
uv run --locked python -m scripts.build_lambda
# Requires initdb, pg_ctl and pg_trgm installed. Creates a disposable local DB.
uv run --locked python -m scripts.smoke_drain
Pop-Location
# Or run the bash script directly on Linux ARM64 with Python 3.12.
wsl -d Ubuntu -- bash backend/scripts/check_lambda_zips.sh
terraform -chdir=infra init -backend=false -input=false -lockfile=readonly
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra validate
terraform -chdir=infra test
```

## Live plans

Use PowerShell 7.3+ and AWS CLI v2.32 or later. On a new machine configure the
profiles once. Use the account ID from the console, independent of the current
CLI login. The Terraform profile uses the CLI as a
[credential process](https://docs.aws.amazon.com/cli/latest/reference/configure/export-credentials.html)
to refresh temporary credentials. Do not run the export command by itself.

```powershell
$account = Read-Host 'Expected AWS account ID from the console'
aws configure set onenote_account_id $account --profile onenote-mcp
aws configure set region us-east-2 --profile onenote-mcp
aws configure set region us-east-2 --profile onenote-mcp-terraform
aws configure set credential_process 'aws configure export-credentials --profile onenote-mcp --format process' --profile onenote-mcp-terraform
```

Sign in as `onenote-mcp-deploy` using the IAM user sign-in URL. Change the
temporary password on first use and register a separate passkey under Security
credentials. Select this user in the [CLI browser sign-in](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html).

```powershell
aws login --profile onenote-mcp
# Configure alert_email first. Run the alerts-only stage only before any app deployment.
./infra/plan.ps1 -Stage alerts -TestAlarm
./infra/plan.ps1 -Stage api
./infra/plan.ps1 -Stage manual
```

The script verifies the identity before backend
initialization and never applies changes. The `OneNoteMCPDeploymentState`
policy allows local CLI login, password changes and passkey enrollment for this
user, state bucket inspection, read/write access to the state and lock, and
deletion of the lock only. AWS also attaches `IAMUserChangePassword` for the
first login. Review workload permissions, costs and the plan before deployment.
Keep secrets out of Terraform. AWS Billing manages the monthly budget separately.

## Deployment permissions

The account administrator manages three additional IAM policies outside the stack.
The [workload grant](iam/OneNoteMCPDeployWorkload.json) and
[runtime boundary](iam/OneNoteMCPRuntimeBoundary.json) are copies of the initial
configuration. Replace `ACCOUNT_ID` with the verified account number before
use. Keep the rendered copies outside the repo.

* Attach [OneNoteMCPDeployAlerts](iam/OneNoteMCPDeployAlerts.json) to the
  deployment user after replacing `ALERT_EMAIL` with the approved address.
  This grant limits the SNS topic, subscription endpoint, worker metric filter
  and test writes. Deletion is limited to the disposable alarm, filter and log group.

* Create `OneNoteMCPRuntimeBoundary` as a managed policy. Terraform sets it as
  the [permissions boundary](https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_boundaries.html)
  on the API, worker and schedule roles. Each role also needs its inline policy.
  Only the API and worker can read their own respective SSM parameters.
* Attach `OneNoteMCPDeployWorkload` to `onenote-mcp-deploy`. Role creation and
  inline policy writes require the boundary. The user cannot edit the boundary,
  pass arbitrary roles or directly read SSM secrets. Treat this identity as
  trusted with application data because it can change the code Lambda runs.
  It can replace build ZIPs but lacks permission to destroy the whole stack.
* The initial grant assumes a dedicated Ohio account/region. Creating the API
  requires the project name and tag. Its ID is unknown until creation, and
  [API Gateway v2 child resources](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-tagging-supported-resources.html)
  cannot rely on REST API tag inheritance. The initial grant can create and
  read routes, integrations and stages across Ohio HTTP and WebSocket APIs.
  **After the first API deployment**, have an administrator replace the first
  wildcard in each `/apis/*` ARN with the assigned API ID, remove the API
  creation and service-linked role creation grants, and rerun the plan.
  Do this before adding other APIs to the region.

## Verify alarm delivery before release

1. Store `alert_email` in the ignored `infra/alerts.auto.tfvars.json`. The
   email is sensitive and present in the private encrypted state and saved plans.
   Use the same address as the IAM grant. Budget email verification is separate.
2. Review and apply the `alerts` stage with `test_alarm=true` only while
   the app is undeployed. Expect the three SNS resources and a temporary
   log group, filter and alarm. For later retests, keep the deployed stage.
   Confirm the AWS SNS subscription email for `onenote-mcp-alerts` and
   ensure it leaves pending status before sending the test.
3. Send a synthetic event in Ohio. This uses the same JSON filter and SNS
   topic as the worker, with a separate metric and no production job.

```powershell
$argsAWS = @('--profile', 'onenote-mcp', '--region', 'us-east-2',
             '--log-group-name', '/onenote-mcp/delivery-test', '--log-stream-name', 'synthetic')
aws logs create-log-stream @argsAWS
$event = @{ timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
            message = '{"event":"sync_job","result":"failed","attempt":3}' }
aws logs put-log-events @argsAWS --log-events (ConvertTo-Json -InputObject @($event) -Compress)
```

4. Verify the transition to ALARM and **actual inbox receipt** for
   `onenote-mcp-delivery-test`. Record the time and result without addresses or
   confirmation links. Check spam. A repeat test requires another state transition.
   Reapply the same stage with `test_alarm=false` to remove the three test
   resources and revoke the test publisher. Leave the SNS route in place.
5. Before opening API traffic, verify the API error alarm targets the topic.
   Before manual sync, verify worker errors, visible dead letters and terminal
   job failures also target it. A new alarm email is sent on entry into ALARM,
   not for each failure while an alarm remains active.

## Before applying the API plan

1. Check deployment user MFA, the [budget recipient status](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-email-recipients.html)
   and the deployment policies above. Refresh the CLI session as the deployment
   user and rerun the API plan. A successful plan cannot prove that every
   write API call will be authorized.
2. Check the pooled Neon endpoint without passing passwords on the command line.
   From `backend/`, pipe the selected project's `neon connection-string --pooled
   --ssl verify-full --project-id <id>` to `uv run --locked python -m scripts.check_neon`.
   Verify the database and project separately before any schema change.
3. Stop readers and writers, back up the database, and confirm the current
   revision is `f7b3d1e9a204`. Run `uv run alembic upgrade head` from `backend/`
   with the direct host, `POSTGRES_TLS=true` and `POSTGRES_POOLED=false`.
   Verify revision `d40af8956b31`. This single migration renames
   `sync_jobs.connection_id`, adds sync progress fields and creates
   `graph_budgets`. Never migrate on Lambda startup.
   If a test database used an earlier draft, restore the pre-migration backup
   or roll back with that draft's code first. Do not stamp over a different schema.
   To return to pre-migration code, stop both packages and reconcile outstanding
   jobs before downgrading to `f7b3d1e9a204`. This drops progress fields and rate
   budgets while preserving page content and job history.
4. Stage each config out of band in the same region as an SSM Standard
   SecureString with the default SSM key. Use separate least-privilege DB roles
   where possible and preserve the original Fernet key. Pass JSON to the AWS SDK
   in memory. Do not store values in CLI arguments, tfvars, ZIPs or state.

   | Parameter | Required JSON keys |
   | --- | --- |
   | Both | `POSTGRES_HOST` (pooled), `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `TOKEN_ENCRYPTION_KEY`, `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET`, `MICROSOFT_AUTHORITY`, `MICROSOFT_SCOPES` |
   | `/onenote-mcp/api` | `APP_SESSION_SECRET`, `FRONTEND_ORIGIN`, plus `WORKOS_AUTHKIT_DOMAIN`, `WORKOS_API_KEY`, `WORKOS_CLIENT_ID` together for web OAuth |
   | `/onenote-mcp/worker` | `GOOGLE_CLOUD_VISION_API_KEY` |

   [Validation](../backend/lambda_config.py) rejects missing, extra or empty values.
   Secrets load once per cold start. Publish a new version after rotation and
   retire snapshots that contain old values.
5. Review the API-only plan first. After deployment register
   `<api_origin>/auth/microsoft/callback` with Microsoft and
   `<api_origin>/oauth/bridge/login` with WorkOS. Set the frontend
   `VITE_API_BASE_URL` to the API origin. Reconnect MCP clients at
   `<api_origin>/mcp/`. Check metadata, sign-in and cross-user access.
   API-only mode blocks sync enqueue but can still refresh notebook names,
   update the OAuth cache and write walkthrough state.

## Worker operations

Inspect pending and running rows before enabling manual sync. An event drains
the whole eligible queue and can incur Graph and Vision usage. Preview changes
first. The API commits the pending job before sending an asynchronous wake-up.
A failed dispatch returns an error and leaves the row pending. Repeat the
idempotent request or invoke the worker's live alias with `{"action":"drain"}`.
There is no idle poller. A lost wake-up will wait for the next trigger.

One transaction lock serializes claims. One running job holds a 16-minute lease
against a 14-minute Lambda limit. Every checkpoint verifies its generation.
One-time schedules handle deferred work and crash recovery. A watchdog can
wake an idle database once after work finishes. Completed section IDs and page
source times survive a yield. An incomplete section restarts its listing.
A page commit saves its full text and source version. An interrupted page
restarts from scratch and may repeat paid OCR calls, including PDF sheets.
Inspect the worker's `sync_page` events for `duration_ms` and `committed`.
Repeated interruptions on long pages are a reason to revisit finer checkpoints.
After 100 generations the worker stops yielding and fails the job for review.

At 07:00 UTC the existing EventBridge Scheduler discovery event invokes the
worker when daily sync is enabled. It first deletes rows in `sync_jobs`
finished more than seven days ago for successes or 30 days ago for failures
and cancellations. Active jobs and saved notes are unaffected. API-only and
manual sync have no scheduled cleanup. No extra Lambda or schedule is needed.

Inspect Lambda errors, the failed-event queue and structured `sync_job` results.
The terminal failure alarm matches committed `sync_job` events with
`result=failed`, including exhausted leases. Retries, yields and cancellations
do not trigger it. Reconcile Postgres before enabling daily discovery. A
crash between commit and log emission can lose a signal. A stuck pending
job, skipped content or a handled HTTP error can also escape these alarms.
