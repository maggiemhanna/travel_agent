# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

import json
from typing import Any, Dict, List
from uuid import uuid4
import requests

from dotenv import load_dotenv
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService

from app.config import (
    FILTER_SMART_FALLBACK_MODEL,
    FILTER_SMART_HOST,
    FILTER_SMART_MODEL,
    FILTER_SMART_PORT,
    JSON_PARSER_BASE_URL,
)
from app.schema import RootInfoResponse
from app.sub_agents.filter_smart.agent import app, fallback_app, filter_smart
from app.sub_agents.filter_smart.schema import FilterSmartInput, FilterSmartResponse
from app.app_utils.health import (
    LivenessResponse,
    ReadinessResponse,
    UnreadyResponse,
    build_liveness_payload,
    evaluate_readiness,
)
from app.app_utils.logging import (
    format_dict_for_logs,
    sanitize_request_metadata,
    setup_logging,
)
from app.app_utils.versioning import (
    API_V1_PREFIX,
    API_VERSION,
    register_versioning_middleware,
)

# --- Configuration & Setup ---
logger = setup_logging(name=__name__)

APP_NAME = "filter_smart"

def call_json_parser_api(api_inputs):
    response = requests.post(
        f"{JSON_PARSER_BASE_URL}{API_V1_PREFIX}/run-json-parser", json=api_inputs
    )
    return response.json()


# --- FastAPI Application ---
api = FastAPI(
    title="Filter Smart Agent Service",
    description="API for running the Filter Smart Agent.",
    version=API_VERSION,
)

register_versioning_middleware(
    api,
    deprecated_route_map={"/run-filter-smart": f"{API_V1_PREFIX}/run-filter-smart"},
)

import re

def load_json_with_markdown(data):
    # Strip leading/trailing whitespace
    logger.info(f"--- Raw Data ---\n{format_dict_for_logs(data, max_len=1000)}")
    data = data.strip()
    
    # Regex to find content inside ```json ... ``` or ``` ... ```
    # Pattern explanation:
    # ```(?:json)? -> matches opening triple backticks and optional 'json' tag
    # \s*          -> matches any whitespace/newlines after the opening
    # (.*?)        -> non-greedy match of the actual JSON content
    # \s*```       -> matches trailing whitespace and closing backticks
    match = re.search(r"```(?:json|JSON)?\s*(.*?)\s*```", data, re.DOTALL)
    
    if match:
        data = match.group(1)

    try:
        return json.loads(data)
    except json.JSONDecodeError:
        brace_idx = data.find("{")
        if brace_idx != -1:
            obj, _ = json.JSONDecoder().raw_decode(data[brace_idx:])
            return obj
        raise


@api.get("/", response_model=RootInfoResponse, tags=["Health"])
async def root() -> Dict[str, str]:
    return {"message": "Filter Smart Agent Service is running. Use the /run-filter-smart endpoint via POST."}

@api.get("/healthz", response_model=LivenessResponse, tags=["Health"])
async def healthz() -> Dict[str, str]:
    return build_liveness_payload(APP_NAME)

@api.get(
    "/readyz",
    response_model=ReadinessResponse,
    responses={503: {"model": UnreadyResponse}},
    tags=["Health"],
)
async def readyz():
    return evaluate_readiness(
        service_name=APP_NAME,
        adk_app=app,
        models={"filter_smart": FILTER_SMART_MODEL},
        fallback_model=FILTER_SMART_FALLBACK_MODEL if fallback_app is not None else None,
    )

# --- Core Agent Logic ---
async def setup_session_and_runner(
    session_id: str, user_id: str, initial_state: dict, target_app=None
):
    """Initializes the session service and runner for the agent."""
    service = InMemorySessionService()
    
    await service.create_session(
        app_name=APP_NAME, 
        user_id=user_id, 
        session_id=session_id, 
        state=initial_state
    )

    runner = Runner(
        app=target_app or app,
        app_name=APP_NAME,
        session_service=service
    )
    return service, runner

