import fs from 'fs';
import os from 'os';
import path from 'path';
import process_sonos_command, {
  configure,
  get_room,
  get_sonos_url,
} from '../process_sonos_command.js';
import { validate_settings } from '../settings.js';

describe('room cards', () => {
  let dir;
  beforeEach(() => {
    fetch.resetMocks();
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'jukebox-state-'));
    process.env.JUKEBOX_STATE_DIR = dir;
  });
  afterEach(() => {
    delete process.env.JUKEBOX_STATE_DIR;
    fs.rmSync(dir, { recursive: true, force: true });
  });

  const settings = (extra = {}) =>
    validate_settings({ sonos_room: 'Living Room', ...extra });

  test('Remembers the room across restarts', async () => {
    configure(settings());
    await process_sonos_command('room:Kids Room');
    expect(fs.readFileSync(path.join(dir, 'room'), 'utf-8')).toBe(
      'Kids Room\n'
    );

    // A restart: settings say Living Room, but the room card chose Kids Room
    configure(settings());
    expect(get_room()).toBe('Kids Room');
  });

  test('Encodes the room name in URLs', () => {
    configure(settings({ sonos_room: 'Ryan & Kim/Den' }));
    expect(get_sonos_url('play')).toBe(
      'http://127.0.0.1:5005/Ryan%20%26%20Kim%2FDen/play'
    );
  });

  test('Tells the display about the new room', async () => {
    configure(settings({ display_api: 'http://127.0.0.1:8080' }));
    fetch.mockResponse('OK');

    await process_sonos_command('room:Kitchen');

    expect(fetch).toHaveBeenCalledWith(
      'http://127.0.0.1:8080/set-room',
      expect.objectContaining({ method: 'POST' })
    );
    expect(String(fetch.mock.calls[0][1].body)).toBe('room=Kitchen');
  });
});
