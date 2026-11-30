# Project exclusions attach to _Default without taking ownership of the existing sink.
resource "google_logging_project_exclusion" "requests" {
  name        = "${var.environment}-requests"
  description = "Keep OAuth callback URLs out of retained request logs"
  filter      = local.requests
  depends_on  = [google_project_service.apis]
}

resource "google_logging_project_exclusion" "audit_duplicate" {
  name        = "${var.environment}-audit-copy"
  description = "Only store application audit events in the dedicated 90 day bucket"
  filter      = local.audit
  depends_on  = [google_project_service.apis]
}

resource "google_logging_project_bucket_config" "audit" {
  project        = var.project_id
  location       = var.region
  bucket_id      = "${var.environment}-audit"
  retention_days = 90
  depends_on     = [google_project_service.apis]
}

resource "google_logging_project_sink" "audit" {
  name                   = "${var.environment}-audit"
  destination            = "logging.googleapis.com/${google_logging_project_bucket_config.audit.name}"
  filter                 = local.audit
  unique_writer_identity = true
}
