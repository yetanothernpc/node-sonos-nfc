import fs from 'fs';
import path from 'path';
import { parse_time } from './quiet_time.js';

// Defaults for every setting, so an older usersettings.json keeps working
export const DEFAULTS = {
  sonos_http_api: 'http://127.0.0.1:5005',
  sonos_room: 'Living Room',
  reset_repeat: true,
  reset_shuffle: true,
  reset_crossfade: true,
  // Give up on a request to the Sonos HTTP API after this long, so one stuck request can't
  // wedge the program
  request_timeout_ms: 8000,
  // Ignore the same card being read again within this many ms (a card wobbling on the reader)
  card_debounce_ms: 3000,
  // Address of music-screen-api's web server, e.g. http://127.0.0.1:8080. When set, a room:
  // card also switches the room shown on the display. Leave empty to disable.
  display_api: '',
  // The Sonos music library share holding downloaded programmes (local: cards), as Sonos
  // knows it, e.g. x-file-cifs://192.168.1.20/Jukebox. Empty: the Jukebox share on this Pi, at
  // its current address. It must match the address the share was added with in the Sonos app.
  local_library: '',
  // Port (on this Pi only) where the card maker switches on card writing. 0 turns it off.
  card_writer_port: 8091,
  // false turns off the card reader's beep (ACR122U-style readers), from the first card on
  reader_beep: true,
  // A nightly window when any card plays card_command instead of its own music (leave
  // card_command empty to let cards play as normal), and preset (a Sonos HTTP API preset name)
  // is started once as the window begins (leave empty for none)
  quiet_time: {
    enabled: false,
    start: '21:00',
    end: '07:30',
    card_command: '',
    preset: '',
  },
};

// Older names for settings, from earlier versions of this jukebox
const migrate = (raw) => {
  const settings = { ...raw };
  if (
    typeof raw.cardReaderBeepDisabled === 'boolean' &&
    raw.reader_beep === undefined
  ) {
    settings.reader_beep = !raw.cardReaderBeepDisabled;
  }
  const legacy = {};
  if (raw.quietTimeEnabled !== undefined) legacy.enabled = raw.quietTimeEnabled;
  if (raw.quietTimeStart !== undefined) legacy.start = raw.quietTimeStart;
  if (raw.quietTimeEnd !== undefined) legacy.end = raw.quietTimeEnd;
  if (raw.quietTimeNfcCommand !== undefined)
    legacy.card_command = raw.quietTimeNfcCommand;
  if (raw.quietTimePresetName !== undefined) {
    legacy.preset =
      raw.quietTimePresetEnabled === false ? '' : raw.quietTimePresetName;
  }
  if (Object.keys(legacy).length)
    settings.quiet_time = { ...legacy, ...raw.quiet_time };
  for (const key of Object.keys(settings)) {
    if (key.startsWith('quietTime') || key === 'cardReaderBeepDisabled')
      delete settings[key];
  }
  return settings;
};

const BOOLEAN_KEYS = [
  'reset_repeat',
  'reset_shuffle',
  'reset_crossfade',
  'reader_beep',
];
const NUMBER_KEYS = [
  'request_timeout_ms',
  'card_debounce_ms',
  'card_writer_port',
];

export class SettingsError extends Error {}

// Check the settings and fill in defaults. Throws a SettingsError that says what to fix.
export const validate_settings = (raw, source = 'settings') => {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new SettingsError(`${source} must contain a JSON object`);
  }
  raw = migrate(raw);
  const settings = { ...DEFAULTS, ...raw };
  settings.quiet_time = { ...DEFAULTS.quiet_time, ...raw.quiet_time };

  if (typeof settings.sonos_room !== 'string' || !settings.sonos_room.trim()) {
    throw new SettingsError(`${source}: sonos_room must be a room name`);
  }
  settings.sonos_room = settings.sonos_room.trim();

  try {
    new URL(settings.sonos_http_api);
  } catch {
    throw new SettingsError(
      `${source}: sonos_http_api must be a URL like http://127.0.0.1:5005, got ${JSON.stringify(settings.sonos_http_api)}`
    );
  }
  settings.sonos_http_api = settings.sonos_http_api.replace(/\/+$/, '');

  if (settings.display_api) {
    try {
      new URL(settings.display_api);
    } catch {
      throw new SettingsError(
        `${source}: display_api must be a URL like http://127.0.0.1:8080 or empty`
      );
    }
    settings.display_api = settings.display_api.replace(/\/+$/, '');
  }

  for (const key of BOOLEAN_KEYS) {
    if (typeof settings[key] !== 'boolean') {
      throw new SettingsError(`${source}: ${key} must be true or false`);
    }
  }
  for (const key of NUMBER_KEYS) {
    if (!Number.isFinite(settings[key]) || settings[key] < 0) {
      throw new SettingsError(`${source}: ${key} must be a positive number`);
    }
  }
  const quiet = settings.quiet_time;
  if (typeof quiet.enabled !== 'boolean') {
    throw new SettingsError(
      `${source}: quiet_time.enabled must be true or false`
    );
  }
  for (const key of ['start', 'end']) {
    if (parse_time(quiet[key]) === null) {
      throw new SettingsError(
        `${source}: quiet_time.${key} must be a time like "21:00", got ${JSON.stringify(quiet[key])}`
      );
    }
  }
  for (const key of ['card_command', 'preset']) {
    if (typeof quiet[key] !== 'string') {
      throw new SettingsError(
        `${source}: quiet_time.${key} must be text ("" for none)`
      );
    }
  }
  return settings;
};

// Find and read the settings file:
//  1. $JUKEBOX_SETTINGS, if set (must exist)
//  2. usersettings.json in the working directory
//  3. usersettings.json.example, so the program (and tests) run before it is configured
export const load_settings = ({
  file = process.env.JUKEBOX_SETTINGS,
  cwd = process.cwd(),
  log = console.log,
} = {}) => {
  let settings_file = file;
  if (!settings_file) {
    settings_file = path.join(cwd, 'usersettings.json');
    if (!fs.existsSync(settings_file)) {
      log(
        'usersettings.json not found, using usersettings.json.example. Copy it to usersettings.json to configure.'
      );
      settings_file = path.join(cwd, 'usersettings.json.example');
    }
  }

  let text;
  try {
    text = fs.readFileSync(settings_file, 'utf-8');
  } catch (err) {
    throw new SettingsError(
      `Could not read settings file ${settings_file}: ${err.message}`
    );
  }

  let raw;
  try {
    raw = JSON.parse(text);
  } catch (err) {
    throw new SettingsError(
      `${settings_file} is not valid JSON (${err.message}). Check for a missing comma or quote.`
    );
  }
  return validate_settings(raw, settings_file);
};
