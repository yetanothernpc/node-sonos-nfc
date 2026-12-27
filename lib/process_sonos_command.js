import fs from 'fs';
import os from 'os';
import path from 'path';
import { load_settings } from './settings.js';
import { sonos_get, read_body, sleep } from './sonos_api.js';

let settings = null;
let current_room = null;

// File the current room is kept in, so a room: card survives a restart and the buttons follow it
const room_file = () =>
  process.env.JUKEBOX_STATE_DIR
    ? path.join(process.env.JUKEBOX_STATE_DIR, 'room')
    : null;

const get_settings = () => {
  if (!settings) configure(load_settings());
  return settings;
};

// Use these settings (from load_settings) and restore the room a room: card last chose
export const configure = (new_settings) => {
  settings = new_settings;
  current_room = settings.sonos_room;
  const file = room_file();
  if (file && fs.existsSync(file)) {
    try {
      const saved = fs.readFileSync(file, 'utf-8').trim();
      if (saved) {
        current_room = saved;
        console.log(`Using room ${saved}, chosen earlier with a room card`);
      }
    } catch (err) {
      console.warn(`Could not read ${file}: ${err.message}`);
    }
  }
};

export const get_room = () => {
  get_settings();
  return current_room;
};

const set_room = async (room) => {
  current_room = room;
  console.log(`Sonos room changed to ${room}`);

  const file = room_file();
  if (file) {
    try {
      // Write then rename, so a power cut can't leave a half-written file
      fs.writeFileSync(`${file}.tmp`, room + '\n');
      fs.renameSync(`${file}.tmp`, file);
    } catch (err) {
      console.warn(`Could not save room to ${file}: ${err.message}`);
    }
  }

  const { display_api } = get_settings();
  if (display_api) {
    try {
      const res = await globalThis.fetch(`${display_api}/set-room`, {
        method: 'POST',
        body: new URLSearchParams({ room }),
        signal: AbortSignal.timeout(3000),
      });
      if (!res.ok) console.warn(`Display did not accept room: ${res.status}`);
    } catch (err) {
      console.warn(`Could not tell the display about the room: ${err.message}`);
    }
  }
};

export const get_sonos_url = (sonos_instruction, service_type) => {
  if (service_type == 'completeurl') {
    return sonos_instruction;
  }
  const { sonos_http_api } = get_settings();
  return (
    sonos_http_api +
    '/' +
    encodeURIComponent(get_room()) +
    '/' +
    sonos_instruction
  );
};

// This Pi's address on the home network: the first IPv4 address that isn't loopback
export const lan_address = (interfaces = os.networkInterfaces()) => {
  for (const addresses of Object.values(interfaces)) {
    for (const address of addresses || []) {
      if (address.family === 'IPv4' && !address.internal)
        return address.address;
    }
  }
  return null;
};

// A programme the card maker downloaded (a local: card), as Sonos knows it in its music
// library: the Jukebox share on this Pi (deploy/install.sh)
const local_library = (interfaces) => {
  let base = get_settings().local_library;
  if (!base) {
    const address = lan_address(interfaces);
    if (!address) throw new Error('No network address for the Jukebox share');
    base = `x-file-cifs://${address}/Jukebox`;
  }
  return base.replace(/\/+$/, '');
};

export const local_media_url = (file, interfaces) => {
  if (!/^[a-z0-9]{8,15}\.(m4a|mp3|mp4|aac)$/.test(file)) {
    throw new Error(`'${file}' isn't a downloaded programme`);
  }
  return `${local_library(interfaces)}/${file}`;
};

const media_dir = () =>
  path.join(process.env.JUKEBOX_STATE_DIR || '/var/lib/jukebox', 'media');

