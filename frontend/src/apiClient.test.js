import assert from 'node:assert/strict';
import test from 'node:test';

import {
  DEFAULT_REQUEST_TIMEOUT_MS,
  parseFlightPrice,
  postWithRegionalFailover,
  resolveBackendUrl,
} from './apiClient.js';

const PRIMARY_URL = 'https://flights-paris.a.run.app';
const FALLBACK_URL = 'https://flights-belgium.a.run.app';

test('resolveBackendUrl enforces runtime window.__ENV__ precedence and strips trailing slashes', () => {
  const prevWindow = globalThis.window;
  try {
    delete globalThis.window;
    assert.equal(
      resolveBackendUrl('VITE_FLIGHTS_SEARCH_API_URL', 'http://127.0.0.1:8000/'),
      'http://127.0.0.1:8000'
    );

    globalThis.window = {
      __ENV__: {
        VITE_FLIGHTS_SEARCH_API_URL: '  https://prod-paris.a.run.app/  ',
      },
    };
    assert.equal(
      resolveBackendUrl('VITE_FLIGHTS_SEARCH_API_URL', 'http://127.0.0.1:8000'),
      'https://prod-paris.a.run.app'
    );
  } finally {
    if (prevWindow === undefined) {
      delete globalThis.window;
    } else {
      globalThis.window = prevWindow;
    }
  }
});

test('postWithRegionalFailover returns primary 200 OK without calling warm secondary region', async () => {
  const calls = [];
  const mockFetch = async (url, init) => {
    calls.push({ url, method: init.method });
    return { ok: true, status: 200, json: async () => ({ status: 'success' }) };
  };

  const resp = await postWithRegionalFailover({
    primaryUrl: `${PRIMARY_URL}/`,
    fallbackUrl: `${FALLBACK_URL}/`,
    path: 'run-flights-search',
    payload: { origin: 'Paris' },
    fetchImpl: mockFetch,
  });

  assert.equal(resp.status, 200);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, `${PRIMARY_URL}/run-flights-search`);
});

test('postWithRegionalFailover automatically fails over to warm secondary region on HTTP 503', async () => {
  const calls = [];
  const mockFetch = async (url) => {
    calls.push(url);
    if (url.startsWith(PRIMARY_URL)) {
      return { ok: false, status: 503 };
    }
    return { ok: true, status: 200, json: async () => ({ region: 'europe-west1' }) };
  };

  const resp = await postWithRegionalFailover({
    primaryUrl: PRIMARY_URL,
    fallbackUrl: FALLBACK_URL,
    path: '/run-conversational',
    payload: { user_message: 'hello' },
    fetchImpl: mockFetch,
  });

  assert.equal(resp.status, 200);
  assert.deepEqual(calls, [
    `${PRIMARY_URL}/run-conversational`,
    `${FALLBACK_URL}/run-conversational`,
  ]);
});

test('postWithRegionalFailover automatically fails over on primary network TypeError', async () => {
  const calls = [];
  const mockFetch = async (url) => {
    calls.push(url);
    if (url.startsWith(PRIMARY_URL)) {
      throw new TypeError('Failed to fetch');
    }
    return { ok: true, status: 200 };
  };

  const resp = await postWithRegionalFailover({
    primaryUrl: PRIMARY_URL,
    fallbackUrl: FALLBACK_URL,
    path: '/run-flights-search',
    payload: { origin: 'Paris' },
    fetchImpl: mockFetch,
  });

  assert.equal(resp.status, 200);
  assert.deepEqual(calls, [
    `${PRIMARY_URL}/run-flights-search`,
    `${FALLBACK_URL}/run-flights-search`,
  ]);
});

test('postWithRegionalFailover does NOT retry warm secondary region on HTTP 422 client validation error', async () => {
  const calls = [];
  const mockFetch = async (url) => {
    calls.push(url);
    return { ok: false, status: 422 };
  };

  const resp = await postWithRegionalFailover({
    primaryUrl: PRIMARY_URL,
    fallbackUrl: FALLBACK_URL,
    path: '/run-conversational',
    payload: {},
    fetchImpl: mockFetch,
  });

  assert.equal(resp.status, 422);
  assert.deepEqual(calls, [`${PRIMARY_URL}/run-conversational`]);
});

