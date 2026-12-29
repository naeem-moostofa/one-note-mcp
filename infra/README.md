# OneNote MCP on Lambda

The [migration plan](../plans/serverless-migration.md) describes the cutover.
The existing state bucket is private, versioned and encrypted with SSE-S3 in
Ohio (`us-east-2`). Terraform uses S3 locking on `prod/terraform.tfstate.tflock`
in the default workspace. The IAM login, state bucket and AWS budget are
managed separately. This stack creates a separate private artifact bucket.

| Stage | Desired resources |
| --- | --- |
| `bootstrap` | Identity check only, for empty state before the first deployment |
| `api` | HTTP API, published Lambda with live alias, runtime role, logs and error alarm. No worker. |
| `manual` | API plus worker, continuation schedules, failure queue, alarms and a disabled daily schedule |
| `scheduled` | Same as manual with discovery enabled daily at 07:00 UTC |

**Stages describe the entire environment.** Moving backwards may destroy resources.
Use a previous published alias version to roll back code. Never apply bootstrap
to an existing deployment. SnapStart is off unless `api_snapstart` is explicitly enabled.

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

The account administrator manages two additional IAM policies outside the stack.
The [workload grant](iam/OneNoteMCPDeployWorkload.json) and
[runtime boundary](iam/OneNoteMCPRuntimeBoundary.json) are copies of the initial
configuration. Replace `ACCOUNT_ID` with the verified account number before
use. Keep the rendered copies outside the repo.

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

## Before applying the first plan

1. Check deployment user MFA, the [budget recipient status](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-email-recipients.html)
   and the deployment policies above. Refresh the CLI session as the deployment
   user and rerun the API plan. A successful plan cannot prove that every
   write API call will be authorized.
2. Check the pooled Neon endpoint without passing passwords on the command line.
   From `backend/`, pipe the selected project's `neon connection-string --pooled
   --ssl verify-full --project-id <id>` to `uv run --locked python -m scripts.check_neon`.
   Verify the database and project separately before any schema change.
3. At release time back up the database and use the direct host with
   `POSTGRES_TLS=true` and `POSTGRES_POOLED=false` to run `uv run alembic upgrade head`
   once. Revision `9a5d1718e652` is required even for API-only live Graph listing.
   Never run migrations on Lambda startup.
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
Each job caches successful OCR calls by image digest until terminal cleanup.
Vision can still repeat a call if the worker dies before the result commits.
After 100 generations the worker stops yielding and fails the job for review.

Inspect Lambda errors, the failed-event queue and structured `sync_job` results.
CloudWatch alarms currently have no notification actions. Application-level
failures handled inside the function may only appear in structured logs and
Postgres. Reconcile failed jobs before enabling the daily schedule.
