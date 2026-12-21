// Small wrapper around fetch for talking to the Sonos HTTP API: every request has a timeout so
// a stuck request can never wedge the program, and can be cancelled when a newer card arrives.

export const sleep = (ms, signal) =>
  new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener(
      'abort',
      () => {
        clearTimeout(timer);
        reject(signal.reason);
      },
      { once: true }
    );
  });

export const is_abort = (err) =>
  err?.name === 'AbortError' || err?.name === 'CancelledError';

export class CancelledError extends Error {
  name = 'CancelledError';
}

const is_timeout = (err) => err?.name === 'TimeoutError';

// GET a URL. Network errors and timeouts are retried (`retries` times); HTTP error statuses are
// returned to the caller to judge. Cancelling `signal` stops immediately without retrying.
export const sonos_get = async (
  url,
  { timeout_ms = 8000, retries = 1, retry_delay_ms = 500, signal } = {}
) => {
  for (let attempt = 0; ; attempt++) {
    if (signal?.aborted) throw signal.reason;
    const timeout = AbortSignal.timeout(timeout_ms);
    const combined = signal ? AbortSignal.any([signal, timeout]) : timeout;
    try {
      return await globalThis.fetch(url, { signal: combined });
    } catch (err) {
      if (signal?.aborted) throw signal.reason;
      const retryable =
        is_timeout(err) || timeout.aborted || err instanceof TypeError;
      if (!retryable || attempt >= retries) {
        if (timeout.aborted) {
          throw new Error(`Timed out after ${timeout_ms}ms fetching ${url}`);
        }
        throw err;
      }
      console.warn(`Request to ${url} failed (${err.message}), retrying`);
      await sleep(retry_delay_ms, signal);
    }
  }
};

// Read a response body for logging: JSON if it parses, else the text
export const read_body = async (res) => {
  try {
    const text = await res.text();
    try {
      return JSON.parse(text);
    } catch {
      return text;
    }
  } catch {
    return undefined;
  }
};
