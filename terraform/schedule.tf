

resource "google_service_account" "scheduler_sa" {
  project      = var.project_id
  account_id   = var.scheduler_service_account_id
  display_name = "Cloud Scheduler service account for Cloud Run Job execution"
}

resource "google_cloud_run_v2_job" "daily_audit" {

  name     = local.job_name
  location = var.region
  project  = var.project_id

  template {
    template {
      service_account = local.service_account_email
      timeout         = "3600s"
      max_retries     = 0

      containers {
        image = local.image
        command = ["python3"]
        args    = ["runner.py"]

        env {
          name  = "SCRIPTS_DIR"
          value = "/persistent/scripts"
        }

        env {
          name  = "CSVS_DIR"
          value = "/persistent/csvs"
        }

        env {
          name  = "OPTIONS_DIR"
          value = "/persistent/options"
        }

        env {
          name  = "SCRIPT_TIMEOUT_SECONDS"
          value = "300"
        }

        env {
          name  = "CONTINUE_ON_ERROR"
          value = "true"
        }
      
        ports {
          container_port = var.container_port
        }

        resources {
          limits = {
            cpu    = var.cpu
            memory = var.memory
          }
        }

        dynamic "env" {
          for_each = var.env_vars
          content {
            name  = env.key
            value = env.value
          }
        }

        volume_mounts {
          name       = "persistent"
          mount_path = var.persistent_mount_path
        }
      }

      volumes {
        name = "persistent"

        gcs {
          bucket        = google_storage_bucket.persistent.name
          read_only     = var.persistent_volume_read_only
          mount_options = var.persistent_volume_mount_options
        }
      }
    }
  }

  labels = var.labels

  depends_on = [
    google_service_account.cloud_run,
    google_project_iam_member.cloud_run_artifact_registry_reader,
    google_storage_bucket_iam_member.cloud_run_bucket_access
  ]

}

resource "google_cloud_run_v2_job_iam_member" "scheduler_can_run_job" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.daily_audit.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler_sa.email}"
}

resource "google_cloud_scheduler_job" "daily_audit_trigger" {
  project     = var.project_id
  region      = var.scheduler_region
  name        = "${local.job_name}-daily-trigger"
  description = "Runs the Cloud Run job every day"
  schedule    = var.schedule_cron
  time_zone   = var.schedule_timezone

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.daily_audit.name}:run"

    headers = {
      "Content-Type" = "application/json"
    }

    body = base64encode("{}")

    oauth_token {
      service_account_email = google_service_account.scheduler_sa.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
}