# ------------------------------------------------------------------------------
# 0. Project Metadata, Deterministic CORS & Production Security Guardrails
# ------------------------------------------------------------------------------
data "google_project" "current" {
  project_id = var.project_id
}

locals {
  deterministic_frontend_origins = compact([
    "https://frontend-${data.google_project.current.number}.${var.region}.run.app",
    local.enable_secondary_region ? "https://frontend-${data.google_project.current.number}.${var.secondary_region}.run.app" : "",
  ])

  resolved_allowed_origins = (
    trimspace(var.allowed_origins) != ""
    ? var.allowed_origins
    : join(",", local.deterministic_frontend_origins)
  )

  common_backend_env = {
    GOOGLE_GENAI_USE_VERTEXAI         = "1"
    GOOGLE_CLOUD_PROJECT              = var.project_id
    GOOGLE_API_USE_MTLS               = "never"
    GOOGLE_API_USE_CLIENT_CERTIFICATE = "false"
    FALLBACK_GEMINI_MODEL             = var.fallback_gemini_model
    GEMINI_MODEL_LOCATION             = var.gemini_model_location
    ALLOWED_ORIGINS                   = local.resolved_allowed_origins
  }

  conversational_session_env = {
    CONVERSATIONAL_MODEL    = var.conversational_model
    SESSION_BACKEND         = var.session_backend
    VERTEX_AGENT_ENGINE_ID  = local.resolved_vertex_agent_engine_id
    VERTEX_SESSION_LOCATION = var.vertex_session_location
  }
}

resource "terraform_data" "prod_security_guardrails" {
  lifecycle {
    precondition {
      condition = (
        var.environment != "prod" || (
          trimspace(local.resolved_allowed_origins) != "" &&
          trimspace(local.resolved_allowed_origins) != "*" &&
          !contains([for origin in split(",", local.resolved_allowed_origins) : trimspace(origin)], "*")
        )
      )
      error_message = "Production environment cannot use empty or wildcard '*' in ALLOWED_ORIGINS. Leave allowed_origins empty to auto-resolve deterministic Cloud Run frontend origins or specify explicit HTTPS origins."
    }
  }
}

# ------------------------------------------------------------------------------
# 1. Flights Search Backend Service — Primary Region (flights-search-app)
# ------------------------------------------------------------------------------
module "flights_search" {
  count  = var.deploy_cloud_run_services ? 1 : 0
  source = "./modules/cloud_run_service"

  project_id           = var.project_id
  name                 = "flights-search-app"
  location             = var.region
  image                = "${local.artifact_registry_prefix}/flights-search-app:${var.image_tag}"
  service_account      = google_service_account.agent_runtime.email
  cpu                  = var.backend_cpu
  memory               = var.backend_memory
  cpu_idle             = var.min_instances == 0
  min_instances        = var.min_instances
  max_instances        = var.max_instances
  timeout              = var.backend_timeout
  ingress              = var.backend_ingress
  invoker_iam_disabled = var.allow_public_access
  deletion_protection  = var.environment == "prod"

  env_vars = merge(local.common_backend_env, {
    GOOGLE_CLOUD_LOCATION = var.region
    FLIGHTS_SEARCH_MODEL  = var.flights_search_model
  })

  depends_on = [
    terraform_data.prod_security_guardrails,
    google_project_service.required_apis,
    module.docker_repo,
    google_project_iam_member.agent_runtime_roles,
  ]
}

# ------------------------------------------------------------------------------
# 2. Conversational Multi-Agent Workflow Service — Primary Region (conversational-app)
# ------------------------------------------------------------------------------
module "conversational" {
  count  = var.deploy_cloud_run_services ? 1 : 0
  source = "./modules/cloud_run_service"