async def _run_with_app(initial_state: dict, target_app) -> List[Dict[str, Any]]:
    """Executes a single isolated ADK Runner pass against the given App."""
    session_id = str(uuid4())
    user_id = str(uuid4())
    _, runner = await setup_session_and_runner(
        session_id=session_id,
        user_id=user_id,
        initial_state=initial_state,
        target_app=target_app,
    )
    responses = await runner.run_debug(
        "Follow the system instructions.",
        user_id=user_id,
        session_id=session_id,
        quiet=True,
    )

    parsed_responses = []
    for resp in responses:
        if not resp.content or not resp.content.parts:
            continue
        text_content = resp.content.parts[-1].text
        if not text_content:
            continue
        try:
            parsed_responses.append(load_json_with_markdown(text_content))
        except json.JSONDecodeError:
            logger.warning("Agent response text was not valid JSON. Calling JSON Parser Agent.")
            json_parser_state = {
                "agent_response": text_content,
            }
            json_parser_response = call_json_parser_api(json_parser_state)
            logger.info(f"--- JSON Parser Response ---\n{format_dict_for_logs(json_parser_response, max_len=1000)}")
            parsed_responses.append(json_parser_response["results"][0])

    return parsed_responses

async def execute_agent_run(user_input: FilterSmartInput) -> List[Dict[str, Any]]:
    """Executes the filter smart agent runner with automatic backup model failover."""
    initial_state = user_input.model_dump()

    try:
        parsed_responses = await _run_with_app(initial_state, app)
        logger.info(f"--- Agent Response ---\n{format_dict_for_logs(parsed_responses, max_len=1000)}")
        return parsed_responses
    except Exception as primary_err:
        if fallback_app is None:
            logger.error(f"An error occurred during agent execution: {primary_err}", exc_info=True)
            raise
        logger.warning(
            "Primary model '%s' failed (%s: %s). Failing over to backup model '%s'.",
            FILTER_SMART_MODEL,
            type(primary_err).__name__,
            primary_err,
            FILTER_SMART_FALLBACK_MODEL,
        )
        parsed_responses = await _run_with_app(initial_state, fallback_app)
        logger.info(
            f"--- Backup Model ({FILTER_SMART_FALLBACK_MODEL}) Agent Response ---\n"
            f"{format_dict_for_logs(parsed_responses, max_len=1000)}"
        )
        return parsed_responses

# --- FastAPI Endpoints ---
v1_router = APIRouter(prefix=API_V1_PREFIX, tags=["Agent v1"])

@v1_router.post(
    "/run-filter-smart",
    response_model=FilterSmartResponse,
    response_model_exclude_none=True,
    operation_id="run_filter_smart_v1",
)
async def run_filter_smart(user_input: FilterSmartInput) -> Dict[str, Any]:
    """
    Triggers the filter agent with the provided user input.
    The response will contain the structured JSON output from the agent.
    """
    sanitized_meta = sanitize_request_metadata(user_input.model_dump())
    logger.info(
        f"--- Sanitized Request Metadata ---\n{format_dict_for_logs(sanitized_meta)}"
    )
    logger.info("--- Executing Agent Runner... ---")

    try:
        results = await execute_agent_run(user_input)
        return {
            "status": "success",
            "results": results
        }
    except Exception:
        logger.exception("A critical error occurred while processing the request.")
        raise HTTPException(
            status_code=500, 
            detail="Internal Server Error during request processing."
        )

api.include_router(v1_router)

api.add_api_route(
    "/run-filter-smart",
    run_filter_smart,
    methods=["POST"],
    response_model=FilterSmartResponse,
    response_model_exclude_none=True,
    deprecated=True,
    tags=["Agent (Legacy)"],
    operation_id="run_filter_smart_legacy",
)

# --- Running the Server ---
if __name__ == "__main__":
    logger.info(f"Starting Uvicorn server on {FILTER_SMART_HOST}:{FILTER_SMART_PORT}...")
    uvicorn.run(api, host=FILTER_SMART_HOST, port=FILTER_SMART_PORT)