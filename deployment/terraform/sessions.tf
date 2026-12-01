# ------------------------------------------------------------------------------
# Vertex AI Agent Engine Session Store (Auto-Provisioned for Vertex Backend)
# ------------------------------------------------------------------------------
# Provisions a lightweight, session-only Vertex AI Reasoning Engine resource
# whenever session_backend = "vertex" and no pre-existing vertex_agent_engine_id
# is supplied. This avoids manual console setup in staging and production.
locals {
  auto_provision_vertex_session_store = var.session_backend == "vertex" && trimspace(var.vertex_agent_engine_id) == ""
}

resource "google_vertex_ai_reasoning_engine" "session_store" {
  count        = local.auto_provision_vertex_session_store ? 1 : 0
  project      = var.project_id
  region       = var.vertex_session_location
  display_name = "travel-agent-sessions-${var.environment}"
  description  = "Session-only Vertex AI Agent Engine store for Travel Agent conversational-app (${var.environment})."

  depends_on = [google_project_service.required_apis]
}

locals {
  resolved_vertex_agent_engine_id = (
    local.auto_provision_vertex_session_store
    ? element(
      split("/", google_vertex_ai_reasoning_engine.session_store[0].name),
      length(split("/", google_vertex_ai_reasoning_engine.session_store[0].name)) - 1
    )
    : trimspace(var.vertex_agent_engine_id)
  )
}
