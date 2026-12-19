// The usage statistics behind the stats page, served by the playground service at /stats.
// The schema is defined by playground/src/readie_playground/stats.py; change both together.

export type Percentiles = {p50: number; p95: number; p99: number};

export type Stats = {
  version: 1;
  generated_at: string;
  window_hours: number;
  requests: {total: number; hourly: {start: string; count: number}[]} | null;
  // Successes divided by successes plus server errors; null when neither occurred.
  success_rate: number | null;
  latency_ms: {
    // Version 1 key: successful router RPCs, not client-observed time.
    end_to_end: Percentiles | null;
    // Per attempt, from acquisition through executor connection.
    sandbox_ready: Percentiles | null;
  };
};

const TIMEOUT_MS = 10_000;

/**
 * The stats route next to the playground's execution endpoint: https://run.readie.org gives
 * https://run.readie.org/stats, and https://host/playground/run gives
 * https://host/playground/stats. An empty or invalid setting gives null.
 */
export function statsUrl(playgroundUrl: string): string | null {
  if (!playgroundUrl) return null;
  try {
    return new URL('stats', playgroundUrl).href;
  } catch {
    return null;
  }
}

const isNumber = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

function isPercentiles(value: unknown): value is Percentiles | null {
  return value === null || (isObject(value) && isNumber(value.p50) && isNumber(value.p95) && isNumber(value.p99));
}

function isRequests(value: unknown): value is Stats['requests'] {
  if (value === null) return true;
  return (
    isObject(value) &&
    isNumber(value.total) &&
    Array.isArray(value.hourly) &&
    value.hourly.every((hour) => isObject(hour) && typeof hour.start === 'string' && isNumber(hour.count))
  );
}

/** Checks the shape of a parsed response, so the page never renders a partial object. */
export function parseStats(body: unknown): Stats {
  if (
    !isObject(body) ||
    body.version !== 1 ||
    typeof body.generated_at !== 'string' ||
    !isNumber(body.window_hours) ||
    !isRequests(body.requests) ||
    !(body.success_rate === null || isNumber(body.success_rate)) ||
    !isObject(body.latency_ms) ||
    !isPercentiles(body.latency_ms.end_to_end) ||
    !isPercentiles(body.latency_ms.sandbox_ready)
  ) {
    throw new Error('The statistics have an unexpected format.');
  }
  return body as Stats;
}

/** Fetches and checks the statistics. Throws on a network error, a timeout or a bad response. */
export async function fetchStats(
  url: string,
  signal: AbortSignal,
  fetchRequest: typeof fetch = fetch,
): Promise<Stats> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  const timeout = setTimeout(abort, TIMEOUT_MS);
  signal.addEventListener('abort', abort);
  try {
    if (signal.aborted) abort();
    const res = await fetchRequest(url, {signal: controller.signal});
    if (!res.ok) throw new Error(`The statistics request failed with status ${res.status}.`);
    return parseStats(await res.json());
  } finally {
    clearTimeout(timeout);
    signal.removeEventListener('abort', abort);
  }
}
