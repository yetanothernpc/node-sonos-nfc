import { sonos_get, sleep } from '../sonos_api.js';

describe('sonos_get', () => {
  const real_fetch = globalThis.fetch;
  afterEach(() => {
    globalThis.fetch = real_fetch;
  });

  test('Retries once after a network error', async () => {
    const ok = { ok: true, status: 200 };
    globalThis.fetch = jest
      .fn()
      .mockRejectedValueOnce(new TypeError('fetch failed'))
      .mockResolvedValueOnce(ok);

    await expect(
      sonos_get('http://sonos/play', { retry_delay_ms: 1 })
    ).resolves.toBe(ok);
    expect(globalThis.fetch).toHaveBeenCalledTimes(2);
  });

  test('Gives up after a timeout', async () => {
    // Never answers, but honours the abort signal like real fetch
    globalThis.fetch = jest.fn(
      (url, { signal }) =>
        new Promise((resolve, reject) =>
          signal.addEventListener('abort', () => reject(signal.reason))
        )
    );

    await expect(
      sonos_get('http://sonos/play', { timeout_ms: 20, retry_delay_ms: 1 })
    ).rejects.toThrow(/Timed out after 20ms/);
    expect(globalThis.fetch).toHaveBeenCalledTimes(2);
  });

  test('Does not retry an HTTP error status', async () => {
    const bad = { ok: false, status: 500 };
    globalThis.fetch = jest.fn().mockResolvedValue(bad);

    await expect(sonos_get('http://sonos/play')).resolves.toBe(bad);
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  test('Stops without retrying when cancelled', async () => {
    const controller = new AbortController();
    globalThis.fetch = jest.fn(() => {
      controller.abort(new Error('newer card'));
      return Promise.reject(new TypeError('aborted'));
    });

    await expect(
      sonos_get('http://sonos/play', { signal: controller.signal })
    ).rejects.toThrow('newer card');
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });
});

describe('sleep', () => {
  test('Can be cancelled', async () => {
    const controller = new AbortController();
    const done = sleep(10000, controller.signal);
    controller.abort(new Error('stop'));
    await expect(done).rejects.toThrow('stop');
  });
});
