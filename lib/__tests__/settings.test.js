import fs from 'fs';
import os from 'os';
import path from 'path';
import {
  DEFAULTS,
  load_settings,
  validate_settings,
  SettingsError,
} from '../settings.js';

describe('settings', () => {
  let dir;
  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'jukebox-settings-'));
  });
  afterEach(() => {
    fs.rmSync(dir, { recursive: true, force: true });
  });

  test('Fills in defaults for settings an older file lacks', () => {
    const settings = validate_settings({ sonos_room: 'Kitchen' });
    expect(settings).toEqual({ ...DEFAULTS, sonos_room: 'Kitchen' });
  });

  test('Strips a trailing slash from the API address', () => {
    const settings = validate_settings({
      sonos_room: 'Kitchen',
      sonos_http_api: 'http://127.0.0.1:5005/',
    });
    expect(settings.sonos_http_api).toBe('http://127.0.0.1:5005');
  });

  test.each([
    [{ sonos_room: '' }, /sonos_room/],
    [{ sonos_room: 'Kitchen', sonos_http_api: 'not a url' }, /sonos_http_api/],
    [{ sonos_room: 'Kitchen', reset_repeat: 'yes' }, /reset_repeat/],
    [{ sonos_room: 'Kitchen', request_timeout_ms: -1 }, /request_timeout_ms/],
    [[], /JSON object/],
  ])('Rejects bad settings %j', (raw, message) => {
    expect(() => validate_settings(raw)).toThrow(message);
  });

  test('Explains invalid JSON', () => {
    fs.writeFileSync(
      path.join(dir, 'usersettings.json'),
      '{"sonos_room": "A",}'
    );
    expect(() => load_settings({ cwd: dir })).toThrow(SettingsError);
    expect(() => load_settings({ cwd: dir })).toThrow(/not valid JSON/);
  });

  test('Falls back to the example settings', () => {
    fs.writeFileSync(
      path.join(dir, 'usersettings.json.example'),
      JSON.stringify({ sonos_room: 'Example Room' })
    );
    const log = jest.fn();
    expect(load_settings({ cwd: dir, log }).sonos_room).toBe('Example Room');
    expect(log).toHaveBeenCalledWith(expect.stringContaining('not found'));
  });

  test('Uses an explicit settings file', () => {
    const file = path.join(dir, 'custom.json');
    fs.writeFileSync(file, JSON.stringify({ sonos_room: 'Den' }));
    expect(load_settings({ file }).sonos_room).toBe('Den');
  });
});

describe('older setting names', () => {
  test('quiet time and beep settings from the prototype carry over', () => {
    const settings = validate_settings({
      sonos_room: 'Lara',
      quietTimeStart: '21:00',
      quietTimeEnd: '07:30',
      quietTimeEnabled: true,
      quietTimeNfcCommand: 'command:say/Go to bed!',
      quietTimePresetEnabled: true,
      quietTimePresetName: 'bedtime',
      cardReaderBeepDisabled: true,
    });
    expect(settings.reader_beep).toBe(false);
    expect(settings.quiet_time).toEqual({
      enabled: true,
      start: '21:00',
      end: '07:30',
      card_command: 'command:say/Go to bed!',
      preset: 'bedtime',
    });
    expect(settings.quietTimeStart).toBeUndefined();
  });

  test('a disabled preset is left out', () => {
    const settings = validate_settings({
      sonos_room: 'Lara',
      quietTimePresetEnabled: false,
      quietTimePresetName: 'bedtime',
    });
    expect(settings.quiet_time.preset).toBe('');
  });

  test('a bad quiet time is reported', () => {
    expect(() =>
      validate_settings({ sonos_room: 'Lara', quiet_time: { start: '9pm' } })
    ).toThrow(/quiet_time.start/);
  });
});
