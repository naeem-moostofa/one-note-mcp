variable "stage" {
  type        = string
  description = "Select the complete desired environment. Reducing the stage can delete resources."
  validation {
    condition     = contains(["bootstrap", "alerts", "api", "manual", "scheduled"], var.stage)
    error_message = "Choose bootstrap, api, manual or scheduled."
  }
}

variable "api_snapstart" {
  type        = bool
  default     = false
  description = "Optional benchmark only. Published versions can incur cache and restore charges."
}

locals {
  active    = contains(["api", "manual", "scheduled"], var.stage)
  sync      = contains(["manual", "scheduled"], var.stage)
  daily     = var.stage == "scheduled"
  functions = toset(local.sync ? ["api", "worker"] : local.active ? ["api"] : [])
  region    = "us-east-2"
  prefix    = "onenote-mcp"
  # Provisioned separately by the account administrator. The deployer cannot edit it.
  role_boundary  = "arn:aws:iam::${var.aws_account_id}:policy/OneNoteMCPRuntimeBoundary"
  worker_alias   = "arn:aws:lambda:${local.region}:${var.aws_account_id}:function:${local.prefix}-worker:live"
  schedule_role  = "arn:aws:iam::${var.aws_account_id}:role/${local.prefix}-schedule"
  schedule_group = "${local.prefix}-sync"
  packages       = { for f in local.functions : f => "${path.module}/dist/${f}.zip" }
}

# Dedicated artifact storage. The deployment identity's state access grants no
# access here. Never publish ZIPs in the source repository.
resource "aws_s3_bucket" "builds" {
  count  = local.active ? 1 : 0
  bucket = "onenote-mcp-builds-${var.aws_account_id}-${local.region}"
}

resource "aws_s3_bucket_public_access_block" "builds" {
  count                   = local.active ? 1 : 0
  bucket                  = aws_s3_bucket.builds[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_object" "zip" {
  for_each               = local.packages
  bucket                 = aws_s3_bucket.builds[0].id
  key                    = "${each.key}/${filesha256(each.value)}.zip"
  source                 = each.value
  source_hash            = filesha256(each.value)
  server_side_encryption = "AES256"
  depends_on             = [aws_s3_bucket_public_access_block.builds]
  lifecycle { create_before_destroy = true }
}

resource "aws_cloudwatch_log_group" "lambda" {
  for_each          = local.functions
  name              = "/aws/lambda/${local.prefix}-${each.key}"
  retention_in_days = 7
}

resource "aws_iam_role" "lambda" {
  for_each             = local.functions
  name                 = "${local.prefix}-${each.key}"
  permissions_boundary = local.role_boundary
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "lambda" {
  for_each = local.functions
  role     = aws_iam_role.lambda[each.key].id
  name     = "runtime"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.lambda[each.key].arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = "arn:aws:ssm:${local.region}:${var.aws_account_id}:parameter/${local.prefix}/${each.key}"
      }
      ], each.key == "api" && local.sync ? [{
        Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = local.worker_alias
      }] : [], each.key == "worker" ? [
      {
        Effect   = "Allow", Action = ["scheduler:CreateSchedule"]
        Resource = "arn:aws:scheduler:${local.region}:${var.aws_account_id}:schedule/${local.schedule_group}/wake-*"
      }
      ] : [], each.key == "worker" ? [
      {
        Effect    = "Allow", Action = ["iam:PassRole"], Resource = local.schedule_role
        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
      }
      ] : [], each.key == "worker" ? [
      { Effect = "Allow", Action = ["sqs:SendMessage"], Resource = aws_sqs_queue.failed[0].arn }
    ] : [])
  })
}

resource "aws_lambda_function" "app" {
  for_each         = local.functions
  function_name    = "${local.prefix}-${each.key}"
  role             = aws_iam_role.lambda[each.key].arn
  architectures    = ["arm64"]
  runtime          = "python3.12"
  handler          = "lambda_${each.key}.handler"
  s3_bucket        = aws_s3_object.zip[each.key].bucket
  s3_key           = aws_s3_object.zip[each.key].key
  source_code_hash = filebase64sha256(local.packages[each.key])
  memory_size      = each.key == "api" ? 512 : 2048
  timeout          = each.key == "api" ? 28 : 840
  publish          = true
  dynamic "snap_start" {
    for_each = each.key == "api" && var.api_snapstart ? [1] : []
    content { apply_on = "PublishedVersions" }
  }
  environment {
    variables = merge({
      CONFIG_PARAMETER = "/${local.prefix}/${each.key}"
      }, each.key == "api" ? tomap({
        MCP_SERVER_URL         = "${aws_apigatewayv2_api.http[0].api_endpoint}/mcp/"
        MICROSOFT_REDIRECT_URI = "${aws_apigatewayv2_api.http[0].api_endpoint}/auth/microsoft/callback"
        SYNC_WORKER_ALIAS      = local.sync ? local.worker_alias : ""
        }) : tomap({
        SYNC_ENABLED      = tostring(local.sync)
        DISCOVERY_ENABLED = tostring(local.daily)
        WORKER_ALIAS      = local.worker_alias
        SCHEDULE_GROUP    = local.schedule_group
        SCHEDULER_ROLE    = local.schedule_role
        FAILURE_QUEUE     = aws_sqs_queue.failed[0].arn
    }))
  }
  depends_on = [aws_iam_role_policy.lambda, aws_sns_topic_subscription.email]
}

resource "aws_lambda_alias" "live" {
  for_each      = local.functions
  name          = "live"
  function_name = aws_lambda_function.app[each.key].function_name
  function_version = contains(keys(var.release_versions), each.key) ? (
    data.aws_lambda_function.pinned[each.key].version
  ) : aws_lambda_function.app[each.key].version
}

resource "aws_cloudwatch_metric_alarm" "errors" {
  for_each            = local.functions
  alarm_name          = local.function_alarm_names[each.key]
  alarm_actions       = [aws_sns_topic_policy.alerts[0].arn]
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.app[each.key].function_name }
  period              = 300
  evaluation_periods  = 1
  statistic           = "Sum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
}
