# Terraform Infrastructure as Code for the Fantasy Football War Room.
#
# Provisions:
#   1. Required GCP APIs (Secret Manager, IAM, and optionally Cloud Run).
#   2. A dedicated runtime service account for the agent.
#   3. A Secret Manager secret container for GOOGLE_API_KEY (NO secret value is
#      ever stored in Terraform config or state; populate versions out-of-band).
#   4. Least-privilege roles/secretmanager.secretAccessor scoped strictly to that
#      single secret (not project-wide).
#   5. An optional, authenticated Cloud Run v2 service (enable_cloud_run = true)
#      injecting the secret by reference.
#
# Populate the secret value after apply (never commit the key):
#   printf '%s' "$API_KEY" | gcloud secrets versions add GOOGLE_API_KEY --data-file=-
#
# If GOOGLE_API_KEY was already created manually with gcloud, import it first:
#   terraform import -var="project_id=YOUR_PROJECT_ID" \
#     google_secret_manager_secret.google_api_key \
#     projects/YOUR_PROJECT_ID/secrets/GOOGLE_API_KEY

terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }

  # For shared or production deployments, configure a remote GCS state backend:
  # backend "gcs" {
  #   bucket = "your-terraform-state-bucket"
  #   prefix = "fantasy-football-war-room/state"
  # }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  common_labels = merge(
    {
      app         = "fantasy-football-war-room"
      environment = var.environment
      managed_by  = "terraform"
    },
    var.labels,
  )

  required_apis = toset(concat(
    [
      "secretmanager.googleapis.com",
      "iam.googleapis.com",
    ],
    var.enable_cloud_run ? ["run.googleapis.com"] : [],
  ))
}

resource "google_project_service" "required" {
  for_each = local.required_apis

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_service_account" "agent" {
  project      = var.project_id
  account_id   = var.service_account_id
  display_name = "Fantasy Football War Room Agent (${var.environment})"
  description  = "Dedicated least-privilege runtime identity for the War Room ADK agent."

  depends_on = [google_project_service.required]
}

# Secret container only — secret version payloads are added out-of-band via
# `gcloud secrets versions add` so credentials never enter Terraform state.
resource "google_secret_manager_secret" "google_api_key" {
  project   = var.project_id
  secret_id = var.api_key_secret_name
  labels    = local.common_labels

  replication {
    dynamic "auto" {
      for_each = length(var.secret_replication_locations) == 0 ? [1] : []
      content {}
    }

    dynamic "user_managed" {
      for_each = length(var.secret_replication_locations) > 0 ? [1] : []
      content {
        dynamic "replicas" {
          for_each = var.secret_replication_locations
          content {
            location = replicas.value
          }
        }
      }
    }
  }

  depends_on = [google_project_service.required]
}

# Secret-scoped (not project-wide) least-privilege access for the agent runtime SA.
resource "google_secret_manager_secret_iam_member" "agent_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.google_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_secret_manager_secret_iam_member" "additional_accessors" {
  for_each = toset(var.additional_secret_accessors)

  project   = var.project_id
  secret_id = google_secret_manager_secret.google_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value
}

# Optional Cloud Run v2 deployment (disabled by default to stay zero-server).
# No allUsers IAM binding is created, so callers must be authenticated via IAM.
resource "google_cloud_run_v2_service" "war_room" {
  count = var.enable_cloud_run && var.container_image != "" ? 1 : 0

  name                = var.cloud_run_service_name
  location            = var.region
  project             = var.project_id
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = var.environment == "prod"
  labels              = local.common_labels

  template {
    service_account = google_service_account.agent.email

    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
      }

      env {
        name  = "DATA_MODE"
        value = "mock"
      }

      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }

      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "FALSE"
      }

      env {
        name  = "USE_SECRET_MANAGER"
        value = "true"
      }

      env {
        name  = "SECRET_MANAGER_API_KEY_NAME"
        value = google_secret_manager_secret.google_api_key.secret_id
      }

      env {
        name  = "REQUIRE_HITL"
        value = "true"
      }

      env {
        name  = "WAR_ROOM_FAST_MODEL"
        value = var.fast_model
      }

      env {
        name  = "WAR_ROOM_REASONING_MODEL"
        value = var.reasoning_model
      }

      env {
        name = "GOOGLE_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.google_api_key.secret_id
            version = "latest"
          }
        }
      }
    }
  }

  depends_on = [
    google_project_service.required,
    google_secret_manager_secret_iam_member.agent_accessor,
  ]
}
