variable "alert_email" {
  type        = string
  sensitive   = true
  default     = null
  description = "Private SNS recipient. Supply locally outside Git. Stored in encrypted Terraform state."
  validation {
    condition     = var.stage == "bootstrap" || can(regex("^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$", var.alert_email))
    error_message = "Supply alert_email in a private .auto.tfvars file before provisioning."
  }
}

variable "test_alarm" {
  type        = bool
  default     = false
  description = "Provision a disposable log group, filter and alarm to verify delivery."
  validation {
    condition     = !var.test_alarm || var.stage != "bootstrap"
    error_message = "The delivery test requires the alerts stage or later."
  }
}

locals {
  alerts               = var.stage != "bootstrap"
  function_alarm_names = { for f in local.functions : f => "${local.prefix}-${f}-errors" }
  queue_alarm_name     = "${local.prefix}-dead-letters"
  failure_alarm_names  = merge(local.sync ? { worker = "${local.prefix}-sync-failed" } : {}, var.test_alarm ? { test = "${local.prefix}-delivery-test" } : {})
  alarm_names          = concat(values(local.function_alarm_names), local.sync ? [local.queue_alarm_name] : [], values(local.failure_alarm_names))
}

resource "aws_sns_topic" "alerts" {
  count = local.alerts ? 1 : 0
  name  = "${local.prefix}-alerts"
}

# Pre-authorize the first API alarm even while the alerts stage is idle.
resource "aws_sns_topic_policy" "alerts" {
  count = local.alerts ? 1 : 0
  arn   = aws_sns_topic.alerts[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "ProjectAlarmsOnly"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "sns:Publish"
      Resource  = aws_sns_topic.alerts[0].arn
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.aws_account_id }
        ArnEquals = {
          "aws:SourceArn" = [for name in sort(distinct(concat(local.alarm_names, ["${local.prefix}-api-errors"]))) :
          "arn:aws:cloudwatch:${local.region}:${var.aws_account_id}:alarm:${name}"]
        }
      }
    }]
  })
}

resource "aws_sns_topic_subscription" "email" {
  count     = local.alerts ? 1 : 0
  topic_arn = aws_sns_topic_policy.alerts[0].arn
  protocol  = "email"
  endpoint  = var.alert_email
  lifecycle {
    postcondition {
      condition     = !local.active || self.pending_confirmation == false
      error_message = "Confirm the SNS email subscription in the alerts stage before deploying the app."
    }
  }
}

resource "aws_cloudwatch_log_group" "test" {
  count             = var.test_alarm ? 1 : 0
  name              = "/onenote-mcp/delivery-test"
  retention_in_days = 1
}

resource "aws_cloudwatch_log_metric_filter" "terminal" {
  for_each       = local.failure_alarm_names
  name           = each.value
  log_group_name = each.key == "test" ? aws_cloudwatch_log_group.test[0].name : aws_cloudwatch_log_group.lambda["worker"].name
  pattern        = "{ $.event = \"sync_job\" && $.result = \"failed\" }"
  metric_transformation {
    name      = each.key == "test" ? "DeliveryTest" : "TerminalSyncFailures"
    namespace = "OneNoteMCP"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "terminal" {
  for_each            = local.failure_alarm_names
  alarm_name          = each.value
  alarm_description   = each.key == "test" ? "Isolated delivery test. No user jobs involved." : "A sync job exhausted its retries or continuation limit."
  alarm_actions       = [aws_sns_topic_policy.alerts[0].arn]
  namespace           = aws_cloudwatch_log_metric_filter.terminal[each.key].metric_transformation[0].namespace
  metric_name         = aws_cloudwatch_log_metric_filter.terminal[each.key].metric_transformation[0].name
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
}
