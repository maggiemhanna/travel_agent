module "docker_repo" {
  source = "./modules/artifact_registry"

  project_id    = var.project_id
  location      = var.region
  repository_id = var.repository_id
  description   = "Docker repository for Travel Agent microservices (${var.environment})"
  format        = "DOCKER"
  keep_count    = 15

  depends_on = [google_project_service.required_apis]
}

module "docker_repo_secondary" {
  count  = local.enable_secondary_region ? 1 : 0
  source = "./modules/artifact_registry"

  project_id    = var.project_id
  location      = var.secondary_region
  repository_id = var.repository_id
  description   = "Secondary warm-region Docker repository for Travel Agent microservices (${var.environment})"
  format        = "DOCKER"
  keep_count    = 15

  depends_on = [google_project_service.required_apis]
}

# Zero-downtime state migration from root resources to child modules
moved {
  from = google_artifact_registry_repository.docker_repo
  to   = module.docker_repo.google_artifact_registry_repository.this
}

moved {
  from = google_artifact_registry_repository.docker_repo_secondary[0]
  to   = module.docker_repo_secondary[0].google_artifact_registry_repository.this
}

locals {
  enable_secondary_region            = var.secondary_region != "" && var.secondary_region != var.region
  artifact_registry_prefix           = module.docker_repo.repository_url
  secondary_artifact_registry_prefix = local.enable_secondary_region ? module.docker_repo_secondary[0].repository_url : ""
}
