import nfcCard from 'nfccard-tool';
import process_sonos_command from '../process_sonos_command.js';
import sonos_nfc from '../sonos_nfc.js';
import EventEmitter from './event_emitter.js';
import { jest } from '@jest/globals';

jest.mock('../process_sonos_command.js');

describe('newest card wins', () => {
  let nfc, reader;

  beforeEach(async () => {
    jest.resetAllMocks();
    nfcCard.isFormatedAsNDEF.mockReturnValue(true);
    nfcCard.hasReadPermissions.mockReturnValue(true);
    nfcCard.hasNDEFMessage.mockReturnValue(true);
    nfcCard.parseNDEF.mockImplementation((msg) => [
      { type: 'text', text: msg },
    ]);

    nfc = new EventEmitter();
    // Each card's "contents" is its uid, so we can tell them apart
    let next_text = null;
    reader = new EventEmitter({
      read: () => Promise.resolve(next_text),
      reader: { name: 'Mock Reader' },
    });
    reader.put = (uid) => {
      next_text = `spotify:${uid}`;
      return reader.emit('card', { type: 'ntag', uid });
    };
  });

  test('A new card cancels the one still playing', async () => {
    const signals = [];
    process_sonos_command.mockImplementation(
      (text, { signal }) =>
        new Promise((resolve, reject) => {
          signals.push(signal);
          if (text === 'spotify:A') {
            // Slow: only finishes if cancelled
            signal.addEventListener('abort', () => reject(signal.reason));
          } else resolve();
        })
    );
    const log = jest.spyOn(console, 'log');

    sonos_nfc(nfc);
    await nfc.emit('reader', reader);
    const first = reader.put('A');
    await new Promise((r) => setImmediate(r));
    await reader.put('B');
    await first;

    expect(process_sonos_command).toHaveBeenCalledTimes(2);
    expect(signals[0].aborted).toBe(true);
    expect(signals[1].aborted).toBe(false);
    expect(log).toHaveBeenCalledWith(
      expect.stringContaining('a new card arrived')
    );
  });

  test('A blank card does not cancel the card being set up', async () => {
    const signals = [];
    process_sonos_command.mockImplementation((text, { signal }) => {
      signals.push(signal);
      return new Promise(() => {}); // still setting up
    });
    jest.spyOn(console, 'log').mockImplementation(() => {});

    sonos_nfc(nfc);
    await nfc.emit('reader', reader);
    reader.put('A');
    await new Promise((r) => setImmediate(r));
    nfcCard.hasNDEFMessage.mockReturnValue(false); // B is blank
    await reader.put('B');

    expect(process_sonos_command).toHaveBeenCalledTimes(1);
    expect(signals[0].aborted).toBe(false);
  });

  test('The same card read again straight away is ignored', async () => {
    process_sonos_command.mockResolvedValue();

    sonos_nfc(nfc, { debounce_ms: 10000 });
    await nfc.emit('reader', reader);
    await reader.put('A');
    await reader.put('A');

    expect(process_sonos_command).toHaveBeenCalledTimes(1);
  });

  test('The same card plays again once the debounce time has passed', async () => {
    process_sonos_command.mockResolvedValue();

    sonos_nfc(nfc, { debounce_ms: 0 });
    await nfc.emit('reader', reader);
    await reader.put('A');
    await reader.put('A');

    expect(process_sonos_command).toHaveBeenCalledTimes(2);
  });

  test('A card that failed can be retried straight away', async () => {
    process_sonos_command
      .mockRejectedValueOnce(new Error('Sonos unreachable'))
      .mockResolvedValue();
    jest.spyOn(console, 'error').mockImplementation(() => {});

    sonos_nfc(nfc, { debounce_ms: 10000 });
    await nfc.emit('reader', reader);
    await reader.put('A');
    await reader.put('A');

    expect(process_sonos_command).toHaveBeenCalledTimes(2);
  });

  test('Reports reader count and last card', async () => {
    process_sonos_command.mockResolvedValue();
    const on_status = jest.fn();

    sonos_nfc(nfc, { on_status });
    await nfc.emit('reader', reader);
    expect(on_status).toHaveBeenLastCalledWith(
      expect.objectContaining({ readers: 1 })
    );
    await reader.put('A');
    expect(on_status).toHaveBeenLastCalledWith(
      expect.objectContaining({
        last_card: expect.objectContaining({ uid: 'A' }),
      })
    );
    await reader.emit('end');
    expect(on_status).toHaveBeenLastCalledWith(
      expect.objectContaining({ readers: 0 })
    );
  });
});
