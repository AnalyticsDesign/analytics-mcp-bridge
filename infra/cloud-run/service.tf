locals {
  deployed  = var.deployment == null ? {} : { active = var.deployment }
  public    = { for key, config in local.deployed : key => config if config.public_access }
  host      = trimprefix(local.origin, "https://")
  audit_url = "${local.origin}/internal/audit-flush"
}

resource "google_secret_manager_secret_version" "config" {
  for_each        = local.deployed
  secret          = google_secret_manager_secret.runtime["gateway-config"].id
  deletion_policy = "ABANDON"
  # Secret Manager is the read-only mount mechanism for this file. OAuth secret
  # and verified admin identity are provisioned separately and never enter state.
  secret_data = jsonencode(merge({
    project_id                = var.project_id
    firestore_database        = local.database
    namespace                 = var.namespace
    required_recovery_id      = each.value.required_recovery_id
    public_origin             = local.origin
    google_client_id          = each.value.google_client_id
    runtime_service_account   = google_service_account.runtime.email
    reader_service_account    = local.reader
    scheduler_service_account = google_service_account.scheduler.email
    registration_profiles     = each.value.enable_codex ? ["codex_cli_loopback_iss_v1"] : []
    registration_templates = each.value.enable_chatgpt ? [{
      client_name                = "ChatGPT"
      token_endpoint_auth_method = "none"
      redirect_uris              = ["https://chatgpt.com/connector_platform_oauth_redirect"]
    }] : []
    },
    length(each.value.connection_profiles) > 0 ? { connection_profiles = each.value.connection_profiles } : {},
    each.value.mcp_profile == "fixed" ? { mcp_profile = "fixed" } : {},
    each.value.fixed_profile_user_ids == null ? {} : { fixed_profile_user_ids = each.value.fixed_profile_user_ids },
  ))
  lifecycle {
    create_before_destroy = true
  }
}

resource "google_cloud_run_v2_service" "gateway" {
  for_each             = local.deployed
  name                 = local.service
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = each.value.public_access
  deletion_protection  = true

  scaling {
    min_instance_count = 0
    max_instance_count = 3
  }

  template {
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    service_account                  = google_service_account.runtime.email
    max_instance_request_concurrency = 8
    timeout                          = "180s"

    containers {
      name       = "gateway"
      image      = each.value.gateway_image
      depends_on = ["analytics"]

      ports {
        container_port = 8080
      }
      env {
        name  = "GA4_BRIDGE_CONFIG"
        value = "/var/run/ga4-bridge/config.json"
      }
      dynamic "env" {
        for_each = {
          GA4_BRIDGE_GOOGLE_CLIENT_SECRET = { key = "google-oauth", version = each.value.google_secret_version }
          BOOTSTRAP_ADMIN_IDENTITY        = { key = "admin-identity", version = each.value.admin_identity_version }
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.runtime[env.value.key].secret_id
              version = tostring(env.value.version)
            }
          }
        }
      }
      resources {
        limits            = { cpu = "1", memory = "1Gi" }
        cpu_idle          = false
        startup_cpu_boost = true
      }
      volume_mounts {
        name       = "gateway-config"
        mount_path = "/var/run/ga4-bridge"
      }
      startup_probe {
        period_seconds    = 5
        timeout_seconds   = 2
        failure_threshold = 36
        http_get {
          path = "/health"
          port = 8080
          http_headers {
            name  = "Host"
            value = local.host
          }
        }
      }
      liveness_probe {
        period_seconds    = 30
        timeout_seconds   = 2
        failure_threshold = 3
        http_get {
          path = "/health"
          port = 8080
          http_headers {
            name  = "Host"
            value = local.host
          }
        }
      }
    }

    containers {
      name  = "analytics"
      image = each.value.upstream_image
      resources {
        limits            = { cpu = "1", memory = "1Gi" }
        cpu_idle          = false
        startup_cpu_boost = true
      }
      startup_probe {
        period_seconds    = 5
        timeout_seconds   = 2
        failure_threshold = 36
        http_get {
          path = "/health"
          port = 9002
        }
      }
      liveness_probe {
        period_seconds    = 30
        timeout_seconds   = 2
        failure_threshold = 3
        http_get {
          path = "/health"
          port = 9002
        }
      }
    }

    volumes {
      name = "gateway-config"
      secret {
        secret = google_secret_manager_secret.runtime["gateway-config"].secret_id
        items {
          path    = "config.json"
          version = google_secret_manager_secret_version.config[each.key].version
          mode    = 292 # 0444. The product container runs as UID 10001.
        }
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  depends_on = [
    google_secret_manager_secret_iam_member.runtime,
    google_project_iam_member.firestore,
    google_service_account_iam_member.ga_reader,
    google_logging_project_exclusion.requests,
    google_logging_project_exclusion.audit_duplicate,
    google_logging_project_sink.audit,
    google_firestore_field.ttl,
    google_firestore_field.unindexed,
    google_firestore_field.restored_ttl,
    google_firestore_field.restored_unindexed,
  ]
}

resource "google_cloud_scheduler_job" "audit" {
  for_each         = local.public
  region           = var.region
  name             = "${var.environment}-audit"
  description      = "Deliver audit outbox entries and reconcile expired operations"
  schedule         = "* * * * *"
  time_zone        = "Etc/UTC"
  attempt_deadline = "65s"
  http_target {
    uri         = local.audit_url
    http_method = "POST"
    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = local.audit_url
    }
  }
  depends_on = [google_cloud_run_v2_service.gateway]
}
