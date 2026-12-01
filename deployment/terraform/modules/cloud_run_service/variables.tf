variable "project_id" {
  description = "Google Cloud Project ID where the Cloud Run service is deployed."
  type        = string
}

variable "name" {
  description = "Name of the Cloud Run v2 service."
  type        = string
}

variable "location" {
  description = "Google Cloud region for the Cloud Run service."
  type        = string
}

variable "image" {
  description = "Fully qualified container image URI including tag."
  type        = string
}

variable "service_account" {
  description = "Email of the runtime IAM Service Account attached to the Cloud Run revisions."
  type        = string
}

variable "cpu" {
  description = "CPU limit allocated to the container (e.g., '1', '2')."
  type        = string
}

variable "memory" {
  description = "Memory limit allocated to the container (e.g., '512Mi', '2Gi')."
  type        = string
}

variable "cpu_idle" {
  description = "Whether CPU is throttled when the container is not handling requests."
  type        = bool
  default     = true
}

variable "min_instances" {
  description = "Minimum number of warm Cloud Run instances."
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Maximum number of Cloud Run instances."
  type        = number
  default     = 10
}

variable "container_port" {
  description = "TCP port the container listens on for traffic and health probes."
  type        = number
  default     = 8080
}

variable "timeout" {
  description = "Maximum request duration (e.g., '60s', '300s'). Null uses the Cloud Run default."
  type        = string
  default     = null
}

variable "session_affinity" {
  description = "Enable sticky routing for stateful workloads when true."
  type        = bool
  default     = false
}

variable "ingress" {
  description = "Ingress setting for the Cloud Run service (e.g., INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER)."
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
}

variable "invoker_iam_disabled" {
  description = "Disable Cloud Run IAM invoker checks when true (allows unauthenticated public invocation)."
  type        = bool
  default     = false
}

variable "deletion_protection" {
  description = "Prevent accidental Terraform destruction of the Cloud Run service when true."
  type        = bool
  default     = false
}

variable "env_vars" {
  description = "Map of plain-text environment variables injected into the container."
  type        = map(string)
  default     = {}
}
