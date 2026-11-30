variable "project_id" {
  type     = string
  nullable = false
}

variable "region" {
  type     = string
  nullable = false
}

variable "environment" {
  description = "Dedicated environment name used for the service, baseline database, and resource names."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,18}[a-z0-9]$", var.environment))
    error_message = "Use a 4–20 character lowercase environment name."
  }
}

variable "namespace" {
  description = "Canonical UUID fixed for the lifetime of this environment, including recovery."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.namespace))
    error_message = "Use a lowercase canonical UUID."
  }
}

variable "existing_reader_email" {
  description = "Optional dedicated GA4 Viewer service account in this project, with no user keys."
  type        = string
  default     = null
  validation {
    condition     = var.existing_reader_email == null ? true : can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]@${var.project_id}\\.iam\\.gserviceaccount\\.com$", var.existing_reader_email))
    error_message = "The GA4 reader must be a dedicated service account in this project."
  }
}

variable "deployment" {
  description = "Set only after pushing both image digests, provisioning numbered secrets, and registering the Google redirect URI."
  default     = null
  type = object({
    gateway_image          = string
    upstream_image         = string
    google_client_id       = string
    google_secret_version  = number
    admin_identity_version = number
    required_recovery_id   = optional(string)
    restored_database      = optional(string)
    mcp_profile            = optional(string, "legacy")
    fixed_profile_user_ids = optional(list(string))
    connection_profiles = optional(map(object({
      execution_project    = string
      location             = string
      source_project       = string
      source_dataset       = string
      views                = list(string)
      free_account         = string
      fixed_account        = string
      maximum_bytes_billed = number
    })), {})
    enable_codex   = optional(bool, true)
    enable_chatgpt = optional(bool, true)
    public_access  = optional(bool, false)
  })

  validation {
    condition = var.deployment == null ? true : (
      contains(["legacy", "fixed"], var.deployment.mcp_profile) &&
      (var.deployment.fixed_profile_user_ids == null ? true : (
        length(distinct(var.deployment.fixed_profile_user_ids)) == length(var.deployment.fixed_profile_user_ids) &&
        alltrue([for uid in var.deployment.fixed_profile_user_ids : can(regex("^[A-Za-z0-9_-]{1,150}$", uid))])
      )) &&
      alltrue([for image in [var.deployment.gateway_image, var.deployment.upstream_image] :
        can(regex("^.+-docker\\.pkg\\.dev/[^@]+@sha256:[a-f0-9]{64}$", image))
      ]) &&
      can(regex("^[A-Za-z0-9_-]+\\.apps\\.googleusercontent\\.com$", var.deployment.google_client_id)) &&
      alltrue([for version in [var.deployment.google_secret_version, var.deployment.admin_identity_version] :
        version >= 1 && floor(version) == version
      ]) &&
      (var.deployment.restored_database == null ? var.deployment.required_recovery_id == null : (
        can(regex("^${var.environment}-restore-[a-z0-9]{1,20}$", var.deployment.restored_database)) &&
        can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.deployment.required_recovery_id))
      ))
    )
    error_message = "Use immutable Artifact Registry digests, a Google Web client ID, numbered Secret Manager versions, and a named database."
  }
}
