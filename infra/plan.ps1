#requires -Version 7.3
# Run from a clean PowerShell session. Never applies changes.
param(
    [Parameter(Mandatory)]
    [ValidateSet('bootstrap', 'alerts', 'api', 'manual', 'scheduled')]
    [string]$Stage,
    [switch]$TestAlarm
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
foreach ($name in 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN',
                  'AWS_ROLE_ARN', 'AWS_WEB_IDENTITY_TOKEN_FILE') {
    if (Test-Path "Env:$name") { throw "Remove the $name override before running this check." }
}

$account = aws configure get onenote_account_id --profile onenote-mcp
if ($account -notmatch '^[0-9]{12}$') { throw 'Configure the expected account ID from the console.' }
$profileName = 'onenote-mcp-terraform'
$identity = aws sts get-caller-identity --profile $profileName --output json --no-cli-pager | ConvertFrom-Json
if ($identity.Account -ne $account -or
    $identity.Arn -cne "arn:aws:iam::${account}:user/onenote-mcp-deploy") {
    throw 'Wrong account or user. Run aws login --profile onenote-mcp as onenote-mcp-deploy.'
}

$bucket = "onenote-mcp-tfstate-$account-us-east-2-an"
$oldProfile = $env:AWS_PROFILE
try {
    $env:AWS_PROFILE = $profileName
    $allowed = '-backend-config=allowed_account_ids=["' + $account + '"]'
    terraform "-chdir=$PSScriptRoot" init -input=false -lockfile=readonly "-backend-config=bucket=$bucket" $allowed
    $test = $TestAlarm.IsPresent.ToString().ToLowerInvariant()
    terraform "-chdir=$PSScriptRoot" plan -input=false -lock-timeout=30s "-var=aws_account_id=$account" "-var=stage=$Stage" "-var=test_alarm=$test"
} finally {
    $env:AWS_PROFILE = $oldProfile
}
