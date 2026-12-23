# Input variables for the Fantasy Football War Room GCP infrastructure.
# Never commit real project IDs or secret values; pass them via -var or a
# gitignored terraform.tfvars file.

variable "project_id" {
  description = "Google Cloud project ID where Secret Manager and IAM resources are provisioned."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID (6-30 lowercase letters, digits, or hyphens)."
  }
}

variable "region" {
  description = "Default Google Cloud region for regional resources (e.g., optional Cloud Run service)."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment label (dev, staging, or prod)."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "service_account_id" {
  description = "Account ID for the dedicated least-privilege agent runtime service account."
  type        = string
  default     = "war-room-agent-sa"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.service_account_id))
    error_message = "service_account_id must be 6-30 lowercase letters, digits, or hyphens."
  }
}

variable "api_key_secret_name" {
  description = "Secret Manager secret ID storing the Gemini API key (matches SECRET_MANAGER_API_KEY_NAME in infra/secrets.py)."
  type        = string
  default     = "GOOGLE_API_KEY"

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,255}$", var.api_key_secret_name))
    error_message = "api_key_secret_name may only contain letters, digits, underscores, and hyphens (1-255 chars)."
  }
}

variable "secret_replication_locations" {
  description = "Optional list of GCP regions for user-managed secret replication. Leave empty for automatic replication."
  type        = list(string)
  default     = []
}

variable "additional_secret_accessors" {
  description = "Optional extra IAM members (e.g., user:dev@example.com) granted roles/secretmanager.secretAccessor on the API key secret."
  type        = list(string)
  default     = []
}

variable "enable_cloud_run" {
  description = "Whether to also provision an optional authenticated Cloud Run v2 service for the agent."
  type        = bool
  default     = false
}

variable "cloud_run_service_name" {
  description = "Name of the optional Cloud Run v2 service."
  type        = string
  default     = "fantasy-football-war-room"
}

variable "container_image" {
  description = "Container image URI for the optional Cloud Run v2 service (required when enable_cloud_run is true)."
  type        = string
  default     = ""
}

variable "fast_model" {
  description = "Fast/low-cost Gemini model ID for coordinator, scout_agent, roster_agent, and compaction."
  type        = string
  default     = "gemini-3.5-flash-lite"
}

variable "reasoning_model" {
  description = "Higher-capability Gemini model ID for trade_agent."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "labels" {
  description = "Additional lowercase key/value labels applied to supported resources."
  type        = map(string)
  default     = {}
}
