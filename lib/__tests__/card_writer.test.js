import http from 'http';
import { jest } from '@jest/globals';
import nfcCard from 'nfccard-tool';
import {
  CardWriteError,
  card_details,
  create_card_writer,
  encode_text_tlv,
  parse_header,
  serve_card_writer,
  write_card_text,
} from '../card_writer.js';
import { read_card_texts } from '../sonos_nfc.js';
import process_sonos_command from '../process_sonos_command.js';
import sonos_nfc from '../sonos_nfc.js';
import EventEmitter from './event_emitter.js';

jest.mock('../process_sonos_command.js');

// The real NDEF library (nfccard-tool) can't load under Jest, so it is mocked here with a
// small reader of text records. A fixed example below pins the exact bytes, which were checked
// once against the real library in Node.
const install_ndef_reader = () => {
  let header;
  nfcCard.parseInfo.mockImplementation((raw) => {
    header = Buffer.from(raw);
  });
  nfcCard.isFormatedAsNDEF.mockImplementation(() => header[12] === 0xe1);
  nfcCard.hasReadPermissions.mockImplementation(() => true);
  nfcCard.hasNDEFMessage.mockImplementation(() => header[16] === 0x03);
  nfcCard.getNDEFMessageLengthToRead.mockImplementation(() => header[17] + 3);
  nfcCard.parseNDEF.mockImplementation((raw) => {
    if (raw[1] === 0 || raw[2] !== 0xd1 || raw[5] !== 0x54) throw new Error();
    const payload = raw.subarray(6, 6 + raw[4]);
    return [
      { type: 'text', text: payload.subarray(1 + payload[0]).toString('utf8') },
    ];
  });
};
beforeEach(install_ndef_reader);

// An NTAG213 in memory: 45 pages of 4 bytes, user memory from page 4
const ntag213 = ({
  cc = [0xe1, 0x10, 0x12, 0x00],
  data = [0x03, 0x00, 0xfe],
} = {}) => {
  const memory = Buffer.alloc(45 * 4);
  Buffer.from([0x04, 0x3a, 0x98, 0xca]).copy(memory, 0);
  Buffer.from(cc).copy(memory, 12);
  Buffer.from(data).copy(memory, 16);
  const writes = [];
  return {
    memory,
    writes,
    reader: { name: 'Fake reader' },
    read: async (page, length) =>
      Buffer.from(memory.subarray(page * 4, page * 4 + length)),
    write: async (page, data) => {
      if (data.length % 4) throw new Error('whole pages only');
      writes.push({ page, data: Buffer.from(data) });
      data.copy(memory, page * 4);
    },
  };
};

const LINK = 'spotify:album:4aawyAB9vmqN3uQ7FjRGTy';

describe('writing cards', () => {
  test('a new card reads as blank, writable, with room for 144 bytes', async () => {
    const tag = ntag213();
    expect(parse_header(await tag.read(0, 20))).toEqual({
      formatted: true,
      writable: true,
      capacity: 144,
    });
    expect((await card_details(tag)).texts).toEqual([]);
  });

  test('what is written reads back the way the jukebox reads cards', async () => {
    const tag = ntag213();
    await write_card_text(tag, LINK);
    expect(await read_card_texts(tag)).toEqual([LINK]);
    expect((await card_details(tag)).texts).toEqual([LINK]);
  });

  test('writes exactly the bytes the real NDEF library reads', () => {
    expect(encode_text_tlv(LINK).toString('hex')).toBe(
      '032bd101275402656e73706f746966793a616c62756d3a3461617779414239766d714e33755137466a52475479fe0000'
    );
  });

  test('the length is set last, so a card pulled away early reads as empty', async () => {
    const tag = ntag213();
    await write_card_text(tag, LINK);
    expect(tag.writes[0].data[1]).toBe(0);
    expect(tag.writes.at(-1)).toEqual({
      page: 4,
      data: encode_text_tlv(LINK).subarray(0, 4),
    });
  });

  test('a card can be written again with a shorter link', async () => {
    const tag = ntag213();
    await write_card_text(tag, LINK);
    await write_card_text(tag, 'spotify:track:1');
    expect(await read_card_texts(tag)).toEqual(['spotify:track:1']);
  });

  test('locked, unformatted and too-small cards are refused', async () => {
    await expect(
      write_card_text(ntag213({ cc: [0xe1, 0x10, 0x12, 0x0f] }), LINK)
    ).rejects.toMatchObject({ code: 'locked' });
    await expect(
      write_card_text(ntag213({ cc: [0, 0, 0, 0] }), LINK)
    ).rejects.toMatchObject({ code: 'not_ndef' });
    await expect(
      write_card_text(ntag213({ cc: [0xe1, 0x10, 0x02, 0x00] }), LINK)
    ).rejects.toMatchObject({ code: 'too_long' });
    expect(() => encode_text_tlv('x'.repeat(300))).toThrow(CardWriteError);
  });

  test('a card with unreadable data counts as having nothing on it', async () => {
    const tag = ntag213({ data: [0x03, 0x05, 0x99, 0x99, 0x99, 0x99, 0x99] });
    expect((await card_details(tag)).texts).toEqual([]);
  });
});

