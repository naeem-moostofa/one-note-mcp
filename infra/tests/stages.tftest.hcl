mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:user/onenote-mcp-deploy"
    }
  }
}

variables {
  aws_account_id = "123456789012"
  stage          = "api"
}

run "api_only" {
  command = plan
  assert {
    condition     = length(aws_lambda_function.app) == 1 && length(aws_scheduler_schedule.daily) == 0 && length(aws_lambda_function.app["api"].snap_start) == 0 && aws_lambda_function.app["api"].environment[0].variables["SYNC_WORKER_ALIAS"] == ""
    error_message = "The first stage must leave sync and SnapStart off."
  }
}

run "manual_sync" {
  command = plan
  variables { stage = "manual" }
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
