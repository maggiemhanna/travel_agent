# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

from contextlib import asynccontextmanager
import json
import math
import os
from typing import Any, Dict, List
from uuid import uuid4

from dotenv import load_dotenv
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService

from app.agent import app, fallback_app, flights_search
from app.app_utils.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from app.config import (
    ALLOWED_ORIGINS,
    CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    CIRCUIT_BREAKER_RECOVERY_SECONDS,
    FLIGHTS_SEARCH_FALLBACK_MODEL,
    FLIGHTS_SEARCH_MODEL,
    HOST,
    PORT,
)
from app.schema import FlightsSearchInput, FlightsSearchResponse, RootInfoResponse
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
    VERSIONING_EXPOSED_HEADERS,
    register_versioning_middleware,
)

# --- Configuration & Setup ---
logger = setup_logging(name=__name__)

APP_NAME = "flights_search"
SERVICE_NAME = "flights-search-app"

primary_circuit_breaker = CircuitBreaker(
    name="flights_search_primary",
    failure_threshold=CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    recovery_timeout_seconds=CIRCUIT_BREAKER_RECOVERY_SECONDS,
)
fallback_circuit_breaker = CircuitBreaker(
    name="flights_search_fallback",
    failure_threshold=CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    recovery_timeout_seconds=CIRCUIT_BREAKER_RECOVERY_SECONDS,
)


@asynccontextmanager
async def _lifespan(_fastapi_app: FastAPI):
    """Reset circuit breakers cleanly on FastAPI startup."""
    primary_circuit_breaker.reset()
    fallback_circuit_breaker.reset()
    yield


# --- FastAPI Application ---
api = FastAPI(
    title="Flights Search Agent Service",
    description="API for running the Flights Search Agent.",
    version=API_VERSION,
    lifespan=_lifespan,
)

api.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=VERSIONING_EXPOSED_HEADERS,
)

register_versioning_middleware(
    api,
    deprecated_route_map={
        "/run-flights-search": f"{API_V1_PREFIX}/run-flights-search",
    },
)

@api.get("/", response_model=RootInfoResponse, tags=["Health"])
async def root() -> Dict[str, str]:
    return {"message": "Flights Search Agent Service is running. Use the /run-flights-search endpoint via POST."}

@api.get("/healthz", response_model=LivenessResponse, tags=["Health"])
async def healthz() -> Dict[str, str]:
    """Cloud Run liveness probe endpoint."""
    return build_liveness_payload(SERVICE_NAME)

