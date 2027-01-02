mock_provider "aws" {
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-2:123456789012:onenote-mcp-alerts" }
  }
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:user/onenote-mcp-deploy"
    }
  }
}

variables {
  release_versions = {}
  aws_account_id   = "123456789012"
  stage            = "api"
  alert_email      = "test@example.invalid"
}

run "delivery_test_only" {
  command = plan
  variables {
    stage      = "alerts"
    test_alarm = true
  }
  assert {
    condition = (
      length(aws_lambda_function.app) == 0 && length(aws_s3_bucket.builds) == 0 &&
      length(aws_apigatewayv2_api.http) == 0 && length(aws_sns_topic_subscription.email) == 1 &&
      length(aws_cloudwatch_metric_alarm.terminal) == 1 &&
      aws_cloudwatch_metric_alarm.terminal["test"].metric_name == "DeliveryTest"
    )
    error_message = "Test delivery in isolation without deploying application resources."
  }
}

run "pending_subscription_blocks_api" {
  command = plan
  override_resource {
    override_during = plan
    target          = aws_sns_topic_subscription.email[0]
    values          = { pending_confirmation = true }
  }
  expect_failures = [aws_sns_topic_subscription.email[0]]
}

run "api_only" {
  command = plan
  assert {
    condition = (
      length(aws_cloudwatch_metric_alarm.errors["api"].alarm_actions) == 1 &&
      length(aws_cloudwatch_metric_alarm.terminal) == 0 && length(aws_cloudwatch_metric_alarm.failed) == 0
    )
    error_message = "Only the API error alarm should be routed."
  }
  assert {
    condition     = length(aws_lambda_function.app) == 1 && length(aws_scheduler_schedule.daily) == 0 && length(aws_lambda_function.app["api"].snap_start) == 0 && aws_lambda_function.app["api"].environment[0].variables["SYNC_WORKER_ALIAS"] == ""
    error_message = "The first stage must leave sync and SnapStart off."
  }
}

run "manual_sync" {
  command = plan
  variables { stage = "manual" }
  assert {
    condition = (
      length(aws_cloudwatch_metric_alarm.errors["worker"].alarm_actions) == 1 &&
      length(aws_cloudwatch_metric_alarm.failed[0].alarm_actions) == 1 &&
      length(aws_cloudwatch_metric_alarm.terminal["worker"].alarm_actions) == 1 &&
      aws_cloudwatch_log_metric_filter.terminal["worker"].pattern == "{ $.event = \"sync_job\" && $.result = \"failed\" }" &&
      length(local.alarm_names) == 4
    )
    error_message = "Route worker crashes, failed events and handled terminal job failures."
  }
  assert {
    condition = alltrue([
      for role in concat(values(aws_iam_role.lambda), aws_iam_role.schedule) :
      role.permissions_boundary == "arn:aws:iam::123456789012:policy/OneNoteMCPRuntimeBoundary"
    ]) && aws_s3_bucket.builds[0].bucket == "onenote-mcp-builds-123456789012-us-east-2"
    error_message = "All execution roles must be bounded and the artifact bucket must match the deployer's exact grant."
  }
  assert {
    condition     = length(aws_lambda_function.app) == 2 && aws_scheduler_schedule.daily[0].state == "DISABLED" && length(aws_sqs_queue.failed) == 1
    error_message = "Manual sync requires a failure queue and no daily discovery."
  }
}

run "daily_opt_in" {
  command = plan
  variables { stage = "scheduled" }
  assert {
    condition     = aws_scheduler_schedule.daily[0].state == "ENABLED"
    error_message = "The daily schedule needs explicit opt-in."
  }
}
