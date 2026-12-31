mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:user/onenote-mcp-deploy"
    }
  }
  mock_resource "aws_lambda_function" {
    defaults = { version = "2" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-2:123456789012:onenote-mcp-alerts" }
  }
  mock_resource "aws_sns_topic_subscription" {
    defaults = { pending_confirmation = false }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/onenote-mcp-test" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:us-east-2:123456789012:onenote-mcp-failed" }
  }
  mock_resource "aws_apigatewayv2_api" {
    defaults = { execution_arn = "arn:aws:execute-api:us-east-2:123456789012:example" }
  }
}

override_resource {
  target = aws_lambda_alias.live["api"]
  values = {
    invoke_arn = "arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-2:123456789012:function:onenote-mcp-api:live/invocations"
  }
}

override_resource {
  target = aws_lambda_alias.live["worker"]
  values = {
    arn = "arn:aws:lambda:us-east-2:123456789012:function:onenote-mcp-worker:live"
  }
}

variables {
  aws_account_id   = "123456789012"
  alert_email      = "test@example.invalid"
  stage            = "manual"
  release_versions = { api = "1", worker = "1" }
}

override_data {
  target = data.aws_lambda_function.pinned["api"]
  values = {
    version = "1"
    environment = [{ variables = {
      SYNC_WORKER_ALIAS = "arn:aws:lambda:us-east-2:123456789012:function:onenote-mcp-worker:live"
    } }]
  }
}

override_data {
  target = data.aws_lambda_function.pinned["worker"]
  values = {
    version = "1"
    environment = [{ variables = {
      WORKER_ALIAS      = "arn:aws:lambda:us-east-2:123456789012:function:onenote-mcp-worker:live"
      SYNC_ENABLED      = "true"
      DISCOVERY_ENABLED = "false"
    } }]
  }
}

# Both applies use the mocked provider and share this test file's in-memory state.
run "publish_both" {
  command = apply
  variables { release_versions = {} }
  assert {
    condition     = aws_lambda_alias.live["api"].function_version == "2" && aws_lambda_alias.live["worker"].function_version == "2"
    error_message = "Start with both live aliases serving the new release."
  }
}

run "rollback_both" {
  command = apply
  assert {
    condition = alltrue([
      for name, alias in aws_lambda_alias.live :
      alias.name == "live" && alias.function_version == "1" && aws_lambda_function.app[name].version == "2"
    ]) && length(aws_lambda_alias.live) == 2
    error_message = "Both aliases must serve the older versions while version 2 stays published."
  }
}

run "keep_pins_during_alarm_change" {
  command = plan
  variables { test_alarm = true }
  assert {
    condition = (
      length(aws_cloudwatch_log_group.test) == 1 &&
      aws_lambda_alias.live["api"].function_version == "1" &&
      aws_lambda_alias.live["worker"].function_version == "1"
    )
    error_message = "An unrelated monitoring change must preserve rollback pins."
  }
  assert {
    condition = (
      aws_apigatewayv2_integration.proxy[0].integration_uri == aws_lambda_alias.live["api"].invoke_arn &&
      aws_lambda_permission.gateway[0].qualifier == "live" &&
      aws_scheduler_schedule.daily[0].target[0].arn == aws_lambda_alias.live["worker"].arn &&
      aws_lambda_function_event_invoke_config.worker[0].qualifier == "live" &&
      aws_lambda_function.app["api"].environment[0].variables["SYNC_WORKER_ALIAS"] == local.worker_alias
    )
    error_message = "API Gateway, worker dispatch and scheduled invocations must keep using the live aliases."
  }
}

run "promote_api_only" {
  command = plan
  variables { release_versions = { worker = "1" } }
  assert {
    condition     = aws_lambda_alias.live["api"].function_version == "2" && aws_lambda_alias.live["worker"].function_version == "1"
    error_message = "Removing the API pin must leave the worker pinned."
  }
}

run "promote_worker_only" {
  command = plan
  variables { release_versions = { api = "1" } }
  assert {
    condition     = aws_lambda_alias.live["api"].function_version == "1" && aws_lambda_alias.live["worker"].function_version == "2"
    error_message = "Removing the worker pin must leave the API pinned."
  }
}

run "unpin_both" {
  command = plan
  variables { release_versions = {} }
  assert {
    condition     = aws_lambda_alias.live["api"].function_version == "2" && aws_lambda_alias.live["worker"].function_version == "2"
    error_message = "An empty map must follow the published functions."
  }
}

run "reject_disabled_worker" {
  command = plan
  variables { stage = "api" }
  expect_failures = [var.release_versions]
}

run "pin_api_without_worker" {
  command = plan
  variables {
    stage            = "api"
    release_versions = { api = "1" }
  }
  override_data {
    target = data.aws_lambda_function.pinned["api"]
    values = {
      version     = "1"
      environment = [{ variables = { SYNC_WORKER_ALIAS = "" } }]
    }
  }
  assert {
    condition     = length(aws_lambda_alias.live) == 1 && aws_lambda_alias.live["api"].function_version == "1"
    error_message = "A compatible API release must be selectable without creating a worker."
  }
}

run "reject_unpublished_version" {
  command = plan
  variables { release_versions = { api = "$LATEST" } }
  expect_failures = [var.release_versions]
}

run "reject_misspelled_name" {
  command = plan
  variables { release_versions = { workre = "1" } }
  expect_failures = [var.release_versions]
}

run "reject_manual_worker_when_daily_expected" {
  command = plan
  variables { stage = "scheduled" }
  expect_failures = [data.aws_lambda_function.pinned["worker"]]
}

run "reject_sync_api_when_sync_disabled" {
  command = plan
  variables {
    stage            = "api"
    release_versions = { api = "1" }
  }
  expect_failures = [data.aws_lambda_function.pinned["api"]]
}
