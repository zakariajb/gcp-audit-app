project_id       = "project"
region           = "europe-west9"
scheduler_region = "europe-west1"

service_name           = "gcp-audit"
artifact_registry_repo = "gcp-audit"
image_name             = "gcp-audit-image"
image_tag              = "latest"

bucket_name     = "gcp-audit-persistent"
bucket_location = "EU"

container_port     = 8080
cpu                = "1"
memory             = "1024Mi"
min_instance_count = 1
max_instance_count = 1
timeout_seconds    = 300

persistent_mount_path       = "/persistent"
persistent_volume_read_only = false

persistent_volume_mount_options = [
  "implicit-dirs=true"
]

env_vars = {
  APP_ENV = "prod"
}

service_account_id = "audit-cloudrun-sa"

iap_authorized_members = [
  "user:zakariajb99@gmail.com",
]

labels = { env = "prod" }