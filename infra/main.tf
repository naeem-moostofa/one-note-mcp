terraform {
  required_version = "~> 1.17.0"

  # plan.ps1 supplies the account-specific bucket and account allowlist.
  backend "s3" {
    region       = "us-east-2"
    key          = "prod/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "aws_account_id" {
  description = "Expected AWS account ID from the console, supplied locally."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Use a 12-digit AWS account ID without separators."
  }
}

provider "aws" {
  region              = "us-east-2"
  allowed_account_ids = [var.aws_account_id]

  default_tags {
    tags = {
      Project   = "OneNoteMCP"
      ManagedBy = "Terraform"
    }
  }
}

data "aws_caller_identity" "current" {
  lifecycle {
    postcondition {
      condition     = self.account_id == var.aws_account_id && self.arn == "arn:aws:iam::${var.aws_account_id}:user/onenote-mcp-deploy"
      error_message = "Sign in as onenote-mcp-deploy in the expected AWS account."
    }
  }
}
