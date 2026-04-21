data "google_project" "current" {
  project_id = var.project_id
}



resource "google_artifact_registry_repository" "docker_repo" {
  location      = "europe-west9"
  repository_id = var.artifact_registry_repo
  description   = "Docker repo for Cloud Run image"
  format        = "DOCKER"
}

resource "google_project_service" "required" {
  for_each = toset([
    "run.googleapis.com",
    "iap.googleapis.com",
    "artifactregistry.googleapis.com",
    "storage.googleapis.com",
    "iam.googleapis.com",
    "cloudscheduler.googleapis.com"
  ])

  project            = var.project_id
  service            = each.key
  disable_on_destroy = false
}

resource "google_service_account" "cloud_run" {
  project      = var.project_id
  account_id   = var.service_account_id
  display_name = "${var.service_name} Cloud Run service account"

  depends_on = [google_project_service.required]
}

resource "google_storage_bucket" "persistent" {
  name                        = var.bucket_name
  location                    = var.bucket_location
  project                     = var.project_id
  uniform_bucket_level_access = true

  versioning {
    enabled = true
  }

  labels = var.labels

  depends_on = [google_project_service.required]
}

resource "google_storage_bucket_iam_member" "cloud_run_bucket_access" {
  bucket = google_storage_bucket.persistent.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${local.service_account_email}"
}

resource "google_project_iam_member" "cloud_run_artifact_registry_reader" {
  project = var.project_id
  role    = "roles/artifactregistry.reader"
  member  = "serviceAccount:${local.service_account_email}"
}

resource "google_cloud_run_v2_service" "service" {
  provider = google-beta

  name     = var.service_name
  location = var.region
  project  = var.project_id

  ingress     = var.ingress
  iap_enabled = true

  deletion_protection = false

  template {
    service_account = local.service_account_email
    timeout         = "${var.timeout_seconds}s"

    scaling {
      min_instance_count = var.min_instance_count
      max_instance_count = var.max_instance_count
    }

    containers {
      image = local.image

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

  labels = var.labels

  depends_on = [
    google_service_account.cloud_run,
    google_project_iam_member.cloud_run_artifact_registry_reader,
    google_storage_bucket_iam_member.cloud_run_bucket_access
  ]
}

resource "google_cloud_run_v2_service_iam_member" "iap_invoker" {
  project  = google_cloud_run_v2_service.service.project
  location = google_cloud_run_v2_service.service.location
  name     = google_cloud_run_v2_service.service.name

  role   = "roles/run.invoker"
  member = "serviceAccount:${local.iap_service_agent}"
}

resource "google_iap_web_cloud_run_service_iam_binding" "authorized_users" {
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.service.name

  role    = "roles/iap.httpsResourceAccessor"
  members = var.iap_authorized_members

  depends_on = [
    google_cloud_run_v2_service.service,
    google_cloud_run_v2_service_iam_member.iap_invoker
  ]
}