mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:user/onenote-mcp-deploy"
    }
  }
}

variables {
  release_versions = {}
  stage            = "bootstrap"
  aws_account_id   = "123456789012"
}

run "allow_deployment_user" {
  command = plan
}

run "reject_other_user" {
  command = plan
  override_data {
    target = data.aws_caller_identity.current
    values = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:user/other"
    }
  }
  expect_failures = [data.aws_caller_identity.current]
}

run "reject_root" {
  command = plan
  override_data {
    target = data.aws_caller_identity.current
    values = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:root"
    }
  }
  expect_failures = [data.aws_caller_identity.current]
}

run "reject_wrong_account" {
  command = plan
  variables {
    aws_account_id = "000000000000"
  }
  expect_failures = [data.aws_caller_identity.current]
}

run "reject_malformed_id" {
  command = plan
  variables {
    aws_account_id = "invalid"
  }
  expect_failures = [var.aws_account_id]
}
