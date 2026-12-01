# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

import asyncio
from contextlib import asynccontextmanager
import json
import math
import os
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService

from app.agent import APP_NAME, app, conversational, fallback_app
from app.app_utils.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from app.app_utils.contract_validator import enforce_conversational_contract
from app.config import (
    ALLOWED_ORIGINS,
    CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    CIRCUIT_BREAKER_RECOVERY_SECONDS,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_SESSION_USER_ID,
    ENGAGE_MODEL,
    FALLBACK_GEMINI_MODEL,
    FILTER_MODEL,
    FILTER_SMART_MODEL,
    HOST,
    INSPIRATION_MODEL,
    JSON_PARSER_MODEL,
    PORT,
)
from app.schema import (
    ConversationalInput,
    ConversationalResponse,
    RootInfoResponse,
    SessionDeleteResponse,
)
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
from app.app_utils.session_manager import build_session_manager
from app.app_utils.versioning import (
    API_V1_PREFIX,
    API_VERSION,
    VERSIONING_EXPOSED_HEADERS,
    register_versioning_middleware,
)

# --- Configuration & Setup ---
logger = setup_logging(name=__name__)

SERVICE_NAME = "conversational-app"

# Process-wide ADK session manager (in-memory or durable Vertex AI per SESSION_BACKEND)
session_manager = build_session_manager(app_name=APP_NAME)

primary_circuit_breaker = CircuitBreaker(
    name="conversational_primary",
    failure_threshold=CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    recovery_timeout_seconds=CIRCUIT_BREAKER_RECOVERY_SECONDS,
)
fallback_circuit_breaker = CircuitBreaker(
    name="conversational_fallback",
    failure_threshold=CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    recovery_timeout_seconds=CIRCUIT_BREAKER_RECOVERY_SECONDS,
)


@asynccontextmanager
async def _lifespan(_fastapi_app: FastAPI):
    """Reset circuit breakers cleanly on FastAPI application startup.

    Args:
        _fastapi_app: FastAPI application instance managed by the lifespan context.

    Yields:
        Control back to FastAPI for the lifetime of the server process.
    """
    primary_circuit_breaker.reset()
    fallback_circuit_breaker.reset()
    yield


# --- FastAPI Application ---
api = FastAPI(
    title="Conversational Agent Service",
    description="API for running the Conversational Agent.",
    version=API_VERSION,
    lifespan=_lifespan,
)

api.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=VERSIONING_EXPOSED_HEADERS,
)

register_versioning_middleware(
    api,
    deprecated_route_map={
        "/run-conversational": f"{API_V1_PREFIX}/run-conversational",
    },
)

@api.get("/", response_model=RootInfoResponse, tags=["Health"])
async def root() -> Dict[str, str]:
    return {"message": "Conversational Agent Service is running. Use the /run-conversational endpoint via POST."}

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
        models={
            "engage": ENGAGE_MODEL,
            "filter": FILTER_MODEL,
            "filter_smart": FILTER_SMART_MODEL,
            "inspiration": INSPIRATION_MODEL,
            "json_parser": JSON_PARSER_MODEL,
        },
        fallback_model=FALLBACK_GEMINI_MODEL if fallback_app is not None else None,
    )

# --- Core Agent Logic ---
async def setup_session_and_runner(
    session_id: str, user_id: str, initial_state: dict, target_app=None
):
    """Initialize an isolated session service and runner for the conversational workflow.

    Args:
        session_id: Unique session identifier for the isolated run.
        user_id: User identifier owning the session.
        initial_state: Initial state dictionary seeded into the session.
        target_app: Optional ADK ``App`` override; defaults to the primary ``app``.

    Returns:
        Tuple ``(service, runner)`` containing the initialized ``InMemorySessionService``
        and ADK ``Runner``.
    """
    service = InMemorySessionService()

    await service.create_session(
        app_name=APP_NAME,
        user_id=user_id,
        session_id=session_id,
        state=initial_state,
    )

    runner = Runner(
        app=target_app or app,
        app_name=APP_NAME,
        session_service=service,
    )
    return service, runner


