output "id" {
  description = "Fully qualified resource ID of the Cloud Run v2 service."
  value       = google_cloud_run_v2_service.this.id
}

output "name" {
  description = "Name of the Cloud Run v2 service."
  value       = google_cloud_run_v2_service.this.name
}

output "location" {
  description = "Region where the Cloud Run v2 service is deployed."
  value       = google_cloud_run_v2_service.this.location
}

output "uri" {
  description = "HTTPS endpoint URI of the Cloud Run v2 service."
  value       = google_cloud_run_v2_service.this.uri
}
