import nfcCard from 'nfccard-tool';
import process_sonos_command from './process_sonos_command.js';
import { CancelledError, is_abort } from './sonos_api.js';

// Read the text and URI records from the NDEF message on a card
export const read_card_texts = async (reader) => {
  /**
   *  1 - READ HEADER
   *  Read from block 0 to block 4 (20 bytes length) in order to parse tag information
   *  Block 4 is the first data block -- should have the TLV info
   */
  const cardHeader = await reader.read(0, 20);
  nfcCard.parseInfo(cardHeader);

  /**
   *  2 - Read the NDEF message and parse it if it's supposed there is one
   *  The NDEF message must begin in block 4 -- no locked bits, etc.
   *  Make sure cards are initialized before writing.
   */
  if (!(
    nfcCard.isFormatedAsNDEF() &&
    nfcCard.hasReadPermissions() &&
    nfcCard.hasNDEFMessage()
  )) {
    return null;
  }

  const NDEFRawMessage = await reader.read(
    4,
    nfcCard.getNDEFMessageLengthToRead()
  );
  const NDEFMessage = nfcCard.parseNDEF(NDEFRawMessage);

  const texts = [];
  for (const record of NDEFMessage) {
    if (record.type == 'uri') texts.push(record.uri);
    else if (record.type == 'text') texts.push(record.text);
  }
  return texts;
};

/**
 * Listen for readers and cards. The newest card always wins: putting a card on the reader cancels
 * whatever an earlier card was still doing and plays the new one straight away.
 *
 * options:
 *   debounce_ms  ignore the same card read again within this time (it wobbled on the reader)
 *   on_status    called with { readers, last_card, last_error } whenever they change
 */
const sonos_nfc = (nfc, { debounce_ms = 3000, on_status = () => {} } = {}) => {
  console.log(
    'Control your Sonos with NFC cards. Searching for PCSC-compatible NFC reader devices...'
  );

  const readers = new Set();
  const status = { readers: 0, last_card: null, last_error: null };
  const report = (changes) => {
    Object.assign(status, changes, { readers: readers.size });
    on_status({ ...status });
  };

  let current = null; // AbortController of the card being processed
  let last = { uid: null, at: 0 };

  const handle_card = async (reader, card) => {
    const now = Date.now();
    if (card.uid && card.uid === last.uid && now - last.at < debounce_ms) {
      console.log(`Ignoring repeat read of card ${card.uid}`);
      return;
    }
    last = { uid: card.uid, at: now };
    const controller = new AbortController();

    try {
      const texts = await read_card_texts(reader);
      if (!texts) {
        console.log(
          'Could not parse anything from this tag: \n The tag is either empty, locked, has a wrong NDEF format or is unreadable.'
        );
        return;
      }
      // Only now that this card has been read (a blank card shouldn't stop the music being set
      // up), cancel whatever the previous card is still doing
      current?.abort(new CancelledError('Superseded by a newer card'));
      current = controller;
      report({ last_card: { uid: card.uid, at: new Date(now).toISOString() } });
      for (const text of texts) {
        console.log('Read from NFC tag with message: ', text);
        await process_sonos_command(text, { signal: controller.signal });
      }
    } catch (err) {
      if (is_abort(err) || controller.signal.aborted) {
        console.log('Stopped processing the previous card: a new card arrived');
        return;
      }
      console.error(err.toString());
      report({
        last_error: { message: err.toString(), at: new Date().toISOString() },
      });
      // Let the same card be retried straight away after a failure
      if (last.uid === card.uid) last = { uid: null, at: 0 };
    } finally {
      if (current === controller) current = null;
    }
  };

  nfc.on('reader', (reader) => {
    const name = reader.reader.name;
    console.log(`${name} device attached`);
    readers.add(reader);
    report({});

    reader.on('card', async (card) => {
      // card is object containing following data
      // String standard: TAG_ISO_14443_3 (standard nfc tags like MIFARE Ultralight) or TAG_ISO_14443_4 (Android HCE and others)
      // String type: same as standard
      // Buffer atr
      console.log(`${name} detected ${card.type} with UID ${card.uid}`);
      await handle_card(reader, card);
    });

    reader.on('card.off', (card) => {
      console.log(`${name}: ${card.type} with UID ${card.uid} removed`);
    });

    reader.on('error', (err) => {
      console.log(`${name} an error occurred`, err);
    });

    reader.on('end', () => {
      console.log(`${name} device removed`);
      readers.delete(reader);
      report({});
    });
  });

  nfc.on('error', (err) => {
    console.log('an NFC error occurred', err);
    report({
      last_error: { message: String(err), at: new Date().toISOString() },
    });
  });
};

export default sonos_nfc;
