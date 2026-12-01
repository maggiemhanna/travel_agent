# Travel Agent Load Testing Suite

## Outline

- [Overview](#overview)
- [What Is Tested](#what-is-tested)
- [SLO Thresholds](#slo-thresholds)
- [Running with Locust](#running-with-locust)
- [Running with k6](#running-with-k6)
- [Configuration Reference](#configuration-reference)

---

## Overview

This directory contains repeatable load tests for the Travel Agent backend services (`flights_search_app` and `conversational_app`). Load testing verifies that the services stay fast, reliable, and free of session leaks when many travelers search for flights and hold multi-turn conversations at the same time.

Two industry-standard load-testing tools are provided so you can run whichever fits your workflow:

- **Locust** (`tests/load/locustfile.py`): Python-based load generator with an optional live web dashboard and headless CLI mode.
- **k6** (`tests/load/k6_load_test.js`): Lightweight Go-based load generator with built-in SLO (Service Level Objective) threshold gates suitable for automated release checks.

---

## What Is Tested

Each simulated traveler runs a realistic sequence of API calls:

1. **Readiness checks** (`GET /readyz` on both services) to confirm instances remain healthy under load.
2. **Flight search** (`POST /api/v1/run-flights-search`) to exercise the Flight Search agent and populate flight inventory.
3. **Multi-turn conversation** (`POST /api/v1/run-conversational`):
   - Turn 1 starts a new conversation and captures the server-assigned `session_id`.
   - Turn 2 reuses that `session_id` to verify server-side session persistence.
4. **Session cleanup** (`DELETE /api/v1/sessions/{session_id}`) to release session state at the end of the user journey.

---

## SLO Thresholds

The k6 scenario enforces the following pass/fail thresholds (calibrated for live LLM-backed multi-agent turns):

| Metric | Threshold | Meaning |
| --- | --- | --- |
| `http_req_duration` | `p(95) < 15000` (15 seconds) | 95% of API requests complete within 15 seconds. |
| `http_req_failed` | `rate < 0.01` (< 1%) | Fewer than 1% of HTTP requests fail with non-2xx responses. |

---

## Running with Locust

### 1. Install Locust

```bash
pip install locust
```

### 2. Run in Interactive Web UI Mode (Local Services)

Start `flights_search_app` on port `8000` and `conversational_app` on port `8001`, then launch Locust:

```bash
FLIGHTS_SEARCH_HOST=http://127.0.0.1:8000 \
CONVERSATIONAL_HOST=http://127.0.0.1:8001 \
locust -f tests/load/locustfile.py
```

Open `http://localhost:8089` in your browser to start the test and view live latency charts.

### 3. Run in Headless Mode (Staging / Cloud Run)

```bash
FLIGHTS_SEARCH_HOST=https://<flights-search-service-url> \
CONVERSATIONAL_HOST=https://<conversational-service-url> \
locust -f tests/load/locustfile.py \
  --headless \
  --users 10 \
  --spawn-rate 2 \
  --run-time 2m
```

---

## Running with k6

### 1. Install k6

Follow the official [k6 installation guide](https://grafana.com/docs/k6/latest/set-up/install-k6/) (e.g., `brew install k6` on macOS or `apt-get install k6` on Debian/Ubuntu).

### 2. Run Against Local Services

```bash
k6 run tests/load/k6_load_test.js
```

### 3. Run Against Staging / Cloud Run with Custom Load Profile

```bash
k6 run \
  -e FLIGHTS_SEARCH_BASE_URL=https://<flights-search-service-url> \
  -e CONVERSATIONAL_BASE_URL=https://<conversational-service-url> \
  -e TARGET_VUS=10 \
  -e RAMP_UP_DURATION=30s \
  -e STEADY_DURATION=2m \
  -e RAMP_DOWN_DURATION=15s \
  tests/load/k6_load_test.js
```

k6 exits with a non-zero exit code automatically if either SLO threshold (`p(95) < 15s` or error rate `< 1%`) is breached.

---

## Configuration Reference

| Variable | Tool | Default | Description |
| --- | --- | --- | --- |
| `FLIGHTS_SEARCH_HOST` | Locust | `http://127.0.0.1:8000` | Base URL for `flights_search_app`. |
| `CONVERSATIONAL_HOST` | Locust | `http://127.0.0.1:8001` | Base URL for `conversational_app`. |
| `FLIGHTS_SEARCH_BASE_URL` | k6 | `http://127.0.0.1:8000` | Base URL for `flights_search_app`. |
| `CONVERSATIONAL_BASE_URL` | k6 | `http://127.0.0.1:8001` | Base URL for `conversational_app`. |
| `TARGET_VUS` | k6 | `5` | Peak concurrent virtual users during steady state. |
| `RAMP_UP_DURATION` | k6 | `30s` | Ramp-up stage duration. |
| `STEADY_DURATION` | k6 | `1m` | Steady-state stage duration. |
| `RAMP_DOWN_DURATION` | k6 | `15s` | Ramp-down stage duration. |
| `LOAD_TEST_ORIGIN` | Both | `Paris` | Origin city sent in search payloads. |
| `LOAD_TEST_DESTINATION` | Both | `New York` | Destination city sent in search payloads. |
| `LOAD_TEST_DEPARTURE_DATE` | Both | `2026-06-15` | Outbound date (`YYYY-MM-DD`). |
| `LOAD_TEST_RETURN_DATE` | Both | `2026-06-22` | Return date (`YYYY-MM-DD`). |
| `LOAD_TEST_PASSENGERS` | Both | `1` | Passenger count (`1`–`9`). |
