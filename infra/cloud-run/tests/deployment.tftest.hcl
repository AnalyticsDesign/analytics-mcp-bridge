mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "650000000001" }
  }
}

variables {
  project_id  = "example-project"
  region      = "asia-northeast1"
  environment = "ga4-bridge-test"
  namespace   = "5eece3b3-d715-45af-a472-04f5e4065aaf"
}

run "foundation_has_no_mcp_listener" {
  command = plan

  assert {
    condition     = length(google_cloud_run_v2_service.gateway) == 0 && length(google_cloud_scheduler_job.audit) == 0
    error_message = "Foundation should not add a public endpoint."
  }

  assert {
    condition     = google_firestore_database.bridge.point_in_time_recovery_enablement == "POINT_IN_TIME_RECOVERY_ENABLED" && google_firestore_backup_schedule.daily.retention == "604800s"
    error_message = "The database must have PITR and daily backup retention."
  }

  assert {
    condition     = length(google_firestore_field.ttl) == 10 && length(google_firestore_field.unindexed) == 2
    error_message = "Expired credentials and large definition/inventory payloads need different Firestore fields."
  }

  assert {
    condition     = google_project_iam_custom_role.ga_access_token.permissions == toset(["iam.serviceAccounts.getAccessToken"])
    error_message = "Runtime must only be granted GA reader access-token impersonation."
  }
}

run "private_rollout_stages_current_images" {
  command = plan

  variables {
    deployment = {
      gateway_image          = "asia-northeast1-docker.pkg.dev/example-project/ga4-bridge-test/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      upstream_image         = "asia-northeast1-docker.pkg.dev/example-project/ga4-bridge-test/upstream@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      google_client_id       = "sample.apps.googleusercontent.com"
      google_secret_version  = 4
      admin_identity_version = 1
    }
  }

  assert {
    condition     = !google_cloud_run_v2_service.gateway["active"].invoker_iam_disabled && length(google_cloud_scheduler_job.audit) == 0
    error_message = "Private staging must keep Invoker IAM active and skip the audit scheduler."
  }

  assert {
    condition     = google_cloud_run_v2_service.gateway["active"].template[0].containers[0].depends_on == tolist(["analytics"]) && length(google_cloud_run_v2_service.gateway["active"].template[0].containers[1].ports) == 0
    error_message = "Only the Gateway may expose a port, and it must start after Analytics."
  }
}

run "public_rollout_schedules_audience_bound_delivery" {
  command = plan

  variables {
    deployment = {
      gateway_image          = "asia-northeast1-docker.pkg.dev/example-project/ga4-bridge-test/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      upstream_image         = "asia-northeast1-docker.pkg.dev/example-project/ga4-bridge-test/upstream@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      google_client_id       = "sample.apps.googleusercontent.com"
      google_secret_version  = 4
      admin_identity_version = 1
      public_access          = true
    }
  }

  assert {
    condition     = google_cloud_run_v2_service.gateway["active"].invoker_iam_disabled
    error_message = "MCP clients use application OAuth once explicitly public."
  }

  assert {
    condition     = google_cloud_scheduler_job.audit["active"].http_target[0].oidc_token[0].audience == "${local.origin}/internal/audit-flush"
    error_message = "Audit delivery must use the fixed endpoint as audience."
  }
}

run "fixed_profile_pilot_configuration" {
  command = plan

  override_resource {
    target          = google_service_account.runtime
    override_during = plan
    values          = { email = "runtime@example-project.iam.gserviceaccount.com", member = "serviceAccount:runtime@example-project.iam.gserviceaccount.com" }
  }

  override_resource {
    target          = google_service_account.scheduler
    override_during = plan
    values          = { email = "scheduler@example-project.iam.gserviceaccount.com", member = "serviceAccount:scheduler@example-project.iam.gserviceaccount.com" }
  }

  override_resource {
    target          = google_service_account.reader[0]
    override_during = plan
    values          = { email = "reader@example-project.iam.gserviceaccount.com", member = "serviceAccount:reader@example-project.iam.gserviceaccount.com" }
  }

  variables {
    deployment = {
      gateway_image          = "asia-northeast1-docker.pkg.dev/example-project/ga4-bridge-test/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      upstream_image         = "asia-northeast1-docker.pkg.dev/example-project/ga4-bridge-test/upstream@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      google_client_id       = "sample.apps.googleusercontent.com"
      google_secret_version  = 4
      admin_identity_version = 1
      mcp_profile            = "fixed"
      fixed_profile_user_ids = ["reader0"]
      connection_profiles = {
        sales = {
          execution_project = "example-project", location = "US", source_project = "example-project",
          source_dataset    = "raw", views = ["example-project.reports.sales"], maximum_bytes_billed = 1000,
          free_account      = "free@example-project.iam.gserviceaccount.com", fixed_account = "fixed@example-project.iam.gserviceaccount.com"
        }
      }
    }
  }

  assert {
    condition = (
      jsondecode(google_secret_manager_secret_version.config["active"].secret_data).mcp_profile == "fixed" &&
      one(jsondecode(google_secret_manager_secret_version.config["active"].secret_data).fixed_profile_user_ids) == "reader0" &&
      jsondecode(google_secret_manager_secret_version.config["active"].secret_data).connection_profiles.sales.maximum_bytes_billed == 1000
    )
    error_message = "The Gateway config must retain the selected profile and pilot users."
  }
}