def _parse_runner_responses(responses: List[Any]) -> Dict[str, Any]:
    """Extract the terminal JSON payload from ADK workflow runner events.

    Args:
        responses: Ordered sequence of ADK runner events produced during a turn.

    Returns:
        The last parsed JSON dictionary emitted by the workflow, a
        ``{"raw_text": ...}`` dictionary if the terminal text was not valid JSON,
        or ``{}`` if no text content was emitted.
    """
    parsed_responses: List[Dict[str, Any]] = []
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

    return parsed_responses[-1] if parsed_responses else {}


async def _run_with_session(
    *, session_id: str, user_id: str, target_app
) -> Dict[str, Any]:
    """Execute one ADK Workflow Runner turn against the configured session manager.

    Args:
        session_id: Active session identifier managed by ``session_manager``.
        user_id: User identifier owning the session.
        target_app: ADK ``App`` instance (primary or fallback) to execute.

    Returns:
        Parsed terminal response dictionary returned by the workflow runner.
    """
    runner = Runner(
        app=target_app,
        app_name=APP_NAME,
        session_service=session_manager.service,
    )
    responses = await runner.run_debug(
        "Follow the system instructions.",
        user_id=user_id,
        session_id=session_id,
        quiet=True,
    )
    return _parse_runner_responses(responses)


async def execute_agent_run(
    user_input: ConversationalInput,
) -> Tuple[str, Dict[str, Any]]:
    """Execute the conversational workflow with durable sessions, circuit breakers, and contract enforcement.

    Prepares or resumes a server-side session (honoring backend-assigned IDs from
    Vertex AI), runs the primary workflow guarded by ``primary_circuit_breaker``,
    fails over to ``fallback_app`` guarded by ``fallback_circuit_breaker`` on
    upstream error or open primary circuit, enforces the ``ConversationalOutput``
    runtime contract on non-raw-text results, and commits the turn to history.

    Args:
        user_input: Validated ``ConversationalInput`` request payload.

    Returns:
        Tuple ``(session_id, results)`` containing the authoritative session ID
        and the validated (or raw-text fallback) agent output dictionary.

    Raises:
        CircuitBreakerOpenError: When all configured model circuits are open.
        ValueError: When the model output violates the ``ConversationalOutput``
            contract in an unrecoverable way.
        Exception: Re-raises the upstream error if execution fails across all
            configured models.
    """
    user_id = DEFAULT_SESSION_USER_ID
    turn_state = user_input.model_dump(exclude={"session_id"})
    primary_retry_after: Optional[float] = None

    # Serialize concurrent turns only when resuming an existing session_id;
    # brand-new sessions (session_id=None) must execute concurrently without
    # contending on a single shared lock.
    turn_lock = (
        session_manager.get_lock(user_id=user_id, session_id=user_input.session_id)
        if user_input.session_id
        else asyncio.Lock()
    )

    async with turn_lock:
        session, history_snapshot = await session_manager.prepare_turn(
            user_id=user_id,
            session_id=user_input.session_id,
            turn_state=turn_state,
        )
        session_id = session.id

        try:
            results = await primary_circuit_breaker.call(
                _run_with_session,
                session_id=session_id,
                user_id=user_id,
                target_app=app,
            )
            logger.info(f"--- Agent Response ---\n{format_dict_for_logs(results)}")
        except Exception as primary_err:
            primary_was_open = isinstance(primary_err, CircuitBreakerOpenError)
            if primary_was_open:
                primary_retry_after = primary_err.retry_after_seconds

            if fallback_app is None:
                logger.error(
                    f"An error occurred during agent execution (no fallback configured): {primary_err}",
                    exc_info=not primary_was_open,
                )
                if not primary_was_open:
                    await session_manager.reset_session_for_retry(
                        user_id=user_id,
                        session_id=session_id,
                        turn_state=turn_state,
                        history_snapshot=history_snapshot,
                    )
                raise

            logger.warning(
                "Primary conversational workflow '%s' unavailable (%s: %s). Failing over to backup model '%s'.",
                DEFAULT_GEMINI_MODEL,
                type(primary_err).__name__,
                primary_err,
                FALLBACK_GEMINI_MODEL,
            )
            if not primary_was_open:
                recreated = await session_manager.reset_session_for_retry(
                    user_id=user_id,
                    session_id=session_id,
                    turn_state=turn_state,
                    history_snapshot=history_snapshot,
                )
                session_id = recreated.id

            try:
                results = await fallback_circuit_breaker.call(
                    _run_with_session,
                    session_id=session_id,
                    user_id=user_id,
                    target_app=fallback_app,
                )
                logger.info(
                    f"--- Backup Model ({FALLBACK_GEMINI_MODEL}) Agent Response ---\n"
                    f"{format_dict_for_logs(results)}"
                )
            except CircuitBreakerOpenError as fallback_open_err:
                retry_after = (
                    min(primary_retry_after, fallback_open_err.retry_after_seconds)
                    if primary_retry_after is not None
                    else fallback_open_err.retry_after_seconds
                )
                logger.error(
                    "Both primary and fallback conversational circuits are OPEN (retry_after=%.2fs).",
                    retry_after,
                )
                raise CircuitBreakerOpenError(
                    breaker_name="conversational_all",
                    retry_after_seconds=retry_after,
                    message=(
                        f"Primary and fallback circuits are OPEN; "
                        f"retry after {retry_after:.2f}s."
                    ),
                ) from fallback_open_err
            except Exception as fallback_err:
                logger.error(
                    f"Backup conversational workflow '{FALLBACK_GEMINI_MODEL}' also failed: {fallback_err}",
                    exc_info=True,
                )
                await session_manager.reset_session_for_retry(
                    user_id=user_id,
                    session_id=session_id,
                    turn_state=turn_state,
                    history_snapshot=history_snapshot,
                )
                raise

        if "raw_text" not in results:
            results = enforce_conversational_contract(
                results,
                flights_input=turn_state.get("flights_input"),
            )

        agent_response = results.get("agent_response") or results.get("raw_text")
        await session_manager.append_turn(
            user_id=user_id,
            session_id=session_id,
            user_message=user_input.user_message,
            agent_response=agent_response,
        )
        return session_id, results


