/**
 * @fileoverview Frontend API client utilities for versioned backend routing,
 * runtime URL resolution, multi-currency price parsing, and timeout-bounded
 * cross-region POST failover.
 */

export const API_V1_PREFIX = '/api/v1';

/**
 * Default per-attempt HTTP timeout in milliseconds (12 seconds).
 * Bounds primary + warm-secondary failover to <= 24 seconds total, honoring
 * the documented <= 25s regional failover RTO instead of Cloud Run's 300s ceiling.
 */
export const DEFAULT_REQUEST_TIMEOUT_MS = 12000;

/**
 * Resolves a frontend environment URL using 3-tier precedence:
 * 1. Cloud Run runtime injection (`window.__ENV__`)
 * 2. Vite build-time env (`import.meta.env`)
 * 3. Provided default fallback URL
 *
 * Strips surrounding whitespace and any trailing slash from the resolved URL.
 *
 * @param {string} envKey - Environment variable key (e.g. `'VITE_FLIGHTS_SEARCH_API_URL'`).
 * @param {string} [defaultUrl=''] - Fallback URL used when runtime and build-time values are absent.
 * @returns {string} Normalized base URL without a trailing slash (or `''` if unset).
 */
export function resolveBackendUrl(envKey, defaultUrl = '') {
  const runtimeVal = typeof window !== 'undefined' ? window.__ENV__?.[envKey] : '';
  const buildVal = import.meta.env?.[envKey];
  return (runtimeVal || buildVal || defaultUrl).trim().replace(/\/$/, '');
}

/**
 * Extracts a non-negative numeric flight price from currency-formatted strings
 * (e.g. `"520 EUR"`, `"$520"`, `"€520"`, `"£1,250.50"`) or numeric values.
 *
 * @param {string | number | null | undefined} priceStr - Raw price value from a flight object.
 * @returns {number} Parsed non-negative numeric price, or `NaN` when unparseable or negative.
 */
export function parseFlightPrice(priceStr) {
  if (typeof priceStr === 'number') {
    return Number.isFinite(priceStr) && priceStr >= 0 ? priceStr : Number.NaN;
  }
  if (typeof priceStr !== 'string') {
    return Number.NaN;
  }
  const normalized = priceStr.replace(/,/g, '').trim();
  if (!normalized) {
    return Number.NaN;
  }
  const match = normalized.match(/-?\d+(?:\.\d+)?/);
  if (!match) {
    return Number.NaN;
  }
  const parsed = Number.parseFloat(match[0]);
  return parsed >= 0 ? parsed : Number.NaN;
}

/**
 * Executes a single JSON POST request bounded by an `AbortController` timeout
 * and always clears its timer in a `finally` block.
 *
 * @param {string} url - Fully qualified target endpoint URL.
 * @param {string} serializedBody - JSON-serialized request payload.
 * @param {typeof fetch} fetchImpl - Fetch implementation used to execute the request.
 * @param {number} timeoutMs - Per-attempt timeout in milliseconds.
 * @returns {Promise<Response>} Resolves with the HTTP `Response` from the target endpoint.
 * @throws {Error} Throws an `AbortError` when the attempt exceeds `timeoutMs`, or a network error if fetch fails.
 */
async function fetchJsonWithTimeout(url, serializedBody, fetchImpl, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    controller.abort();
  }, timeoutMs);

  try {
    return await fetchImpl(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: serializedBody,
      signal: controller.signal,
    });
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Executes a timeout-bounded JSON POST request against `primaryUrl` and
 * automatically fails over once to `fallbackUrl` (warm secondary Cloud Run
 * region) on timeout (`AbortError`), network failure, or HTTP 5xx server error.
 * HTTP 4xx client validation errors return immediately without retrying.
 *
 * @param {object} options - Request and failover configuration.
 * @param {string} options.primaryUrl - Base URL of the primary regional backend.
 * @param {string} [options.fallbackUrl=''] - Optional base URL of the warm secondary regional backend.
 * @param {string} options.path - Endpoint path (e.g. `'/api/v1/run-flights-search'`).
 * @param {unknown} options.payload - JSON-serializable request body.
 * @param {typeof fetch} [options.fetchImpl=fetch] - Optional fetch implementation for dependency injection in tests.
 * @param {number} [options.timeoutMs=DEFAULT_REQUEST_TIMEOUT_MS] - Per-attempt timeout in milliseconds (must be > 0).
 * @returns {Promise<Response>} The HTTP `Response` from either the primary or fallback endpoint.
 * @throws {RangeError} Throws when `timeoutMs` is not a positive finite number.
 * @throws {Error} Propagates `AbortError` or network errors when no distinct fallback is configured or both regions fail.
 */
export async function postWithRegionalFailover({
  primaryUrl,
  fallbackUrl = '',
  path,
  payload,
  fetchImpl = fetch,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
}) {
  if (typeof timeoutMs !== 'number' || !Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    throw new RangeError('timeoutMs must be a positive finite number');
  }

  const primary = (primaryUrl || '').trim().replace(/\/$/, '');
  const fallback = (fallbackUrl || '').trim().replace(/\/$/, '');
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const hasDistinctFallback = Boolean(fallback && fallback !== primary);
  const serializedBody = JSON.stringify(payload);

  try {
    const response = await fetchJsonWithTimeout(
      `${primary}${normalizedPath}`,
      serializedBody,
      fetchImpl,
      timeoutMs
    );
    if (response.status >= 500 && hasDistinctFallback) {
      console.warn(
        `[RegionalFailover] Primary endpoint ${primary}${normalizedPath} returned HTTP ${response.status}. Retrying against warm secondary endpoint ${fallback}${normalizedPath}.`
      );
      return await fetchJsonWithTimeout(
        `${fallback}${normalizedPath}`,
        serializedBody,
        fetchImpl,
        timeoutMs
      );
    }
    return response;
  } catch (err) {
    if (!hasDistinctFallback) {
      throw err;
    }
    const reason =
      err?.name === 'AbortError'
        ? `timed out after ${timeoutMs}ms`
        : err?.message || String(err);
    console.warn(
      `[RegionalFailover] Primary endpoint ${primary}${normalizedPath} failed (${reason}). Failing over to warm secondary endpoint ${fallback}${normalizedPath}.`
    );
    return await fetchJsonWithTimeout(
      `${fallback}${normalizedPath}`,
      serializedBody,
      fetchImpl,
      timeoutMs
    );
  }
}
