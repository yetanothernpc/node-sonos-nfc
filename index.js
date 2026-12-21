import { NFC } from 'nfc-pcsc';
import sonos_nfc from './lib/sonos_nfc.js';
import { create_card_writer, serve_card_writer } from './lib/card_writer.js';
import process_sonos_command, {
  configure,
  get_room,
} from './lib/process_sonos_command.js';
import { start_quiet_time_preset } from './lib/quiet_time.js';
import { load_settings, SettingsError } from './lib/settings.js';
import { start_watchdog, status_writer } from './lib/systemd.js';

let settings;
try {
  settings = load_settings();
} catch (err) {
  if (!(err instanceof SettingsError)) throw err;
  console.error(`Settings problem: ${err.message}`);
  process.exit(78); // EX_CONFIG: systemd won't restart-loop on this (RestartPreventExitStatus)
}
configure(settings);
console.log(`Playing in room ${get_room()} via ${settings.sonos_http_api}`);

// Anything unexpected: log it and exit, and let systemd start a fresh copy rather than limping on
// in an unknown state
const die = (what) => (err) => {
  console.error(`${what}:`, err);
  process.exit(1);
};
process.on('uncaughtException', die('Uncaught exception'));
process.on('unhandledRejection', die('Unhandled promise rejection'));
for (const signal of ['SIGTERM', 'SIGINT']) {
  process.on(signal, () => {
    console.log(`Received ${signal}, exiting`);
    process.exit(0);
  });
}

// nfc-pcsc silently drops some errors (e.g. failing to connect to a card) and only reports them
// through its logger, so print its errors and warnings
const logger = {
  log() {},
  debug() {},
  info() {},
  warn: console.warn,
  error: console.error,
};

const write_status = status_writer();
write_status({ readers: 0, last_card: null, last_error: null });
start_watchdog();

let nfc;
try {
  nfc = new NFC(logger);
} catch (err) {
  console.error(`Could not connect to the card reader service: ${err.message}`);
  if (/access denied/i.test(err.message)) {
    console.error(
      'pcscd refused access. On Debian Trixie and later, install the polkit rule from the README ' +
        '(sudo deploy/install.sh does this) and make sure this user is in the plugdev group.'
    );
  }
  process.exit(1);
}

// An error from the NFC object itself usually means the connection to pcscd was lost, which
// nfc-pcsc does not recover from. Restart cleanly instead.
nfc.on('error', () => {
  console.error('Lost the connection to the card reader service, restarting');
  setTimeout(() => process.exit(1), 1000);
});

// Show the screen's "card read" or "card failed" picture. Best effort: the music matters more.
const notify_display = (kind) => {
  if (!settings.display_api) return;
  fetch(`${settings.display_api}/${kind}`, {
    signal: AbortSignal.timeout(2000),
  }).catch((err) =>
    console.log(`Display didn't take the ${kind} screen: ${err.message}`)
  );
};

// Card writing, switched on by the card maker web app
const writer = create_card_writer();
if (settings.card_writer_port) {
  serve_card_writer(writer, { port: settings.card_writer_port });
}

sonos_nfc(nfc, {
  debounce_ms: settings.card_debounce_ms,
  on_status: write_status,
  quiet_time: settings.quiet_time,
  reader_beep: settings.reader_beep,
  notify_display,
  writer,
});
start_quiet_time_preset(settings.quiet_time, (command) =>
  process_sonos_command(command)
);