# --- FastAPI Endpoints ---
v1_router = APIRouter(prefix=API_V1_PREFIX, tags=["Agent v1"])

@v1_router.post(
    "/run-conversational",
    response_model=ConversationalResponse,
    response_model_exclude_none=True,
    operation_id="run_conversational_v1",
)
async def run_conversational(user_input: ConversationalInput) -> Dict[str, Any]:
    """
    Triggers the conversational workflow with the provided user input.
    Maintains multi-turn conversation history server-side in memory keyed by session_id.
    """
    sanitized_meta = sanitize_request_metadata(user_input.model_dump())
    logger.info(
        f"--- Sanitized Request Metadata ---\n{format_dict_for_logs(sanitized_meta)}"
    )
    logger.info("--- Executing Agent Runner... ---")

    try:
        session_id, results = await execute_agent_run(user_input)
        return {
            "status": "success",
            "session_id": session_id,
            "results": results,
        }
    except CircuitBreakerOpenError as cb_err:
        retry_after = max(1, int(math.ceil(cb_err.retry_after_seconds)))
        logger.warning(
            "Rejecting /run-conversational with HTTP 503 (Retry-After=%ss): %s",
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
            detail="Internal Server Error during request processing.",
        )


@v1_router.delete(
    "/sessions/{session_id}",
    response_model=SessionDeleteResponse,
    operation_id="delete_session_v1",
)
async def delete_session(session_id: str) -> Dict[str, str]:
    """Deletes an active in-memory conversation session."""
    deleted = await session_manager.delete_session(
        user_id=DEFAULT_SESSION_USER_ID,
        session_id=session_id,
    )
    return {
        "status": "deleted" if deleted else "not_found",
        "session_id": session_id,
    }

api.include_router(v1_router)

# Backward-compatible unversioned alias (emits RFC 8594 Deprecation + Link headers)
api.add_api_route(
    "/run-conversational",
    run_conversational,
    methods=["POST"],
    response_model=ConversationalResponse,
    response_model_exclude_none=True,
    deprecated=True,
    tags=["Agent (Legacy)"],
    operation_id="run_conversational_legacy",
)

# --- Running the Server ---
if __name__ == "__main__":
    logger.info(f"Starting Uvicorn server on {HOST}:{PORT}...")
    uvicorn.run(api, host=HOST, port=PORT)