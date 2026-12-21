import http from 'http';
import { read_card_texts } from './sonos_nfc.js';

/**
 * Write mode for the card maker (cards/cards_app.py).
 *
 * The card maker switches it on through a small web server that only listens on this Pi
 * (PUT /writer). While it is on, cards never play: every card put on the reader is reported to
 * the card maker, which answers with the link to write on it, if any. The jukebox then writes
 * it, reads it back the same way it reads a card to play it, and reports what it found.
 *
 * Write mode switches itself off when the card maker stops renewing it (ttl_s), so a card maker
 * that crashes or is stopped never leaves the jukebox unable to play.
 */

export class CardWriteError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

// --- NFC Forum Type 2 tags (NTAG213/215/216, MIFARE Ultralight) ---

const PAGE = 4;
const FIRST_DATA_PAGE = 4;

// What the first 5 pages (UID, lock bytes, capability container, first data page) say about a
// tag: whether it is set up for NDEF, can be written, and how much it holds
export const parse_header = (header) => {
  const cc = header.subarray(12, 16);
  return {
    formatted: cc[0] === 0xe1,
    writable: (cc[3] & 0x0f) === 0x00,
    capacity: cc[2] * 8,
  };
};

// An NDEF message holding one text record, wrapped in its TLV, ending with a terminator TLV and
// padded to whole pages. The jukebox reads text records (as cards from Vinyl Emulator have).
export const encode_text_tlv = (text, language = 'en') => {
  const lang = Buffer.from(language, 'ascii');
  const body = Buffer.from(text, 'utf8');
  const payload = Buffer.concat([Buffer.from([lang.length]), lang, body]);
  if (payload.length > 255) {
    throw new CardWriteError('too_long', 'That link is too long for one card');
  }
  // MB | ME | SR, TNF 1 (well known), type "T"
  const record = Buffer.concat([
    Buffer.from([0xd1, 0x01, payload.length, 0x54]),
    payload,
  ]);
  if (record.length >= 0xff) {
    throw new CardWriteError('too_long', 'That link is too long for one card');
  }
  const tlv = Buffer.concat([
    Buffer.from([0x03, record.length]),
    record,
    Buffer.from([0xfe]),
  ]);
  const padded = Buffer.alloc(Math.ceil(tlv.length / PAGE) * PAGE);
  tlv.copy(padded);
  return padded;
};

// What is on a card. A new card holds an empty message (TLV length 0), which the NDEF library
// can't parse: that, or anything else unreadable, counts as nothing on it, since it can't play.
export const card_details = async (reader) => {
  const raw = await reader.read(0, 20);
  const header = parse_header(raw);
  let texts = [];
  if (header.formatted && raw[16] === 0x03 && raw[17] !== 0x00) {
    try {
      texts = (await read_card_texts(reader)) || [];
    } catch (err) {
      console.log(`Card writing: couldn't read what is on the card (${err})`);
    }
  }
  return { ...header, texts };
};

// Write one text record to the card, the way the NFC Forum says: the message first with its
// length set to 0, then the length, so a card pulled away half way reads as empty rather than
// as nonsense
export const write_card_text = async (reader, text) => {
  const header = parse_header(await reader.read(0, 20));
  if (!header.formatted) {
    throw new CardWriteError(
      'not_ndef',
      "This card isn't set up for NFC links (it isn't NDEF formatted)"
    );
  }
  if (!header.writable) {
    throw new CardWriteError('locked', 'This card is locked');
  }
  const data = encode_text_tlv(text);
  if (data.length > header.capacity) {
    throw new CardWriteError('too_long', "That link doesn't fit on this card");
  }
  const first = Buffer.from(data);
  first[1] = 0x00;
  await reader.write(FIRST_DATA_PAGE, first);
  await reader.write(FIRST_DATA_PAGE, data.subarray(0, PAGE));
};

// --- write mode ---

const MAX_TTL_S = 300;