test('postWithRegionalFailover skips redundant retry when fallbackUrl is empty or identical, and propagates dual outage', async () => {
  let singleRegionCalls = 0;
  await assert.rejects(
    () =>
      postWithRegionalFailover({
        primaryUrl: PRIMARY_URL,
        fallbackUrl: PRIMARY_URL,
        path: '/run-flights-search',
        payload: {},
        fetchImpl: async () => {
          singleRegionCalls += 1;
          throw new TypeError('DNS failure');
        },
      }),
    /DNS failure/
  );
  assert.equal(singleRegionCalls, 1);

  let dualOutageCalls = 0;
  await assert.rejects(
    () =>
      postWithRegionalFailover({
        primaryUrl: PRIMARY_URL,
        fallbackUrl: FALLBACK_URL,
        path: '/run-flights-search',
        payload: {},
        fetchImpl: async () => {
          dualOutageCalls += 1;
          throw new TypeError('Both regions unreachable');
        },
      }),
    /Both regions unreachable/
  );
  assert.equal(dualOutageCalls, 2);
});

test('parseFlightPrice handles multi-currency formats and safely rejects malformed/degraded strings', () => {
  assert.equal(parseFlightPrice('520 EUR'), 520);
  assert.equal(parseFlightPrice('$520'), 520);
  assert.equal(parseFlightPrice('€520'), 520);
  assert.equal(parseFlightPrice('£1,250.50'), 1250.5);
  assert.equal(parseFlightPrice('USD 780'), 780);
  assert.equal(parseFlightPrice(640), 640);

  assert.ok(Number.isNaN(parseFlightPrice('')));
  assert.ok(Number.isNaN(parseFlightPrice('N/A')));
  assert.ok(Number.isNaN(parseFlightPrice('-50 USD')));
  assert.ok(Number.isNaN(parseFlightPrice(null)));
  assert.ok(Number.isNaN(parseFlightPrice(undefined)));

  const sampleFlights = [
    { flight_number: 'AF006', price: '€520' },
    { flight_number: 'DL265', price: '$610' },
    { flight_number: 'UA057', price: '820 EUR' },
    { flight_number: 'BROKEN', price: 'unavailable' },
  ];
  const under650 = sampleFlights.filter((f) => parseFlightPrice(f.price) <= 650);
  assert.deepEqual(
    under650.map((f) => f.flight_number),
    ['AF006', 'DL265']
  );
});

test('postWithRegionalFailover preserves /api/v1 versioned endpoint paths across primary and warm secondary regions', async () => {
  const { API_V1_PREFIX } = await import('./apiClient.js');
  assert.equal(API_V1_PREFIX, '/api/v1');

  const calls = [];
  const mockFetch = async (url) => {
    calls.push(url);
    if (url.startsWith(PRIMARY_URL)) {
      return { ok: false, status: 502 };
    }
    return { ok: true, status: 200, json: async () => ({ status: 'success' }) };
  };

  const resp = await postWithRegionalFailover({
    primaryUrl: `${PRIMARY_URL}/`,
    fallbackUrl: `${FALLBACK_URL}/`,
    path: `${API_V1_PREFIX}/run-flights-search`,
    payload: { origin: 'Paris', destination: 'New York' },
    fetchImpl: mockFetch,
  });

  assert.equal(resp.status, 200);
  assert.deepEqual(calls, [
    `${PRIMARY_URL}/api/v1/run-flights-search`,
    `${FALLBACK_URL}/api/v1/run-flights-search`,
  ]);
});

/**
 * Helper that simulates a hanging fetch request that respects AbortSignal
 * and rejects with an AbortError when aborted.
 */
function createAbortableHangingFetch(onCall) {
  return (url, init) =>
    new Promise((_, reject) => {
      if (onCall) {
        onCall(url, init);
      }
      const onAbort = () => {
        const abortErr = new Error('The operation was aborted.');
        abortErr.name = 'AbortError';
        reject(abortErr);
      };
      if (init?.signal?.aborted) {
        onAbort();
        return;
      }
      init?.signal?.addEventListener('abort', onAbort, { once: true });
    });
}

test('DEFAULT_REQUEST_TIMEOUT_MS is 12000ms to bound dual-region failover within 24s', () => {
  assert.equal(DEFAULT_REQUEST_TIMEOUT_MS, 12000);
});

