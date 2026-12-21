import fs from 'fs';
import os from 'os';
import path from 'path';
import { jest } from '@jest/globals';
import {
  is_quiet_time,
  period_of,
  start_quiet_time_preset,
} from '../quiet_time.js';

const quiet = {
  enabled: true,
  start: '21:00',
  end: '07:30',
  card_command: 'command:say/Go to bed!',
  preset: 'bedtime',
};
const at = (day, hh, mm) => new Date(2026, 11, day, hh, mm);
const flush = () => new Promise((r) => setImmediate(r));

describe('is_quiet_time', () => {
  test.each([
    [20, 59, false],
    [21, 0, true],
    [23, 30, true],
    [3, 0, true],
    [7, 29, true],
    [7, 30, false],
    [12, 0, false],
  ])('%i:%i overnight window -> %s', (hh, mm, expected) => {
    expect(is_quiet_time(quiet, at(21, hh, mm))).toBe(expected);
  });

  test('a window within one day', () => {
    const nap = { ...quiet, start: '13:00', end: '15:00' };
    expect(is_quiet_time(nap, at(21, 14, 0))).toBe(true);
    expect(is_quiet_time(nap, at(21, 16, 0))).toBe(false);
  });

  test('off when disabled', () => {
    expect(is_quiet_time({ ...quiet, enabled: false }, at(21, 23, 0))).toBe(
      false
    );
  });

  test('a night is named after the evening it began', () => {
    expect(period_of(quiet, at(21, 23, 0))).toBe('2026-12-21');
    expect(period_of(quiet, at(22, 3, 0))).toBe('2026-12-21');
  });
});

describe('start_quiet_time_preset', () => {
  let dir, state_file, stops;
  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'quiet-'));
    state_file = path.join(dir, 'quiet-time');
    stops = [];
    jest.spyOn(console, 'log').mockImplementation(() => {});
    jest.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => {
    stops.forEach((stop) => stop());
    fs.rmSync(dir, { recursive: true });
    jest.restoreAllMocks();
  });
  const start = (run, now) => {
    stops.push(
      start_quiet_time_preset(quiet, run, { state_file, every_ms: 1e9, now })
    );
  };

  test('plays the preset once a night, even across a restart', async () => {
    const run = jest.fn().mockResolvedValue();
    start(run, () => at(21, 21, 1));
    await flush();
    expect(run).toHaveBeenCalledWith('command:preset/bedtime');
    // restarted at 3:30am by the nightly update: not again
    start(run, () => at(22, 3, 30));
    await flush();
    expect(run).toHaveBeenCalledTimes(1);
    // next night: yes
    start(run, () => at(22, 21, 0));
    await flush();
    expect(run).toHaveBeenCalledTimes(2);
  });

  test('not outside quiet time', async () => {
    const run = jest.fn().mockResolvedValue();
    start(run, () => at(21, 12, 0));
    await flush();
    expect(run).not.toHaveBeenCalled();
  });

  test('a failure is tried again', async () => {
    const run = jest
      .fn()
      .mockRejectedValueOnce(new Error('no API'))
      .mockResolvedValue();
    start(run, () => at(21, 22, 0));
    await flush();
    expect(fs.existsSync(state_file)).toBe(false);
    start(run, () => at(21, 22, 1));
    await flush();
    expect(run).toHaveBeenCalledTimes(2);
    expect(fs.readFileSync(state_file, 'utf-8').trim()).toBe('2026-12-21');
  });

  test('does nothing without a preset', () => {
    const run = jest.fn();
    stops.push(
      start_quiet_time_preset({ ...quiet, preset: '' }, run, { state_file })
    );
    expect(run).not.toHaveBeenCalled();
  });
});
