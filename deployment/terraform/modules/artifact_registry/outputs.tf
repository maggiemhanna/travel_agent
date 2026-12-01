output "id" {
  description = "Fully qualified resource ID of the Artifact Registry repository."
  value       = google_artifact_registry_repository.this.id
}

output "name" {
  description = "Resource name of the Artifact Registry repository."
  value       = google_artifact_registry_repository.this.name
}

output "repository_id" {
  description = "Short repository ID of the Artifact Registry repository."
  value       = google_artifact_registry_repository.this.repository_id
}

output "repository_url" {
  description = "Docker image registry prefix URL (<location>-docker.pkg.dev/<project>/<repository_id>)."
  value       = "${var.location}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.this.repository_id}"
}
