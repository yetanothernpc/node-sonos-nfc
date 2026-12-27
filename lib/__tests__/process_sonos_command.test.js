import fs from 'fs';
import os from 'os';
import path from 'path';
import process_sonos_command, {
  get_sonos_url,
  lan_address,
  local_album,
  local_media_url,
} from '../process_sonos_command.js';
import jukeboxqueue from '../../deploy/sonos-http-api/jukeboxqueue.js';

describe('process_sonos_command', () => {
  beforeEach(() => {
    fetch.resetMocks();
  });

  const identifier = 'my-awesome-url';

  const commands = [
    {
      service: 'Apple Music format #1',
      input: `apple:${identifier}`,
      expected_url: get_sonos_url(`applemusic/now/${identifier}`, 'applemusic'),
    },
    {
      service: 'Apple Music format #2',
      input: `applemusic:${identifier}`,
      expected_url: get_sonos_url(`applemusic/now/${identifier}`, 'applemusic'),
    },
    {
      service: 'BBC Sounds',
      input: `bbcsounds:${identifier}`,
      expected_url: get_sonos_url(`bbcsounds/play/${identifier}`, 'bbcsounds'),
    },
    {
      service: 'Local Music Library',
      input: `http:${identifier}`,
      expected_url: get_sonos_url(`http:${identifier}`, 'completeurl'),
    },
    {
      service: 'Spotify',
      input: `spotify:${identifier}`,
      expected_url: get_sonos_url(
        `spotify/now/spotify:${identifier}`,
        'spotify'
      ),
    },
    {
      service: 'Amazon Music',
      input: `amazonmusic:${identifier}`,
      expected_url: get_sonos_url(
        `amazonmusic/now/${identifier}`,
        'amazonmusic'
      ),
    },
    {
      service: 'TuneIn',
      input: `tunein:${identifier}`,
      expected_url: get_sonos_url(`tunein/play/${identifier}`, 'tunein'),
    },
    {
      service: 'Favorite',
      input: `favorite:${identifier}`,
      expected_url: get_sonos_url(`favorite/${identifier}`, 'favorite'),
    },
    {
      service: 'Sonos Playlist',
      input: `playlist:${identifier}`,
      expected_url: get_sonos_url(`playlist/${identifier}`, 'sonos_playlist'),
    },
  ];

  test.each(commands)(
    'Processes $service URLs',
    async ({ input, expected_url }) => {
      fetch.mockResponse(() => {
        return Promise.resolve({
          ok: true,
          body: JSON.stringify({ message: 'Hello from the mock' }),
        });
      });

      await process_sonos_command(input);

      expect(fetch).toHaveBeenNthCalledWith(5, expected_url, expect.anything());
    }
  );

  test('Processes playback commands', async () => {
    fetch.mockResponse(() => {
      return Promise.resolve({
        ok: true,
        body: JSON.stringify({ message: 'Hello from the mock' }),
      });
    });

    await process_sonos_command(`command:${identifier}`);

    const expected_url = get_sonos_url(identifier, 'command');

    // This covers not resetting playback options when processing a command
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch).toHaveBeenCalledWith(expected_url, expect.anything());
  });

  test('Plays a downloaded programme from the Jukebox share', async () => {
    fetch.mockResponse(() =>
      Promise.resolve({ ok: true, body: JSON.stringify({ status: 'success' }) })
    );

    await process_sonos_command('local:m0012abc.m4a');

    const media = local_media_url('m0012abc.m4a');
    expect(media).toMatch(/^x-file-cifs:\/\/[\d.]+\/Jukebox\/m0012abc\.m4a$/);
    expect(fetch).toHaveBeenNthCalledWith(
      4,
      get_sonos_url('clearqueue'),
      expect.anything()
    );
    expect(fetch).toHaveBeenNthCalledWith(
      5,
      get_sonos_url('setavtransporturi/' + encodeURIComponent(media)),
      expect.anything()
    );
    expect(fetch).toHaveBeenNthCalledWith(
      6,
      get_sonos_url('play'),
      expect.anything()
    );
  });

  test("Won't fetch anything for a local: card that isn't a download", async () => {
    fetch.mockResponse(() => Promise.resolve({ ok: true, body: '{}' }));
    await expect(
      process_sonos_command('local:../../etc/passwd')
    ).rejects.toThrow("isn't a downloaded programme");
    expect(fetch).not.toHaveBeenCalled();
  });

  test('Queues a downloaded album, episodes in order', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'media-'));
    const album = path.join(dir, 'media', 'Story Time (p0pnv4mx)');
    fs.mkdirSync(path.join(dir, 'media', 'Other (p0zzzzzz)'), {
      recursive: true,
    });
    fs.mkdirSync(album, { recursive: true });
    for (const name of ['02 The Song.m4a', '01 The Panto.m4a', 'cover.jpg'])
      fs.writeFileSync(path.join(album, name), '');
    const saved = process.env.JUKEBOX_STATE_DIR;
    process.env.JUKEBOX_STATE_DIR = dir;
    fetch.mockResponse(() =>
      Promise.resolve({ ok: true, body: JSON.stringify({ status: 'success' }) })
    );
    try {
      await process_sonos_command('local:p0pnv4mx/');
    } finally {
      process.env.JUKEBOX_STATE_DIR = saved;
    }
    const library = local_media_url('m0012abc.m4a').replace(
      /\/m0012abc\.m4a$/,
      ''
    );
    expect(fetch).toHaveBeenNthCalledWith(
      5,
      get_sonos_url(
        [
          'jukeboxqueue',
          encodeURIComponent(library),
          encodeURIComponent('Story Time (p0pnv4mx)/01 The Panto.m4a'),
          encodeURIComponent('Story Time (p0pnv4mx)/02 The Song.m4a'),
        ].join('/')
      ),
      expect.anything()
    );
    expect(() => local_album('../etc', {}, dir)).toThrow(
      "isn't a downloaded album"
    );
    expect(() => local_album('p0yyyyyy', {}, path.join(dir, 'media'))).toThrow(
      "isn't on this jukebox"
    );
  });

  test('The jukeboxqueue action replaces the queue and plays it', async () => {
    let action;
    jukeboxqueue({ registerAction: (name, fn) => (action = fn) });
    const calls = [];
    const coordinator = {
      uuid: 'RINCON_1',
      clearQueue: async () => calls.push('clear'),
      addURIToQueue: async (uri) => calls.push('add ' + uri),
      setAVTransport: async (uri) => calls.push('transport ' + uri),
      play: async () => calls.push('play'),
    };
    const library = 'x-file-cifs://192.168.50.215/Jukebox';
    await action({ coordinator }, [
      encodeURIComponent(library),
      encodeURIComponent('Story Time (p0pnv4mx)/01 The Panto.m4a'),
      encodeURIComponent("Story Time (p0pnv4mx)/02 Pirate's Song.m4a"),
    ]);
    expect(calls).toEqual([
      'clear',
      `add ${library}/Story%20Time%20(p0pnv4mx)/01%20The%20Panto.m4a`,
      `add ${library}/Story%20Time%20(p0pnv4mx)/02%20Pirate's%20Song.m4a`,
      'transport x-rincon-queue:RINCON_1#0',
      'play',
    ]);
    await expect(
      action({ coordinator }, [
        encodeURIComponent(library),
        '..%2Fetc%2Fpasswd',
      ])
    ).rejects.toThrow('Not a downloaded album');
    await expect(
      action({ coordinator }, [
        encodeURIComponent(library),
        encodeURIComponent('Story (p0pnv4mx)/01 ...m4a'),
      ])
    ).rejects.toThrow('Not a downloaded album');
    await expect(
      action({ coordinator }, [encodeURIComponent('http://evil/x'), 'a'])
    ).rejects.toThrow('Not a music library share');
  });

  test("Finds this Pi's network address", () => {
    const interfaces = {
      lo: [{ family: 'IPv4', internal: true, address: '127.0.0.1' }],
      wlan0: [
        { family: 'IPv6', internal: false, address: 'fe80::1' },
        { family: 'IPv4', internal: false, address: '192.168.50.215' },
      ],
    };
    expect(lan_address(interfaces)).toBe('192.168.50.215');
    expect(local_media_url('m0012abc.m4a', interfaces)).toBe(
      'x-file-cifs://192.168.50.215/Jukebox/m0012abc.m4a'
    );
    expect(lan_address({ lo: interfaces.lo })).toBeNull();
  });

  test('Processes room change commands', async () => {
    const log = jest.spyOn(console, 'log');
    const sonos_room = 'Wine Cellar';

    await process_sonos_command(`room:${sonos_room}`);

    expect(log).toHaveBeenCalledWith(`Sonos room changed to ${sonos_room}`);
  });

  test('Ignores unknown services', async () => {
    const log = jest.spyOn(console, 'log');

    await process_sonos_command(`nonexistingservice:${identifier}`);

    const expected_url = get_sonos_url('command', identifier);

    expect(log).toHaveBeenCalledWith(
      expect.stringContaining('Service type not recognised')
    );
    expect(fetch).not.toHaveBeenCalled();
  });

  test('Playback options are reset when a new play request comes in', async () => {
    fetch.mockResponse(() => {
      return Promise.resolve({
        ok: true,
        body: JSON.stringify({ message: 'Hello from the mock' }),
      });
    });

    await process_sonos_command(`spotify:${identifier}`);

    const expected_url = get_sonos_url('spotify', identifier);

    expect(fetch).toHaveBeenNthCalledWith(
      1,
      get_sonos_url('repeat/off'),
      expect.anything()
    );
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      get_sonos_url('shuffle/off'),
      expect.anything()
    );
    expect(fetch).toHaveBeenNthCalledWith(
      3,
      get_sonos_url('crossfade/off'),
      expect.anything()
    );
    expect(fetch).toHaveBeenNthCalledWith(
      4,
      get_sonos_url('clearqueue'),
      expect.anything()
    );
  });

  test('Throws when request is unsuccessful', async () => {
    fetch.mockResponse(() => {
      return Promise.resolve({
        ok: false,
        status: 422,
        body: JSON.stringify({ error: 'Oh no' }),
      });
    });

    await expect(
      process_sonos_command(`command:${identifier}`)
    ).rejects.toEqual(
      new Error(`Unexpected response while sending instruction: 422`)
    );
  });

  test('Still plays when resetting playback options fails', async () => {
    fetch
      .mockRejectOnce(new Error('repeat broke'))
      .mockRejectOnce(new Error('repeat broke again'))
      .mockResponse(JSON.stringify({ status: 'success' }));

    await process_sonos_command(`spotify:${identifier}`);

    expect(fetch).toHaveBeenLastCalledWith(
      get_sonos_url(`spotify/now/spotify:${identifier}`, 'spotify'),
      expect.anything()
    );
  });

  test('Ignores whitespace and NUL padding on the card', async () => {
    fetch.mockResponse(JSON.stringify({ status: 'success' }));

    await process_sonos_command(`  command:play\u0000\n`);

    expect(fetch).toHaveBeenCalledWith(
      get_sonos_url('play', 'command'),
      expect.anything()
    );
  });

  test('Stops part way through when cancelled', async () => {
    const controller = new AbortController();
    fetch.mockResponse(() => {
      controller.abort(new Error('newer card'));
      return Promise.resolve(JSON.stringify({ status: 'success' }));
    });

    await expect(
      process_sonos_command(`spotify:${identifier}`, {
        signal: controller.signal,
      })
    ).rejects.toThrow('newer card');
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});
