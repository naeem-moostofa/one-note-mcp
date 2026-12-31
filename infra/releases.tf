# Commit rollback pins here so every checkout uses the same live versions.
# Example: default = { api = "12", worker = "7" }. Omit a key to follow new publishes.
variable "release_versions" {
  type        = map(string)
  default     = {}
  nullable    = false
  description = "Published Lambda versions to keep live during a rollback."

  validation {
    condition = alltrue([
      for name, version in var.release_versions :
      contains(local.functions, name) && can(regex("^[1-9][0-9]*$", version))
    ])
    error_message = "Pin only functions in the current stage (api or worker) to positive published version numbers."
  }
}

# Read the existing numbered version during planning. Its environment is frozen
# at publication, so switching an alias can also change how sync is triggered.
data "aws_lambda_function" "pinned" {
  for_each      = var.release_versions
  function_name = "${local.prefix}-${each.key}"
  qualifier     = each.value

  lifecycle {
    postcondition {
      condition = self.version == each.value && try(
        each.key == "api" ? (
          self.environment[0].variables["SYNC_WORKER_ALIAS"] == (local.sync ? local.worker_alias : "")
          ) : (
          self.environment[0].variables["SYNC_ENABLED"] == "true" &&
          self.environment[0].variables["DISCOVERY_ENABLED"] == tostring(local.daily) &&
          self.environment[0].variables["WORKER_ALIAS"] == local.worker_alias
        ), false
      )
      error_message = "The pinned ${each.key} version must match the requested version and the current stage's sync settings."
    }
  }
}
