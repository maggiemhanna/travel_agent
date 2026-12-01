/**
 * k6 Load Test for the Travel Agent Microservices.
 *
 * Exercises:
 * 1. Readiness probes (`GET /readyz`) on both `flights_search_app` and `conversational_app`.
 * 2. Flight search (`POST /api/v1/run-flights-search`).
 * 3. Multi-turn conversational workflow (`POST /api/v1/run-conversational`) preserving
 *    the server-assigned `session_id`, followed by cleanup (`DELETE /api/v1/sessions/{session_id}`).
 *
 * Enforced SLO thresholds:
 * - p95 request latency < 15s (`http_req_duration: ['p(95)<15000']`)
 * - HTTP error rate < 1% (`http_req_failed: ['rate<0.01']`)
 */

import http from 'k6/http';
import { check, sleep } from 'k6';

const FLIGHTS_SEARCH_BASE_URL = (
  __ENV.FLIGHTS_SEARCH_BASE_URL || 'http://127.0.0.1:8000'
).replace(/\/+$/, '');
const CONVERSATIONAL_BASE_URL = (
  __ENV.CONVERSATIONAL_BASE_URL || 'http://127.0.0.1:8001'
).replace(/\/+$/, '');

export const options = {
  stages: [
    { duration: __ENV.RAMP_UP_DURATION || '30s', target: Number(__ENV.TARGET_VUS || 5) },
    { duration: __ENV.STEADY_DURATION || '1m', target: Number(__ENV.TARGET_VUS || 5) },
    { duration: __ENV.RAMP_DOWN_DURATION || '15s', target: 0 },
  ],
  thresholds: {
    http_req_duration: ['p(95)<15000'],
    http_req_failed: ['rate<0.01'],
  },
};

const JSON_HEADERS = { 'Content-Type': 'application/json' };

const FLIGHT_SEARCH_PAYLOAD = {
  origin: __ENV.LOAD_TEST_ORIGIN || 'Paris',
  destination: __ENV.LOAD_TEST_DESTINATION || 'New York',
  departure_date: __ENV.LOAD_TEST_DEPARTURE_DATE || '2026-06-15',
  return_date: __ENV.LOAD_TEST_RETURN_DATE || '2026-06-22',
  passengers: Number(__ENV.LOAD_TEST_PASSENGERS || 1),
};

const SAMPLE_FLIGHTS = [
  {
    origin: 'Paris (CDG)',
    destination: 'New York (JFK)',
    departure_date: '2026-06-15',
    return_date: '2026-06-22',
    departure_time: '10:30',
    arrival_time: '13:00',
    return_time: '17:30',
    return_arrival_time: '06:45 +1',
    price: '650 EUR',
    airline: 'Air France',
    flight_number: 'AF006',
    stops: 0,
    stopover_cities: [],
  },
];

/**
 * Default k6 virtual user scenario executing readiness checks, flight search,
 * a two-turn stateful chat session, and session cleanup.
 */
export default function runTravelAgentScenario() {
  // 1. Readiness probes
  const fsReady = http.get(`${FLIGHTS_SEARCH_BASE_URL}/readyz`, {
    tags: { endpoint: 'flights_search_readyz' },
  });
  check(fsReady, {
    'flights_search /readyz is 200': (r) => r.status === 200,
  });

  const convReady = http.get(`${CONVERSATIONAL_BASE_URL}/readyz`, {
    tags: { endpoint: 'conversational_readyz' },
  });
  check(convReady, {
    'conversational /readyz is 200': (r) => r.status === 200,
  });

  // 2. Flight search
  const searchRes = http.post(
    `${FLIGHTS_SEARCH_BASE_URL}/api/v1/run-flights-search`,
    JSON.stringify(FLIGHT_SEARCH_PAYLOAD),
    { headers: JSON_HEADERS, tags: { endpoint: 'run_flights_search' } }
  );
  check(searchRes, {
    'flights_search returned 200': (r) => r.status === 200,
    'flights_search status is success': (r) => r.json('status') === 'success',
  });

  let flightsInput = SAMPLE_FLIGHTS;
  if (searchRes.status === 200) {
    const firstResult = searchRes.json('results.0');
    if (firstResult && Array.isArray(firstResult.flights) && firstResult.flights.length > 0) {
      flightsInput = firstResult.flights;
    }
  }

  // 3. Multi-turn conversational workflow (Turn 1 -> Turn 2 preserving session_id)
  const turn1Res = http.post(
    `${CONVERSATIONAL_BASE_URL}/api/v1/run-conversational`,
    JSON.stringify({
      user_message: 'Show me direct flights only',
      flights_search_input: FLIGHT_SEARCH_PAYLOAD,
      flights_input: flightsInput,
    }),
    { headers: JSON_HEADERS, tags: { endpoint: 'run_conversational_turn1' } }
  );
  check(turn1Res, {
    'conversational turn 1 returned 200': (r) => r.status === 200,
    'conversational turn 1 returned session_id': (r) => Boolean(r.json('session_id')),
  });

  const sessionId = turn1Res.status === 200 ? turn1Res.json('session_id') : null;
  if (sessionId) {
    const turn2Res = http.post(
      `${CONVERSATIONAL_BASE_URL}/api/v1/run-conversational`,
      JSON.stringify({
        session_id: sessionId,
        user_message: 'Keep flights under 600 EUR instead',
        flights_search_input: FLIGHT_SEARCH_PAYLOAD,
        flights_input: flightsInput,
      }),
      { headers: JSON_HEADERS, tags: { endpoint: 'run_conversational_turn2' } }
    );
    check(turn2Res, {
      'conversational turn 2 returned 200': (r) => r.status === 200,
      'conversational turn 2 preserved session_id': (r) =>
        r.json('session_id') === sessionId,
    });

    // 4. Clean up server-side session
    const deleteRes = http.del(
      `${CONVERSATIONAL_BASE_URL}/api/v1/sessions/${sessionId}`,
      null,
      { tags: { endpoint: 'delete_session' } }
    );
    check(deleteRes, {
      'session cleanup returned 200': (r) => r.status === 200,
    });
  }

  sleep(1);
}
