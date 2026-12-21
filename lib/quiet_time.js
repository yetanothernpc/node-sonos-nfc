import fs from 'fs';
import path from 'path';

// Quiet time: a nightly window (e.g. 21:00 to 07:30) when any card plays one fixed command
// (e.g. "Go to bed!") instead of its own music, and a preset (e.g. bedtime rain sounds) is
// started once as the window begins.

const TIME = /^([01]?\d|2[0-3]):([0-5]\d)$/;

export const parse_time = (text) => {
  const match = TIME.exec(String(text).trim());
  return match ? Number(match[1]) * 60 + Number(match[2]) : null;
};

const minutes_of = (date) => date.getHours() * 60 + date.getMinutes();

// Is `now` inside the window? The window may cross midnight. Start is included, end is not.
export const is_quiet_time = (quiet, now = new Date()) => {
  if (!quiet?.enabled) return false;
  const start = parse_time(quiet.start);
  const end = parse_time(quiet.end);
  const t = minutes_of(now);
  if (start === end) return false;
  return start < end ? t >= start && t < end : t >= start || t < end;
};

// A name for the window `now` is in: the local date it started on. Used to start the preset
// only once per night.
export const period_of = (quiet, now = new Date()) => {
  const start_day = new Date(now);
  if (
    parse_time(quiet.start) > parse_time(quiet.end) &&
    minutes_of(now) < parse_time(quiet.start)
  ) {
    start_day.setDate(start_day.getDate() - 1); // after midnight: it began yesterday
  }
  const pad = (n) => String(n).padStart(2, '0');
  return `${start_day.getFullYear()}-${pad(start_day.getMonth() + 1)}-${pad(start_day.getDate())}`;
};

const default_state_file = () =>
  process.env.JUKEBOX_STATE_DIR
    ? path.join(process.env.JUKEBOX_STATE_DIR, 'quiet-time')
    : null;

/**
 * Start the quiet-time preset once per night. Which night it last ran is kept in a file, so a
 * restart during quiet time (a nightly update, a reboot) doesn't start it again.
 *
 * run(command) sends a card command such as "command:preset/bedtime"; if it throws, it is tried
 * again at the next check. Returns a function that stops the checks.
 */
export const start_quiet_time_preset = (
  quiet,
  run,
  {
    state_file = default_state_file(),
    every_ms = 30 * 1000,
    now = () => new Date(),
  } = {}
) => {
  if (!quiet?.enabled || !quiet.preset) return () => {};

  let done = null;
  try {
    if (state_file) done = fs.readFileSync(state_file, 'utf-8').trim();
  } catch {
    // never run yet
  }

  let busy = false;
  const check = async () => {
    const time = now();
    if (busy || !is_quiet_time(quiet, time)) return;
    const period = period_of(quiet, time);
    if (period === done) return;
    busy = true;
    try {
      console.log(`Quiet time has started: playing preset ${quiet.preset}`);
      await run(`command:preset/${quiet.preset}`);
      done = period;
      if (state_file) {
        const tmp = `${state_file}.tmp`;
        fs.writeFileSync(tmp, `${period}\n`);
        fs.renameSync(tmp, state_file);
      }
    } catch (err) {
      console.error(
        `Could not start the quiet time preset, will retry: ${err}`
      );
    } finally {
      busy = false;
    }
  };

  check();
  const timer = setInterval(check, every_ms);
  timer.unref?.();
  return () => clearInterval(timer);
};
