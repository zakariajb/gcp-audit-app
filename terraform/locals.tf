locals {
  image = "${var.region}-docker.pkg.dev/${var.project_id}/${var.artifact_registry_repo}/${var.image_name}:${var.image_tag}"

  service_account_email = google_service_account.cloud_run.email

  iap_service_agent = "service-${data.google_project.current.number}@gcp-sa-iap.iam.gserviceaccount.com"

  job_name = "${var.service_name}-scheduled"
}