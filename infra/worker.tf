resource "aws_sqs_queue" "failed" {
  count                     = local.sync ? 1 : 0
  name                      = "${local.prefix}-failed"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_lambda_function_event_invoke_config" "worker" {
  count                        = local.sync ? 1 : 0
  function_name                = aws_lambda_function.app["worker"].function_name
  qualifier                    = aws_lambda_alias.live["worker"].name
  maximum_event_age_in_seconds = 3600
  maximum_retry_attempts       = 2
  destination_config {
    on_failure { destination = aws_sqs_queue.failed[0].arn }
  }
}

resource "aws_scheduler_schedule_group" "sync" {
  count = local.sync ? 1 : 0
  name  = local.schedule_group
}

resource "aws_iam_role" "schedule" {
  count                = local.sync ? 1 : 0
  name                 = "${local.prefix}-schedule"
  permissions_boundary = local.role_boundary
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.aws_account_id }
        ArnEquals    = { "aws:SourceArn" = aws_scheduler_schedule_group.sync[0].arn }
      }
    }]
  })
}

resource "aws_iam_role_policy" "schedule" {
  count = local.sync ? 1 : 0
  name  = "invoke-sync"
  role  = aws_iam_role.schedule[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_alias.live["worker"].arn },
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = aws_sqs_queue.failed[0].arn }
    ]
  })
}

resource "aws_scheduler_schedule" "daily" {
  count                        = local.sync ? 1 : 0
  name                         = "daily-discovery"
  group_name                   = aws_scheduler_schedule_group.sync[0].name
  state                        = local.daily ? "ENABLED" : "DISABLED"
  schedule_expression          = "cron(0 7 * * ? *)"
  schedule_expression_timezone = "UTC"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_lambda_alias.live["worker"].arn
    role_arn = aws_iam_role.schedule[0].arn
    input    = jsonencode({ action = "discover" })
    dead_letter_config { arn = aws_sqs_queue.failed[0].arn }
    retry_policy {
      maximum_event_age_in_seconds = 3600
      maximum_retry_attempts       = 2
    }
  }
  depends_on = [aws_iam_role_policy.schedule, aws_lambda_function_event_invoke_config.worker]
}

resource "aws_cloudwatch_metric_alarm" "failed" {
  count               = local.sync ? 1 : 0
  alarm_name          = local.queue_alarm_name
  alarm_actions       = [aws_sns_topic_policy.alerts[0].arn]
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.failed[0].name }
  period              = 300
  evaluation_periods  = 1
  statistic           = "Maximum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
}