@api.get(
    "/readyz",
    response_model=ReadinessResponse,
    responses={503: {"model": UnreadyResponse}},
    tags=["Health"],
)
async def readyz():
    """Cloud Run startup/readiness probe endpoint."""
    return evaluate_readiness(
        service_name=SERVICE_NAME,
        adk_app=app,
        models={"flights_search": FLIGHTS_SEARCH_MODEL},
        fallback_model=FLIGHTS_SEARCH_FALLBACK_MODEL if fallback_app is not None else None,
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
            parsed_responses.append(json.loads(text_content))
        except json.JSONDecodeError:
            logger.warning("Agent response text was not valid JSON. Returning raw text.")
            parsed_responses.append({"raw_text": text_content})

    return parsed_responses

async def execute_agent_run(user_input: FlightsSearchInput) -> List[Dict[str, Any]]:
    """Executes the flight search agent runner with circuit-breaker-guarded backup failover.

    Args:
        user_input: Validated ``FlightsSearchInput`` payload.

    Returns:
        List of parsed response dictionaries produced by the agent runner.

    Raises:
        CircuitBreakerOpenError: When all configured model circuits are open.
        Exception: Re-raises the upstream error if execution fails across all
            configured models.
    """
    initial_state = user_input.model_dump()
    primary_retry_after: float | None = None

    try:
        parsed_responses = await primary_circuit_breaker.call(
            _run_with_app, initial_state, app
        )
        logger.info(f"--- Agent Response ---\n{format_dict_for_logs(parsed_responses)}")
        return parsed_responses
    except Exception as primary_err:
        if isinstance(primary_err, CircuitBreakerOpenError):
            primary_retry_after = primary_err.retry_after_seconds

        if fallback_app is None:
            logger.error(
                f"An error occurred during agent execution (no fallback configured): {primary_err}",
                exc_info=not isinstance(primary_err, CircuitBreakerOpenError),
            )
            raise

        logger.warning(
            "Primary model '%s' unavailable (%s: %s). Failing over to backup model '%s'.",
            FLIGHTS_SEARCH_MODEL,
            type(primary_err).__name__,
            primary_err,
            FLIGHTS_SEARCH_FALLBACK_MODEL,
        )
        try:
            parsed_responses = await fallback_circuit_breaker.call(
                _run_with_app, initial_state, fallback_app
            )
            logger.info(
                f"--- Backup Model ({FLIGHTS_SEARCH_FALLBACK_MODEL}) Agent Response ---\n"
                f"{format_dict_for_logs(parsed_responses)}"
            )
            return parsed_responses
        except CircuitBreakerOpenError as fallback_open_err:
            retry_after = (
                min(primary_retry_after, fallback_open_err.retry_after_seconds)
                if primary_retry_after is not None
                else fallback_open_err.retry_after_seconds
            )
            logger.error(
                "Both primary and fallback model circuits are OPEN (retry_after=%.2fs).",
                retry_after,
            )
            raise CircuitBreakerOpenError(
                breaker_name="flights_search_all",
                retry_after_seconds=retry_after,
                message=(
                    f"Primary and fallback circuits are OPEN; "
                    f"retry after {retry_after:.2f}s."
                ),
            ) from fallback_open_err
        except Exception as fallback_err:
            logger.error(
                f"Backup model '{FLIGHTS_SEARCH_FALLBACK_MODEL}' also failed: {fallback_err}",
                exc_info=True,
            )
            raise

# --- FastAPI Endpoints ---
v1_router = APIRouter(prefix=API_V1_PREFIX, tags=["Agent v1"])

@v1_router.post(
    "/run-flights-search",
    response_model=FlightsSearchResponse,
    response_model_exclude_none=True,
    operation_id="run_flights_search_v1",
)
async def run_flights_search(user_input: FlightsSearchInput) -> Dict[str, Any]:
    """
    Triggers the flights search agent with the provided user input.
    The response will contain the structured JSON output from the agent.
    """
    sanitized_meta = sanitize_request_metadata(user_input.model_dump())
    logger.info(f"--- Sanitized Request Metadata ---\n{format_dict_for_logs(sanitized_meta)}")
    logger.info("--- Executing Agent Runner... ---")

    try:
        results = await execute_agent_run(user_input)
        return {
            "status": "success",
            "results": results
        }
    except CircuitBreakerOpenError as cb_err:
        retry_after = max(1, int(math.ceil(cb_err.retry_after_seconds)))
        logger.warning(
            "Rejecting /run-flights-search with HTTP 503 (Retry-After=%ss): %s",
            retry_after,
            cb_err,
        )
        raise HTTPException(
            status_code=503,
            detail="Service temporarily unavailable: upstream model circuits are open.",
            headers={"Retry-After": str(retry_after)},
        )
    except Exception:
        logger.exception("A critical error occurred while processing the request.")
        raise HTTPException(
            status_code=500, 
            detail="Internal Server Error during request processing."
        )

api.include_router(v1_router)

# Backward-compatible unversioned alias (emits RFC 8594 Deprecation + Link headers)
api.add_api_route(
    "/run-flights-search",
    run_flights_search,
    methods=["POST"],
    response_model=FlightsSearchResponse,
    response_model_exclude_none=True,
    deprecated=True,
    tags=["Agent (Legacy)"],
    operation_id="run_flights_search_legacy",
)

# --- Running the Server ---
if __name__ == "__main__":
    logger.info(f"Starting Uvicorn server on {HOST}:{PORT}...")
    uvicorn.run(api, host=HOST, port=PORT)