variable "project_id" {
  description = "GCP project ID"
  type        = string
}

variable "region" {
  description = "Cloud Run region"
  type        = string
}

variable "scheduler_region" {
  description = "Cloud Run region"
  type        = string
}

variable "service_name" {
  description = "Cloud Run service name"
  type        = string
}


variable "artifact_registry_repo" {
  description = "Artifact Registry repository name"
  type        = string
}

variable "image_name" {
  description = "Container image name in Artifact Registry"
  type        = string
}

variable "image_tag" {
  description = "Container image tag"
  type        = string
  default     = "latest"
}

variable "container_port" {
  description = "Container listening port"
  type        = number
  default     = 8080
}

variable "service_account_id" {
  description = "Service account ID for Cloud Run"
  type        = string
  default     = null
}

variable "bucket_name" {
  description = "GCS bucket to create and mount in Cloud Run"
  type        = string
}

variable "bucket_location" {
  description = "GCS bucket location"
  type        = string
  default     = "EU"
}

variable "persistent_mount_path" {
  description = "Mount path inside the Cloud Run container"
  type        = string
  default     = "/persistent"
}

variable "persistent_volume_read_only" {
  description = "Mount the GCS bucket read-only"
  type        = bool
  default     = false
}

variable "persistent_volume_mount_options" {
  description = "Optional Cloud Storage FUSE mount options"
  type        = list(string)
  default     = []
}

variable "cpu" {
  description = "CPU limit for the container"
  type        = string
  default     = "1"
}

variable "memory" {
  description = "Memory limit for the container"
  type        = string
  default     = "512Mi"
}

variable "min_instance_count" {
  description = "Minimum number of Cloud Run instances"
  type        = number
  default     = 0
}

variable "max_instance_count" {
  description = "Maximum number of Cloud Run instances"
  type        = number
  default     = 3
}

variable "timeout_seconds" {
  description = "Request timeout in seconds"
  type        = number
  default     = 300
}

variable "ingress" {
  description = "Cloud Run ingress setting"
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
}

variable "scheduler_service_account_id" {
  type    = string
  default = "gcp-audit-job-scheduler"
}

variable "schedule_cron" {
  type    = string
  default = "0 0 * * *"
}

variable "schedule_timezone" {
  type    = string
  default = "Europe/Paris"
}

variable "env_vars" {
  description = "Environment variables for the container"
  type        = map(string)
  default     = {}
}

variable "iap_authorized_members" {
  description = "Members authorized through IAP, for example users and groups"
  type        = list(string)
  default     = []
}

variable "labels" {
  description = "Labels to apply where supported"
  type        = map(string)
  default     = {}
}