test('postWithRegionalFailover triggers automatic failover to secondary region on primary AbortController timeout', async () => {
  const calls = [];
  const warnings = [];
  const originalWarn = console.warn;
  console.warn = (...args) => warnings.push(args.join(' '));

  const hangingPrimary = createAbortableHangingFetch((url, init) => {
    calls.push({ url, signal: init.signal });
  });

  const mockFetch = (url, init) => {
    if (url.startsWith(PRIMARY_URL)) {
      return hangingPrimary(url, init);
    }
    calls.push({ url, signal: init.signal });
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ region: 'europe-west1' }),
    });
  };

  try {
    const resp = await postWithRegionalFailover({
      primaryUrl: PRIMARY_URL,
      fallbackUrl: FALLBACK_URL,
      path: '/api/v1/run-flights-search',
      payload: { origin: 'Paris' },
      fetchImpl: mockFetch,
      timeoutMs: 25,
    });

    assert.equal(resp.status, 200);
    assert.equal(calls.length, 2);
    assert.equal(calls[0].url, `${PRIMARY_URL}/api/v1/run-flights-search`);
    assert.equal(calls[1].url, `${FALLBACK_URL}/api/v1/run-flights-search`);
    assert.ok(calls[0].signal instanceof AbortSignal);
    assert.ok(calls[1].signal instanceof AbortSignal);
    assert.notEqual(calls[0].signal, calls[1].signal);
    assert.equal(calls[0].signal.aborted, true);
    assert.equal(calls[1].signal.aborted, false);
    assert.equal(warnings.length, 1);
    assert.match(warnings[0], /\[RegionalFailover\].*timed out after 25ms/);
  } finally {
    console.warn = originalWarn;
  }
});

test('postWithRegionalFailover rejects with AbortError on single-region timeout', async () => {
  let attempts = 0;
  const hangingFetch = createAbortableHangingFetch(() => {
    attempts += 1;
  });

  await assert.rejects(
    () =>
      postWithRegionalFailover({
        primaryUrl: PRIMARY_URL,
        fallbackUrl: '',
        path: '/api/v1/run-flights-search',
        payload: { origin: 'Paris' },
        fetchImpl: hangingFetch,
        timeoutMs: 25,
      }),
    (err) => err?.name === 'AbortError'
  );
  assert.equal(attempts, 1);
});

test('postWithRegionalFailover rejects cleanly with AbortError when both regions time out', async () => {
  const signals = [];
  const hangingFetch = createAbortableHangingFetch((_url, init) => {
    signals.push(init.signal);
  });

  const originalWarn = console.warn;
  console.warn = () => {};
  try {
    await assert.rejects(
      () =>
        postWithRegionalFailover({
          primaryUrl: PRIMARY_URL,
          fallbackUrl: FALLBACK_URL,
          path: '/api/v1/run-conversational',
          payload: { user_message: 'cheap flights' },
          fetchImpl: hangingFetch,
          timeoutMs: 25,
        }),
      (err) => err?.name === 'AbortError'
    );
  } finally {
    console.warn = originalWarn;
  }

  assert.equal(signals.length, 2);
  assert.notEqual(signals[0], signals[1]);
  assert.equal(signals[0].aborted, true);
  assert.equal(signals[1].aborted, true);
});

test('postWithRegionalFailover passes AbortSignal to fetchImpl and clears timers on fast responses', async () => {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const scheduledTimers = [];
  const clearedTimers = [];

  globalThis.setTimeout = (...args) => {
    const id = originalSetTimeout(...args);
    scheduledTimers.push(id);
    return id;
  };
  globalThis.clearTimeout = (id) => {
    clearedTimers.push(id);
    return originalClearTimeout(id);
  };

  let receivedSignal = null;
  const fastFetch = async (_url, init) => {
    receivedSignal = init.signal;
    return { ok: true, status: 200 };
  };

  try {
    const resp = await postWithRegionalFailover({
      primaryUrl: PRIMARY_URL,
      fallbackUrl: FALLBACK_URL,
      path: '/api/v1/run-flights-search',
      payload: { origin: 'Paris' },
      fetchImpl: fastFetch,
      timeoutMs: 5000,
    });

    assert.equal(resp.status, 200);
    assert.ok(receivedSignal instanceof AbortSignal);
    assert.equal(receivedSignal.aborted, false);
    assert.equal(scheduledTimers.length, 1);
    assert.equal(clearedTimers.length, 1);
    assert.equal(clearedTimers[0], scheduledTimers[0]);
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  }
});

test('postWithRegionalFailover rejects invalid timeoutMs with RangeError', async () => {
  await assert.rejects(
    () =>
      postWithRegionalFailover({
        primaryUrl: PRIMARY_URL,
        path: '/api/v1/run-flights-search',
        payload: {},
        timeoutMs: 0,
      }),
    RangeError
  );
});



