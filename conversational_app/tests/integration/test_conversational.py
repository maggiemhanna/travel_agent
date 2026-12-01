import json
import os
import sys
from fastapi.testclient import TestClient

from app.app_utils.contract_validator import validate_conversational_output
from app.app_utils.logging import format_dict_for_logs, setup_logging
from app.main import api

logger = setup_logging(name=__name__)

VALID_AGENT_DECISIONS = {"filter", "filter_smart", "inspiration", "continue"}

FIXTURES_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures", "conversational.json")


def test_root_endpoint():
    """Test the root health-check endpoint."""
    with TestClient(api) as client:
        response = client.get("/")
        assert response.status_code == 200, f"Expected 200, got {response.status_code}. Details: {response.text}"
        assert response.json() == {"message": "Conversational Agent Service is running. Use the /run-conversational endpoint via POST."}


def test_run_conversational():
    """Test the conversational endpoint in-process and validate the exact JSON structure."""
    with open(FIXTURES_PATH) as f:
        tests = json.load(f)

    with TestClient(api) as client:
        for test in tests:
            payload = {
                "user_message": test["user_message"],
                "conversational_history": test["conversational_history"],
                "flights_search_input": test["flights_search_input"],
                "flights_input": test["flights_input"],
            }
            logger.info(f"Payload:\n{format_dict_for_logs(payload)}")

            # Issue the POST request to the endpoint
            response = client.post("/run-conversational", json=payload)

            # Verify HTTP status code
            assert response.status_code == 200, f"Expected 200, got {response.status_code}. Details: {response.text}"

            # Parse JSON
            data = response.json()
            assert data["status"] == "success"

            # Extract the actual agent results from the endpoint envelope
            results = data["results"]
            logger.info(f"Agent Response:\n{format_dict_for_logs(results)}")

            # --- Contract & Schema Assertions ---
            assert isinstance(data.get("session_id"), str) and data["session_id"].strip(), (
                f"Expected non-empty session_id, got {data.get('session_id')!r}"
            )
            assert isinstance(results, dict), "Expected 'results' to be a dict"
            assert results.get("agent_decision") in VALID_AGENT_DECISIONS, (
                f"Unexpected agent_decision: {results.get('agent_decision')!r}"
            )
            assert isinstance(results.get("agent_response"), str) and results["agent_response"].strip(), (
                "Expected non-empty 'agent_response'"
            )
            validation = validate_conversational_output(
                results, flights_input=payload["flights_input"]
            )
            assert validation.is_valid, validation.explanation


# --- Manual Execution Block ---
if __name__ == "__main__":
    logger.info("Running integration tests manually without pytest...")

    try:
        logger.info("Running test_root_endpoint...")
        test_root_endpoint()
        logger.info("✅ test_root_endpoint passed!")

        logger.info("Running test_run_conversational...")
        # Note: If this hits a real LLM, it might take a few seconds to return.
        test_run_conversational()
        logger.info("✅ test_run_conversational passed!")

        logger.info("🎉 All tests completed successfully!")

    except AssertionError as e:
        logger.error(f"❌ Assertion Failed: {e}")
        sys.exit(1)
    except Exception as e:
        logger.exception(f"❌ An unexpected error occurred: {e}")
        sys.exit(1)
