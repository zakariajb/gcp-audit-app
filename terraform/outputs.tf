output "cloud_run_service_name" {
  value = google_cloud_run_v2_service.service.name
}

output "cloud_run_uri" {
  value = google_cloud_run_v2_service.service.uri
}

output "mounted_bucket_name" {
  value = google_storage_bucket.persistent.name
}

output "service_account_email" {
  value = local.service_account_email
}

output "iap_service_agent" {
  value = local.iap_service_agent
}