  project_id           = var.project_id
  name                 = "conversational-app"
  location             = var.region
  image                = "${local.artifact_registry_prefix}/conversational-app:${var.image_tag}"
  service_account      = google_service_account.agent_runtime.email
  cpu                  = var.backend_cpu
  memory               = var.backend_memory
  cpu_idle             = var.min_instances == 0
  min_instances        = var.min_instances
  max_instances        = var.max_instances
  timeout              = var.backend_timeout
  session_affinity     = true
  ingress              = var.backend_ingress
  invoker_iam_disabled = var.allow_public_access
  deletion_protection  = var.environment == "prod"

  env_vars = merge(local.common_backend_env, local.conversational_session_env, {
    GOOGLE_CLOUD_LOCATION = var.region
  })

  depends_on = [
    terraform_data.prod_security_guardrails,
    google_project_service.required_apis,
    module.docker_repo,
    google_project_iam_member.agent_runtime_roles,
  ]
}

# ------------------------------------------------------------------------------
# 3. Warm Secondary Region Backend Services (enabled when secondary_region != "")
# ------------------------------------------------------------------------------
module "flights_search_secondary" {
  count  = var.deploy_cloud_run_services && local.enable_secondary_region ? 1 : 0
  source = "./modules/cloud_run_service"

  project_id           = var.project_id
  name                 = "flights-search-app"
  location             = var.secondary_region
  image                = "${local.secondary_artifact_registry_prefix}/flights-search-app:${var.image_tag}"
  service_account      = google_service_account.agent_runtime.email
  cpu                  = var.backend_cpu
  memory               = var.backend_memory
  cpu_idle             = var.secondary_min_instances == 0
  min_instances        = var.secondary_min_instances
  max_instances        = var.max_instances
  timeout              = var.backend_timeout
  ingress              = var.backend_ingress
  invoker_iam_disabled = var.allow_public_access
  deletion_protection  = var.environment == "prod"

  env_vars = merge(local.common_backend_env, {
    GOOGLE_CLOUD_LOCATION = var.secondary_region
    FLIGHTS_SEARCH_MODEL  = var.flights_search_model
  })

  depends_on = [
    terraform_data.prod_security_guardrails,
    google_project_service.required_apis,
    module.docker_repo_secondary,
    google_project_iam_member.agent_runtime_roles,
  ]
}

module "conversational_secondary" {
  count  = var.deploy_cloud_run_services && local.enable_secondary_region ? 1 : 0
  source = "./modules/cloud_run_service"

  project_id           = var.project_id
  name                 = "conversational-app"
  location             = var.secondary_region
  image                = "${local.secondary_artifact_registry_prefix}/conversational-app:${var.image_tag}"
  service_account      = google_service_account.agent_runtime.email
  cpu                  = var.backend_cpu
  memory               = var.backend_memory
  cpu_idle             = var.secondary_min_instances == 0
  min_instances        = var.secondary_min_instances
  max_instances        = var.max_instances
  timeout              = var.backend_timeout
  session_affinity     = true
  ingress              = var.backend_ingress
  invoker_iam_disabled = var.allow_public_access
  deletion_protection  = var.environment == "prod"

  env_vars = merge(local.common_backend_env, local.conversational_session_env, {
    GOOGLE_CLOUD_LOCATION = var.secondary_region
  })

  depends_on = [
    terraform_data.prod_security_guardrails,
    google_project_service.required_apis,
    module.docker_repo_secondary,
    google_project_iam_member.agent_runtime_roles,
  ]
}

# ------------------------------------------------------------------------------
# 4. React + Nginx Frontend Service — Primary Region (frontend)
# ------------------------------------------------------------------------------
module "frontend" {
  count  = var.deploy_cloud_run_services ? 1 : 0
  source = "./modules/cloud_run_service"

  project_id           = var.project_id
  name                 = "frontend"
  location             = var.region
  image                = "${local.artifact_registry_prefix}/frontend:${var.image_tag}"
  service_account      = google_service_account.frontend_runtime.email
  cpu                  = var.frontend_cpu
  memory               = var.frontend_memory
  cpu_idle             = true
  min_instances        = var.min_instances
  max_instances        = var.max_instances
  ingress              = var.frontend_ingress
  invoker_iam_disabled = var.allow_public_access
  deletion_protection  = var.environment == "prod"

