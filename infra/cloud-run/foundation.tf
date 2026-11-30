locals {
  service  = var.environment
  reader   = var.existing_reader_email == null ? google_service_account.reader[0].email : var.existing_reader_email
  database = coalesce(try(var.deployment.restored_database, null), google_firestore_database.bridge.name)
  origin   = "https://${local.service}-${data.google_project.target.number}.${var.region}.run.app"
  audit_id = "ga4-bridge-audit-${var.namespace}"
  audit    = "logName=\"projects/${var.project_id}/logs/${local.audit_id}\""
  requests = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${local.service}\"",
    "resource.labels.location=\"${var.region}\"",
    "log_id(\"run.googleapis.com/requests\")",
  ])
  secret_names = toset(["google-oauth", "admin-identity", "gateway-config"])
}

resource "google_project_service" "apis" {
  for_each = toset([
    "analyticsadmin.googleapis.com",
    "analyticsdata.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudscheduler.googleapis.com",
    "firestore.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])

  service            = each.key
  disable_on_destroy = false
}

data "google_project" "target" {}

resource "google_service_account" "runtime" {
  account_id   = "${var.environment}-runtime"
  display_name = "${var.environment} Cloud Run runtime"
  depends_on   = [google_project_service.apis]
}

resource "google_service_account" "reader" {
  count        = var.existing_reader_email == null ? 1 : 0
  account_id   = "${var.environment}-reader"
  display_name = "${var.environment} Google Analytics reader"
  depends_on   = [google_project_service.apis]
}

resource "google_service_account" "scheduler" {
  account_id   = "${var.environment}-scheduler"
  display_name = "${var.environment} audit delivery"
  depends_on   = [google_project_service.apis]
}

resource "google_service_account" "builder" {
  account_id   = "${var.environment}-build"
  display_name = "${var.environment} container builder"
  depends_on   = [google_project_service.apis]
}

resource "google_project_iam_custom_role" "ga_access_token" {
  project     = var.project_id
  role_id     = "${replace(var.environment, "-", "_")}_ga_read_token"
  title       = "${var.environment} GA reader access token"
  permissions = ["iam.serviceAccounts.getAccessToken"]
  depends_on  = [google_project_service.apis]
}

resource "google_service_account_iam_member" "ga_reader" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${local.reader}"
  role               = google_project_iam_custom_role.ga_access_token.name
  member             = google_service_account.runtime.member

  lifecycle {
    create_before_destroy = true
  }
}

resource "google_project_iam_member" "firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = google_service_account.runtime.member

  condition {
    title      = "${var.environment}-database"
    expression = "resource.name == 'projects/${var.project_id}/databases/${local.database}'"
  }
}

resource "google_project_iam_member" "log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = google_service_account.runtime.member
}

resource "google_secret_manager_secret" "runtime" {
  for_each  = local.secret_names
  secret_id = "${var.environment}-${each.key}"
  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "runtime" {
  for_each  = google_secret_manager_secret.runtime
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.runtime.member
}

resource "google_artifact_registry_repository" "bridge" {
  location      = var.region
  repository_id = var.environment
  format        = "DOCKER"
  docker_config {
    immutable_tags = true
  }
  depends_on = [google_project_service.apis]
}

resource "google_artifact_registry_repository_iam_member" "builder" {
  location   = google_artifact_registry_repository.bridge.location
  repository = google_artifact_registry_repository.bridge.repository_id
  role       = "roles/artifactregistry.writer"
  member     = google_service_account.builder.member
}

resource "google_storage_bucket" "build" {
  name                        = "${var.environment}-build-${data.google_project.target.number}"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  soft_delete_policy {
    retention_duration_seconds = 0
  }
  lifecycle_rule {
    action {
      type = "Delete"
    }
    condition {
      age = 1
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "builder" {
  for_each = toset(["roles/storage.objectAdmin", "roles/storage.legacyBucketReader"])
  bucket   = google_storage_bucket.build.name
  role     = each.key
  member   = google_service_account.builder.member
}