const local_callback = (value) => {
  try {
    const url = new URL(value);
    return (
      url.protocol === 'http:' &&
      ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)
    );
  } catch {
    return false;
  }
};

export const create_card_writer = ({
  clock = Date.now,
  post_timeout_ms = 3000,
} = {}) => {
  let callback = null;
  let until = 0;

  const active = () => {
    if (callback && clock() < until) return true;
    if (callback) {
      console.log(
        'Card writing: the card maker stopped asking, back to playing'
      );
      callback = null;
    }
    return false;
  };

  const post = async (event) => {
    const target = callback;
    if (!target) return null;
    try {
      const response = await fetch(target, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(event),
        signal: AbortSignal.timeout(post_timeout_ms),
      });
      if (!response.ok) {
        console.log(`Card writing: the card maker said ${response.status}`);
        return null;
      }
      return await response.json();
    } catch (err) {
      console.log(
        `Card writing: couldn't reach the card maker (${err.message})`
      );
      return null;
    }
  };

  // A card was put on the reader while write mode is on
  const handle = async (reader, card) => {
    let details;
    try {
      details = await card_details(reader);
    } catch (err) {
      await post({ event: 'tap', uid: card.uid, error: err.message });
      return;
    }
    const reply = await post({ event: 'tap', uid: card.uid, ...details });
    const text = reply?.write;
    if (typeof text !== 'string' || !text) return;

    console.log(`Card writing: writing ${text} to ${card.uid}`);
    try {
      await write_card_text(reader, text);
      const back = (await read_card_texts(reader)) || [];
      const ok = back.includes(text);
      if (!ok) console.log(`Card writing: read back ${JSON.stringify(back)}`);
      await post({ event: 'written', uid: card.uid, ok, texts: back });
    } catch (err) {
      console.log(`Card writing failed: ${err.message}`);
      await post({
        event: 'written',
        uid: card.uid,
        ok: false,
        code: err.code || 'failed',
        error: err.message,
      });
    }
  };

  const card_off = (card) => {
    if (active()) post({ event: 'off', uid: card.uid });
  };

  const start = ({ callback: url, ttl_s = 60 } = {}) => {
    if (!local_callback(url)) {
      throw new CardWriteError(
        'bad_callback',
        'callback must be an http:// address on this Pi'
      );
    }
    const ttl = Math.min(Math.max(Number(ttl_s) || 60, 5), MAX_TTL_S);
    if (!callback) console.log('Card writing: on (cards will not play)');
    callback = url;
    until = clock() + ttl * 1000;
  };

  const stop = () => {
    if (callback) console.log('Card writing: off, back to playing');
    callback = null;
  };

  const state = () => ({
    active: active(),
    seconds_left: active() ? Math.round((until - clock()) / 1000) : 0,
  });

  return { active, handle, card_off, start, stop, state };
};

// The web server the card maker talks to. Only listens on this Pi.
export const serve_card_writer = (writer, { port, host = '127.0.0.1' }) => {
  const reply = (res, status, body) => {
    res.writeHead(status, { 'content-type': 'application/json' });
    res.end(JSON.stringify(body));
  };

  const server = http.createServer((req, res) => {
    if (req.url !== '/writer') return reply(res, 404, { error: 'not found' });
    if (req.method === 'GET') return reply(res, 200, writer.state());
    if (req.method === 'DELETE') {
      writer.stop();
      return reply(res, 200, writer.state());
    }
    if (req.method !== 'PUT') return reply(res, 405, { error: 'use PUT' });

    let body = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => {
      body += chunk;
      if (body.length > 4096) req.destroy();
    });
    req.on('end', () => {
      try {
        writer.start(JSON.parse(body || '{}'));
        reply(res, 200, writer.state());
      } catch (err) {
        reply(res, 400, { error: err.message });
      }
    });
  });
  server.on('error', (err) => {
    // The jukebox still plays without it: only card writing is lost
    console.error(`Card writing unavailable (port ${port}): ${err.message}`);
  });
  server.listen(port, host);
  return server;
};
