variable "project_id" {
  description = "Google Cloud Project ID for the target environment (dev, staging, or prod)."
  type        = string
}

variable "environment" {
  description = "Deployment environment name (dev, staging, prod)."
  type        = string
  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "region" {
  description = "Primary Google Cloud region for Cloud Run, Artifact Registry, and Vertex AI."
  type        = string
  default     = "europe-west9"
}

variable "secondary_region" {
  description = "Optional warm secondary Google Cloud region for multi-region Cloud Run & Artifact Registry failover (empty string disables secondary region)."
  type        = string
  default     = ""
}

variable "repository_id" {
  description = "Artifact Registry Docker repository ID."
  type        = string
  default     = "travel-agent"
}

variable "image_tag" {
  description = "Container image tag to deploy across all three services (e.g., commit SHA or latest)."
  type        = string
  default     = "latest"
}

variable "flights_search_model" {
  description = "Gemini model ID injected into flights-search-app at runtime."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "conversational_model" {
  description = "Default Gemini model ID injected into conversational-app sub-agents at runtime."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "fallback_gemini_model" {
  description = "Backup Gemini model ID automatically invoked when the primary model fails."
  type        = string
  default     = "gemini-3.6-flash"
}

variable "gemini_model_location" {
  description = "Vertex AI model endpoint location for Gemini inference (e.g., global or europe-west9)."
  type        = string
  default     = "global"
}

variable "deploy_cloud_run_services" {
  description = "Whether to provision Cloud Run services. Set to false on initial bootstrap before Docker images are pushed, then true."
  type        = bool
  default     = true
}

variable "min_instances" {
  description = "Minimum number of Cloud Run instances per service in primary region (0 for dev/staging, >=2 for prod N+1 redundancy)."
  type        = number
  default     = 0
}

variable "secondary_min_instances" {
  description = "Minimum number of warm Cloud Run instances per service in secondary_region when enabled."
  type        = number
  default     = 1
}

variable "max_instances" {
  description = "Maximum number of Cloud Run instances per service."
  type        = number
  default     = 10
}

variable "backend_cpu" {
  description = "CPU allocation for backend ADK Cloud Run services."
  type        = string
  default     = "2"
}

variable "backend_memory" {
  description = "Memory allocation for backend ADK Cloud Run services."
  type        = string
  default     = "2Gi"
}

variable "frontend_cpu" {
  description = "CPU allocation for the frontend Nginx Cloud Run service."
  type        = string
  default     = "1"
}

variable "frontend_memory" {
  description = "Memory allocation for the frontend Nginx Cloud Run service."
  type        = string
  default     = "512Mi"
}

variable "allow_public_access" {
  description = "Allow unauthenticated public HTTP invocation of the Cloud Run services."
  type        = bool
  default     = true
}

variable "backend_ingress" {
  description = "Cloud Run ingress setting for backend services (flights-search-app and conversational-app)."
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
  validation {
    condition = contains(
      ["INGRESS_TRAFFIC_ALL", "INGRESS_TRAFFIC_INTERNAL_ONLY", "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"],
      var.backend_ingress
    )
    error_message = "backend_ingress must be one of: INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER."
  }
}

variable "frontend_ingress" {
  description = "Cloud Run ingress setting for frontend Nginx services."
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
  validation {
    condition = contains(
      ["INGRESS_TRAFFIC_ALL", "INGRESS_TRAFFIC_INTERNAL_ONLY", "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"],
      var.frontend_ingress
    )
    error_message = "frontend_ingress must be one of: INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER."
  }
}

variable "backend_timeout" {
  description = "Maximum request timeout for backend ADK Cloud Run services (e.g., 60s, 300s)."
  type        = string
  default     = "60s"
}

variable "allowed_origins" {
  description = "Comma-separated list of allowed CORS origins for backend services. Leave empty to auto-resolve deterministic Cloud Run frontend *.run.app origins."
  type        = string
  default     = "*"
}

variable "session_backend" {
  description = "ADK session persistence backend for conversational-app ('vertex' for Vertex AI Agent Engine Sessions or 'in_memory' for local/dev)."
  type        = string
  default     = "in_memory"
  validation {
    condition     = contains(["vertex", "in_memory"], var.session_backend)
    error_message = "session_backend must be one of: vertex, in_memory."
  }
}

variable "vertex_agent_engine_id" {
  description = "Vertex AI Agent Engine resource ID used when session_backend is set to 'vertex'."
  type        = string
  default     = ""
}

variable "vertex_session_location" {
  description = "Google Cloud region for Vertex AI Agent Engine Sessions (e.g., europe-west1)."
  type        = string
  default     = "europe-west1"
}

variable "enable_cloudbuild_triggers" {
  description = "Whether to create automated GitHub Cloud Build triggers (requires GitHub app connection in Cloud Build)."
  type        = bool
  default     = false
}

variable "github_owner" {
  description = "GitHub repository owner/organization for Cloud Build triggers."
  type        = string
  default     = ""
}

variable "github_repo" {
  description = "GitHub repository name for Cloud Build triggers."
  type        = string
  default     = "travel_agent"
}

