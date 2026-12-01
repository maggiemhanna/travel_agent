variable "project_id" {
  description = "Google Cloud Project ID where the Artifact Registry repository is created."
  type        = string
}

variable "location" {
  description = "Google Cloud region for the Artifact Registry repository."
  type        = string
}

variable "repository_id" {
  description = "Artifact Registry repository ID."
  type        = string
}

variable "description" {
  description = "Human-readable description for the Artifact Registry repository."
  type        = string
  default     = ""
}

variable "format" {
  description = "Repository format (e.g., DOCKER)."
  type        = string
  default     = "DOCKER"
}

variable "keep_count" {
  description = "Number of most recent image versions to retain under the cleanup policy."
  type        = number
  default     = 15
}