describe('write mode', () => {
  let now;
  let replies;
  const clock = () => now;

  beforeEach(() => {
    now = 1_000_000;
    replies = [];
    global.fetch = jest.fn(async (url, { body }) => ({
      ok: true,
      json: async () => {
        const event = JSON.parse(body);
        replies.push(event);
        return event.event === 'tap' && !event.texts?.length
          ? { write: LINK }
          : {};
      },
    }));
  });

  const real_fetch = global.fetch;
  afterEach(() => {
    global.fetch = real_fetch;
  });

  test('is off until the card maker switches it on, and off again when it stops asking', () => {
    const writer = create_card_writer({ clock });
    expect(writer.active()).toBe(false);
    writer.start({
      callback: 'http://127.0.0.1:8090/api/writer/event',
      ttl_s: 30,
    });
    expect(writer.active()).toBe(true);
    now += 31_000;
    expect(writer.active()).toBe(false);
  });

  test('only takes a callback on this Pi', () => {
    const writer = create_card_writer({ clock });
    for (const callback of [
      'http://192.168.1.5/x',
      'file:///etc/passwd',
      'nonsense',
    ]) {
      expect(() => writer.start({ callback })).toThrow(CardWriteError);
    }
    expect(writer.active()).toBe(false);
  });

  test('a blank card is reported, written, read back and reported again', async () => {
    const writer = create_card_writer({ clock });
    writer.start({ callback: 'http://127.0.0.1:8090/api/writer/event' });
    const tag = ntag213();
    await writer.handle(tag, { uid: '043a98' });
    expect(replies.map((r) => r.event)).toEqual(['tap', 'written']);
    expect(replies[0]).toMatchObject({
      uid: '043a98',
      texts: [],
      writable: true,
    });
    expect(replies[1]).toEqual({
      event: 'written',
      uid: '043a98',
      ok: true,
      texts: [LINK],
    });
    expect(await read_card_texts(tag)).toEqual([LINK]);
  });

  test('nothing is written unless the card maker asks', async () => {
    const writer = create_card_writer({ clock });
    writer.start({ callback: 'http://127.0.0.1:8090/api/writer/event' });
    const tag = ntag213();
    await write_card_text(tag, 'spotify:track:old');
    tag.writes.length = 0;
    await writer.handle(tag, { uid: '043a98' });
    expect(replies).toHaveLength(1);
    expect(replies[0].texts).toEqual(['spotify:track:old']);
    expect(tag.writes).toEqual([]);
  });

  test('a failed write is reported with its reason', async () => {
    const writer = create_card_writer({ clock });
    writer.start({ callback: 'http://127.0.0.1:8090/api/writer/event' });
    await writer.handle(ntag213({ cc: [0xe1, 0x10, 0x12, 0x0f] }), {
      uid: 'x',
    });
    expect(replies[1]).toMatchObject({
      event: 'written',
      ok: false,
      code: 'locked',
    });
  });

  test('a card maker that is down writes nothing', async () => {
    global.fetch = jest.fn(async () => {
      throw new Error('connection refused');
    });
    const writer = create_card_writer({ clock });
    writer.start({ callback: 'http://127.0.0.1:8090/api/writer/event' });
    const tag = ntag213();
    await writer.handle(tag, { uid: 'x' });
    expect(tag.writes).toEqual([]);
  });

  test('taking a card off is reported', () => {
    const writer = create_card_writer({ clock });
    writer.card_off({ uid: 'x' });
    expect(global.fetch).not.toHaveBeenCalled();
    writer.start({ callback: 'http://127.0.0.1:8090/api/writer/event' });
    writer.card_off({ uid: 'x' });
    expect(JSON.parse(global.fetch.mock.calls[0][1].body)).toEqual({
      event: 'off',
      uid: 'x',
    });
  });

  test('while it is on, cards go to the writer and never play', async () => {
    const writer = create_card_writer({ clock });
    writer.start({ callback: 'http://127.0.0.1:8090/api/writer/event' });
    const nfc = new EventEmitter();
    const tag = new EventEmitter(ntag213());
    sonos_nfc(nfc, { writer });
    await nfc.emit('reader', tag);
    await tag.emit('card', { uid: '043a98' });
    await tag.emit('card', { uid: '043a98' }); // straight back on to test: no debounce
    expect(process_sonos_command).not.toHaveBeenCalled();
    expect(replies.filter((r) => r.event === 'tap')).toHaveLength(2);
  });
});

describe('the card maker’s web server', () => {
  let server;
  let port;
  const writer = create_card_writer();

  beforeAll(async () => {
    server = serve_card_writer(writer, { port: 0 });
    await new Promise((resolve) => server.once('listening', resolve));
    port = server.address().port;
  });

  afterAll(() => server.close());

  // fetch is mocked for every test (setup_tests.js), so talk to the server with http
  const call = (method, body) =>
    new Promise((resolve, reject) => {
      const req = http.request(
        { host: '127.0.0.1', port, path: '/writer', method },
        (res) => {
          let text = '';
          res.on('data', (chunk) => (text += chunk));
          res.on('end', () =>
            resolve({ status: res.statusCode, body: JSON.parse(text) })
          );
        }
      );
      req.on('error', reject);
      req.end(body && JSON.stringify(body));
    });

  test('switches write mode on and off', async () => {
    expect((await call('GET')).body.active).toBe(false);
    const on = await call('PUT', {
      callback: 'http://127.0.0.1:8090/api/writer/event',
      ttl_s: 60,
    });
    expect(on).toMatchObject({ status: 200, body: { active: true } });
    expect((await call('DELETE')).body.active).toBe(false);
  });

  test('says what was wrong', async () => {
    const bad = await call('PUT', { callback: 'http://example.com/' });
    expect(bad.status).toBe(400);
    expect(bad.body.error).toMatch(/this Pi/);
    expect((await call('POST')).status).toBe(405);
  });
});
