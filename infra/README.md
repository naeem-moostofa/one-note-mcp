# AWS account check

This configuration verifies the exact IAM user in the expected AWS account.
The only infrastructure created so far is the separately managed IAM and S3
setup. No application resources are declared. The state bucket is private,
versioned and encrypted with SSE-S3 in Ohio (`us-east-2`). Terraform uses
S3 locking on `prod/terraform.tfstate.tflock` in the default workspace.

## Local checks

Run from the repository root with Terraform 1.17.x. The tests mock AWS and
require no credentials.

```powershell
terraform -chdir=infra init -backend=false -input=false -lockfile=readonly
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra validate
terraform -chdir=infra test
```

## Live check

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
./infra/plan.ps1
```

Expect zero resource changes. The script verifies the identity before backend
initialization and never applies changes. The `OneNoteMCPDeploymentState`
policy allows local CLI login, password changes and passkey enrollment for this
user, state bucket inspection, read/write access to the state and lock, and
deletion of the lock only. AWS also attaches `IAMUserChangePassword` for the
first login. Review workload permissions, costs and the plan before deployment.
Keep secrets out of Terraform. AWS Billing manages the monthly budget separately.
