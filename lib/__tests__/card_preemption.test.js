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

  test('Quiet time: any card plays the quiet time command, without reading it', async () => {
    process_sonos_command.mockResolvedValue();
    const read = jest.spyOn(reader, 'read');
    sonos_nfc(nfc, {
      quiet_time: {
        enabled: true,
        start: '21:00',
        end: '07:30',
        card_command: 'command:say/Go to bed!',
      },
      clock: () => new Date(2026, 11, 21, 22, 0),
    });
    await nfc.emit('reader', reader);
    await reader.put('A');
    expect(read).not.toHaveBeenCalled();
    expect(process_sonos_command).toHaveBeenCalledWith(
      'command:say/Go to bed!',
      expect.anything()
    );
  });

  test('Daytime: cards play as normal', async () => {
    process_sonos_command.mockResolvedValue();
    sonos_nfc(nfc, {
      quiet_time: {
        enabled: true,
        start: '21:00',
        end: '07:30',
        card_command: 'x',
      },
      clock: () => new Date(2026, 11, 21, 12, 0),
    });
    await nfc.emit('reader', reader);
    await reader.put('A');
    expect(process_sonos_command).toHaveBeenCalledWith(
      'spotify:A',
      expect.anything()
    );
  });

  test('Turns the reader beep off once, on the first card', async () => {
    process_sonos_command.mockResolvedValue();
    reader.transmit = jest.fn().mockResolvedValue(Buffer.from([0x90, 0x00]));
    sonos_nfc(nfc, { reader_beep: false });
    await nfc.emit('reader', reader);
    await reader.put('A');
    await reader.put('B');
    expect(reader.transmit).toHaveBeenCalledTimes(1);
    expect(reader.transmit.mock.calls[0][0]).toEqual(
      Buffer.from([0xff, 0x00, 0x52, 0x00, 0x00])
    );
    expect(process_sonos_command).toHaveBeenCalledTimes(2);
  });

  test('A reader that refuses the beep command still plays cards', async () => {
    process_sonos_command.mockResolvedValue();
    reader.transmit = jest.fn().mockRejectedValue(new Error('not supported'));
    sonos_nfc(nfc, { reader_beep: false });
    await nfc.emit('reader', reader);
    await reader.put('A');
    expect(process_sonos_command).toHaveBeenCalledTimes(1);
  });

  test('Shows the splash screen for a good card, the error screen for a failed one', async () => {
    const notify_display = jest.fn();
    process_sonos_command
      .mockResolvedValueOnce()
      .mockRejectedValueOnce(new Error('Sonos said no'));
    jest.spyOn(console, 'error').mockImplementation(() => {});
    sonos_nfc(nfc, { notify_display });
    await nfc.emit('reader', reader);
    await reader.put('A');
    expect(notify_display.mock.calls).toEqual([['splash']]);
    await reader.put('B');
    expect(notify_display.mock.calls).toEqual([
      ['splash'],
      ['splash'],
      ['error'],
    ]);
  });
});
