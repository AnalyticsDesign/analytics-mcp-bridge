locals {
  restored_database = try(var.deployment.restored_database, null)
  ttl_groups = toset([
    "oauth_codes", "oauth_tokens", "oauth_grants", "oauth_states", "oauth_consents",
    "admin_sessions", "admin_idempotency", "admin_cursors", "operations", "audit_outbox",
  ])
  unindexed_fields = {
    definition_versions = "canonical_json"
    inventory_snapshots = "payload_json"
  }
}

resource "google_firestore_database" "bridge" {
  name                              = var.environment
  location_id                       = var.region
  type                              = "FIRESTORE_NATIVE"
  concurrency_mode                  = "PESSIMISTIC"
  point_in_time_recovery_enablement = "POINT_IN_TIME_RECOVERY_ENABLED"
  delete_protection_state           = "DELETE_PROTECTION_ENABLED"
  deletion_policy                   = "ABANDON"
  depends_on                        = [google_project_service.apis]
}

resource "google_firestore_backup_schedule" "daily" {
  database  = google_firestore_database.bridge.name
  retention = "604800s"
  daily_recurrence {}
}

resource "google_firestore_field" "ttl" {
  for_each   = local.ttl_groups
  database   = google_firestore_database.bridge.name
  collection = each.key
  field      = "purge_at"

  index_config {}
  ttl_config {}
}

resource "google_firestore_field" "unindexed" {
  for_each   = local.unindexed_fields
  database   = google_firestore_database.bridge.name
  collection = each.key
  field      = each.value

  index_config {}
}

# Clone/restore is performed while offline; the source's protection remains in place.
resource "google_firestore_backup_schedule" "restored_daily" {
  count     = local.restored_database == null ? 0 : 1
  database  = local.restored_database
  retention = "604800s"
  daily_recurrence {}
}

resource "google_firestore_field" "restored_ttl" {
  for_each   = local.restored_database == null ? toset([]) : local.ttl_groups
  database   = local.restored_database
  collection = each.key
  field      = "purge_at"

  index_config {}
  ttl_config {}
}

resource "google_firestore_field" "restored_unindexed" {
  for_each   = local.restored_database == null ? {} : local.unindexed_fields
  database   = local.restored_database
  collection = each.key
  field      = each.value

  index_config {}
}