// The names the card maker gives an album's folder and files (cards/downloads.py safe_name)
const SAFE_NAME = /^[A-Za-z0-9][A-Za-z0-9 _,.'()-]*$/;
const EPISODE_NAME = /^\d{2,3} [A-Za-z0-9 _,.'-]*\.(m4a|mp3|mp4|aac)$/;

// A downloaded album (a local:<id>/ card): its episodes, in order, queued by the jukeboxqueue
// action this repo adds to sonos-http-api (deploy/sonos-http-api/jukeboxqueue.js)
export const local_album = (folder, interfaces, dir = media_dir()) => {
  if (!/^[a-z0-9]{8,15}$/.test(folder)) {
    throw new Error(`'${folder}' isn't a downloaded album`);
  }
  // the card maker names it "Show (id)", and its episodes "01 Episode.m4a" and so on
  const album = (() => {
    try {
      return fs
        .readdirSync(dir)
        .find((name) => name.endsWith(`(${folder})`) && SAFE_NAME.test(name));
    } catch (err) {
      throw new Error(`No downloads on this jukebox (${err.code})`);
    }
  })();
  if (!album) throw new Error(`The album ${folder} isn't on this jukebox`);
  const names = fs
    .readdirSync(path.join(dir, album))
    .filter((name) => EPISODE_NAME.test(name))
    .sort();
  if (!names.length) throw new Error(`The album ${folder} has no episodes`);
  return [
    'jukeboxqueue',
    encodeURIComponent(local_library(interfaces)),
    ...names.map((name) => encodeURIComponent(`${album}/${name}`)),
  ].join('/');
};

// [prefix, service type, builds the API instruction(s) from (text after prefix, whole text)]
const SERVICES = [
  ['apple:', 'applemusic', (rest) => 'applemusic/now/' + rest],
  ['applemusic:', 'applemusic', (rest) => 'applemusic/now/' + rest],
  ['bbcsounds:', 'bbcsounds', (rest) => 'bbcsounds/play/' + rest],
  ['http', 'completeurl', (rest, text) => text],
  ['spotify:', 'spotify', (rest, text) => 'spotify/now/' + text],
  ['tunein:', 'tunein', (rest) => 'tunein/play/' + rest],
  ['favorite:', 'favorite', (rest) => 'favorite/' + rest],
  ['amazonmusic:', 'amazonmusic', (rest) => 'amazonmusic/now/' + rest],
  ['playlist:', 'sonos_playlist', (rest) => 'playlist/' + rest],
  ['command:', 'command', (rest) => rest],
  [
    'local:',
    'local',
    (rest) =>
      rest.trim().endsWith('/')
        ? local_album(rest.trim().slice(0, -1))
        : [
            'setavtransporturi/' +
              encodeURIComponent(local_media_url(rest.trim())),
            'play',
          ],
  ],
];

// Turn the text on a card into a service type and API instruction
export const parse_card_text = (received_text) => {
  const lower = received_text.toLowerCase();
  if (lower.startsWith('room:')) {
    return { service_type: 'room', room: received_text.slice(5).trim() };
  }
  for (const [prefix, service_type, build] of SERVICES) {
    if (lower.startsWith(prefix)) {
      const rest = received_text.slice(prefix.length);
      return { service_type, sonos_instruction: build(rest, received_text) };
    }
  }
  return null;
};

// Process the text from a card. Pass `signal` to be able to cancel it part way, e.g. when a newer
// card is put on the reader; it then rejects with the signal's reason.
export default async function process_sonos_command(
  received_text,
  { signal } = {}
) {
  const { reset_repeat, reset_shuffle, reset_crossfade, request_timeout_ms } =
    get_settings();
  // Tags often carry stray whitespace or NUL padding
  const text = String(received_text)
    .replace(/\u0000/g, '')
    .trim();
  const parsed = parse_card_text(text);

  if (!parsed) {
    console.log(
      'Service type not recognised. Text should begin ' +
        "'spotify', 'tunein', 'favorite', 'amazonmusic', 'apple'/'applemusic', 'bbcsounds', 'local', 'command', 'http', 'playlist', or 'room'."
    );
    return;
  }

  if (parsed.service_type == 'room') {
    if (parsed.room) await set_room(parsed.room);
    return;
  }

  const { service_type, sonos_instruction } = parsed;
  const request = (url) =>
    sonos_get(url, { timeout_ms: request_timeout_ms, signal });

  console.log("Detected '%s' service request", service_type);
  if (service_type != 'command') {
    // Getting the speaker into a known state first. A failure here is logged but doesn't stop
    // the music from playing.
    const steps = [
      [reset_repeat, 'repeat/off', 'Resetting repeat'],
      [reset_shuffle, 'shuffle/off', 'Resetting shuffle'],
      [reset_crossfade, 'crossfade/off', 'Resetting crossfade'],
      [true, 'clearqueue', 'Clearing Sonos queue'],
    ];
    for (const [enabled, instruction, description] of steps) {
      if (!enabled) continue;
      console.log(description);
      try {
        const res = await request(get_sonos_url(instruction));
        if (!res.ok) {
          console.warn(
            `Unexpected response from ${instruction}: ${res.status}`
          );
        }
      } catch (err) {
        if (signal?.aborted) throw err;
        console.warn(`${description} failed: ${err.message}`);
      }
      await sleep(200, signal);
    }
  }

  for (const instruction of [].concat(sonos_instruction)) {
    const urltoget = get_sonos_url(instruction, service_type);

    // Perform the requested action on the sonos API
    console.log('Fetching URL via HTTP api: %s', urltoget);
    const res = await request(urltoget);

    if (!res.ok) {
      throw new Error(
        `Unexpected response while sending instruction: ${res.status}`
      );
    }

    console.log('Sonos API reports: ', await read_body(res));

    // Wait a bit before the next instruction, or the next record on the same card, so the API
    // has time to act on this one, e.g. to seek in a queue it has just made
    await sleep(200, signal);
  }
}