  # Automatically wire primary and warm secondary Cloud Run backend URLs at runtime
  env_vars = merge(
    {
      VITE_FLIGHTS_SEARCH_API_URL = module.flights_search[0].uri
      VITE_CONVERSATIONAL_API_URL = module.conversational[0].uri
    },
    local.enable_secondary_region ? {
      VITE_FLIGHTS_SEARCH_FALLBACK_API_URL = module.flights_search_secondary[0].uri
      VITE_CONVERSATIONAL_FALLBACK_API_URL = module.conversational_secondary[0].uri
    } : {}
  )

  depends_on = [
    terraform_data.prod_security_guardrails,
    module.flights_search,
    module.conversational,
    module.flights_search_secondary,
    module.conversational_secondary,
    google_project_iam_member.frontend_runtime_roles,
    google_service_account_iam_member.cicd_act_as_frontend,
  ]
}

# ------------------------------------------------------------------------------
# 5. React + Nginx Frontend Service — Warm Secondary Region (frontend)
# ------------------------------------------------------------------------------
module "frontend_secondary" {
  count  = var.deploy_cloud_run_services && local.enable_secondary_region ? 1 : 0
  source = "./modules/cloud_run_service"

  project_id           = var.project_id
  name                 = "frontend"
  location             = var.secondary_region
  image                = "${local.secondary_artifact_registry_prefix}/frontend:${var.image_tag}"
  service_account      = google_service_account.frontend_runtime.email
  cpu                  = var.frontend_cpu
  memory               = var.frontend_memory
  cpu_idle             = true
  min_instances        = var.secondary_min_instances
  max_instances        = var.max_instances
  ingress              = var.frontend_ingress
  invoker_iam_disabled = var.allow_public_access
  deletion_protection  = var.environment == "prod"

  # Local secondary backends as primary URLs, primary-region backends as cross-region fallback
  env_vars = {
    VITE_FLIGHTS_SEARCH_API_URL          = module.flights_search_secondary[0].uri
    VITE_CONVERSATIONAL_API_URL          = module.conversational_secondary[0].uri
    VITE_FLIGHTS_SEARCH_FALLBACK_API_URL = module.flights_search[0].uri
    VITE_CONVERSATIONAL_FALLBACK_API_URL = module.conversational[0].uri
  }

  depends_on = [
    terraform_data.prod_security_guardrails,
    module.flights_search,
    module.conversational,
    module.flights_search_secondary,
    module.conversational_secondary,
    module.docker_repo_secondary,
    google_project_iam_member.frontend_runtime_roles,
    google_service_account_iam_member.cicd_act_as_frontend,
  ]
}

# ------------------------------------------------------------------------------
# 6. Zero-Downtime State Migration (Root Resources -> Child Modules)
# ------------------------------------------------------------------------------
moved {
  from = google_cloud_run_v2_service.flights_search[0]
  to   = module.flights_search[0].google_cloud_run_v2_service.this
}

moved {
  from = google_cloud_run_v2_service.conversational[0]
  to   = module.conversational[0].google_cloud_run_v2_service.this
}

moved {
  from = google_cloud_run_v2_service.flights_search_secondary[0]
  to   = module.flights_search_secondary[0].google_cloud_run_v2_service.this
}

moved {
  from = google_cloud_run_v2_service.conversational_secondary[0]
  to   = module.conversational_secondary[0].google_cloud_run_v2_service.this
}

moved {
  from = google_cloud_run_v2_service.frontend[0]
  to   = module.frontend[0].google_cloud_run_v2_service.this
}

moved {
  from = google_cloud_run_v2_service.frontend_secondary[0]
  to   = module.frontend_secondary[0].google_cloud_run_v2_service.this
}
