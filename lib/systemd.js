import { execFile } from 'child_process';
import fs from 'fs';
import path from 'path';

// Tell systemd we are alive. Node can't send to systemd's notify socket directly, so this uses
// the systemd-notify tool (the unit needs NotifyAccess=all).
const notify = (message) => {
  execFile('systemd-notify', [`--pid=${process.pid}`, message], (err) => {
    if (err) console.warn(`systemd-notify failed: ${err.message}`);
  });
};

// When run with WatchdogSec=, ping systemd at half that interval. If the event loop ever locks
// up, the pings stop and systemd restarts the program.
export const start_watchdog = () => {
  const usec = Number(process.env.WATCHDOG_USEC);
  if (!process.env.NOTIFY_SOCKET || !usec) return;
  const interval_ms = Math.max(1000, usec / 1000 / 2);
  notify('WATCHDOG=1');
  setInterval(() => notify('WATCHDOG=1'), interval_ms).unref();
};

// Keep a small JSON status file in $JUKEBOX_RUNTIME_DIR (a RAM disk under systemd) for the
// health check. It is only written when something changes.
export const status_writer = () => {
  const dir = process.env.JUKEBOX_RUNTIME_DIR;
  if (!dir) return () => {};
  const file = path.join(dir, 'nfc-status.json');
  let readers_since = new Date().toISOString();
  let last_readers = null;
  return (status) => {
    if (status.readers !== last_readers) {
      readers_since = new Date().toISOString();
      last_readers = status.readers;
    }
    try {
      fs.writeFileSync(
        `${file}.tmp`,
        JSON.stringify({ pid: process.pid, ...status, readers_since })
      );
      fs.renameSync(`${file}.tmp`, file);
    } catch (err) {
      console.warn(`Could not write ${file}: ${err.message}`);
    }
  };
};
