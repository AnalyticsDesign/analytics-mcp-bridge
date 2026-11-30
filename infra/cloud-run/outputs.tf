output "public_origin" {
  value = local.origin
}

output "google_redirect_uri" {
  value = "${local.origin}/auth/google/callback"
}

output "reader_email" {
  value = local.reader
}

output "build" {
  value = {
    repository = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.bridge.repository_id}"
    bucket     = google_storage_bucket.build.name
    account    = google_service_account.builder.name
    region     = var.region
    project    = var.project_id
  }
}

output "audit_log_id" {
  value = local.audit_id
}
