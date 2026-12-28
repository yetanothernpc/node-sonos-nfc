# Raspberry Pi jukebox

A complete, unattended jukebox on a Raspberry Pi:

- **NFC cards** choose what plays (this program)
- **Album art** on a Pimoroni HyperPixel 4.0 Square ([music-screen-api](https://github.com/hankhank10/music-screen-api)), drawn straight to the screen with no desktop, and dark whenever nothing's happening
- **Buttons** skip back and forward, and a **rotary encoder** sets the volume and plays/pauses when pressed, all over I2C on the HyperPixel's breakout header
- the [Sonos HTTP API](https://github.com/jishi/node-sonos-http-api) ties it all to your speakers

Each part runs as a systemd service that restarts itself, a health check fixes the problems a
restart can't, and the software updates itself nightly, rolling back if an update breaks
anything.

## Hardware

- Raspberry Pi 3, 3 A+, 4 or Zero 2 W running Raspberry Pi OS (Bookworm or Trixie; Lite is fine and uses less memory)
- HyperPixel 4.0 Square, set up as Pimoroni describe
- A PC/SC NFC reader such as the ACR122U
- Buttons, either of:
  - SparkFun Qwiic Button (give the second one a different I2C address, e.g. `0x5B`, with SparkFun's example sketch or library)
  - a button on any seesaw board, e.g. the Adafruit LED Arcade Button 1x4 STEMMA QT
- Adafruit I2C STEMMA QT Rotary Encoder (seesaw, address `0x36`)

Daisy-chain the I2C boards into the HyperPixel's I2C breakout. Its bus number differs between Pi
models and OS images (people report 3, 11, 22 and others). The controls find it automatically;
`i2cdetect -l` lists the buses and `sudo i2cdetect -y N` shows what's on bus N.

Don't enable the Pi's main I2C interface (`raspi-config` → I2C): the HyperPixel uses those pins
for the display.

## Install

```bash
sudo apt install -y git
git clone https://github.com/yetanothernpc/node-sonos-nfc.git ~/node-sonos-nfc
cd ~/node-sonos-nfc
sudo deploy/install.sh
sudo reboot
```

The installer asks for your Sonos room, then sets up everything: system packages, Node.js, the
card reader (driver blacklist, polkit rule for Trixie), the controls, music-screen-api, the
services, and the timers. It is safe to run again, so running it again is also how to repair an
install or apply a change to `jukebox.env`.

### Moving from a hand-built setup

Stop whatever started the old pieces, or they will fight the new services for the card reader,
port 5005 and the screen:

- pm2: `pm2 delete all && pm2 save`, then `pm2 unstartup` (and run the command it prints)
- a desktop autostart line for `go_sonos_highres.py` (`/etc/xdg/lxsession/LXDE-pi/autostart`,
  `~/.config/autostart`, or labwc's `~/.config/labwc/autostart`)
- your own button/encoder script (cron `@reboot`, `rc.local`, a systemd service)

If you copy an old `sonos_settings.py` across, its `log_file` is ignored: music-screen-api's own
log file has no size limit, so the display logs only to the journal, which is capped at 64 MB.

Your existing `settings.json` for the Sonos HTTP API is moved to `sonos-http-api.settings.json`
in this folder, where updates can't delete it. An existing `~/music-screen-api` and its
`sonos_settings.py` are kept as they are.

## Configure

| File                                   | What's in it                                                                                                                              |
| -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `usersettings.json`                    | Room, Sonos HTTP API address, card behaviour and the controls (below)                                                                     |
| `jukebox.env`                          | What the installer sets up: display mode, controls on/off, auto-update, … (see `deploy/jukebox.env.example`)                              |
| `presets/`                             | Sonos HTTP API presets (e.g. `bedtime.json`). Kept here, not in `node_modules`, so updates don't delete them                              |
| `sonos-http-api.settings.json`         | Sonos HTTP API settings, e.g. Spotify/Apple Music credentials. Keep `"webhook": "http://localhost:8080/"` so the screen updates instantly |
| `~/music-screen-api/sonos_settings.py` | Display settings. `room_name_for_highres` is set to your room on install                                                                  |

After editing, restart what you changed, e.g. `sudo systemctl restart jukebox-controls`.

### usersettings.json

```json
{
  "sonos_http_api": "http://127.0.0.1:5005",
  "sonos_room": "Living Room",
  "reset_repeat": true,
  "reset_shuffle": true,
  "reset_crossfade": true,
  "display_api": "http://127.0.0.1:8080",
  "display": {
    "idle_timeout_s": 300,
    "rotate": 0
  },
  "controls": {
    "i2c_bus": "auto",
    "encoder": {
      "address": "0x36",
      "volume_step": 2,
      "invert": false,
      "press_action": "playpause"
    },
    "buttons": [
      { "type": "sparkfun", "address": "0x6F", "action": "previous" },
      { "type": "sparkfun", "address": "0x5B", "action": "next" }
    ],
    "max_volume": 100,
    "reboot_hold_s": 6
  }
}
```

- `display_api`: when set, a `room:` card also switches the room the screen shows. A `room:`
  card's choice is remembered across restarts, and the buttons follow it too. The card maker
  also uses it to show its pictures while writing cards.
- `card_writer_port` (default 8091): where the card maker switches the card reader into
  writing mode. It only listens on the Pi itself. 0 turns card writing off.
- `display`: the album-art screen (kiosk mode)
  - `idle_timeout_s` (default 300): the screen goes dark when the same track has played this
    long with nothing changing; 0 keeps it on. It also goes dark whenever playback is paused or
    stopped. It comes back, with the right art, on any change you'd notice: playing again, a new
    track or art, the track restarting or being seeked, or a change of volume, shuffle, repeat or
    crossfade.
  - `rotate` (0, 90, 180 or 270): turn the picture clockwise if it's the wrong way up
  - `font`: a font file or name for the track names (default: `use_font_family` from
    `sonos_settings.py`, else DejaVu Sans Mono)
  - `backlight`: `auto` (default), `sysfs`, `gpio` or `none`. Auto uses the kernel's backlight
    control if the HyperPixel has one, else GPIO 19 as music-screen-api does
  - `framebuffer` (default `/dev/fb0`)
  - Everything else (details view, overlay text, Spotify codes, …) is set in `sonos_settings.py`
- `card_debounce_ms` (default 3000): the same card read again within this time is ignored (it
  wobbled on the reader). A _different_ card always plays straight away, cancelling whatever the
  previous card was still setting up.
- `request_timeout_ms` (default 8000): how long to wait for the Sonos HTTP API.
- `reader_beep` (default true): false turns off the card reader's beep (ACR122U and similar)
  from the first card after the reader is plugged in. That first card still beeps.
- `quiet_time`: a nightly window, e.g. for a child's bedtime:

  ```json
  "quiet_time": {
    "enabled": true,
    "start": "21:00",
    "end": "07:30",
    "card_command": "command:say/Go to bed!",
    "preset": "bedtime"
  }
  ```

  - `card_command`: during the window any card plays this instead of its own music. Leave it
    `""` to let cards play as normal.
  - `preset`: a Sonos HTTP API preset (a file in `presets/`, e.g. `presets/bedtime.json`)
    started once as the window begins. Leave it `""` for none. It runs once a night: a restart
    or reboot during quiet time (including the nightly update) doesn't start it again. If the
    jukebox is switched on during quiet time it starts then.
  - Times use the Pi's time zone: check it with `timedatectl` (set it with
    `sudo raspi-config`, Localisation Options).
  - The older `quietTime…` and `cardReaderBeepDisabled` settings from the prototype still work.

- Card screens: when a card is read the screen shows a "Thinking…" picture until the new music's
  art arrives (10 s at most); when a card can't be read or Sonos refuses it, an error picture
  for 5 s. They're `display/images/splash.jpg` and `error.jpg`; to use your own, set
  `"splash_image"` or `"error_image"` (a file path) in the `display` section. Needs
  `display_api` set.

Controls:

- `i2c_bus`: `"auto"`, or the number `N` of `/dev/i2c-N`
- `encoder`: `volume_step` is the change per click; set `invert` if clockwise turns it down;
  `press_action` is any action below. `"enabled": false` if you have no encoder.
- `button_debounce_ms` (default 20) and `button_confirm_ms` (default 20): a SparkFun button
  press is re-read this long after it's seen and only acts if it's still there, so a glitch on
  the wires can't skip a track.
- `button_sensitivity` (default `normal`): `low` if the buttons still fire on their own, which
  loose or long I2C wiring can cause. A press then only counts if the button still reads as
  held down 50 ms later (or `button_confirm_ms`, if longer), and the button's own "has been
  clicked" latch, which a burst of noise can set, is ignored. A very quick tap may be missed.
  The card maker's Jukebox tab has it as "Ignore very quick taps". The log
  (`journalctl -u jukebox-controls`) shows each press and what the button read, and how many
  presses it ignored because they weren't there a moment later.
- `buttons`: `type` is `sparkfun` or `seesaw`. A seesaw button also needs `pin` (and optionally
  `led_pin`), e.g. `{ "type": "seesaw", "address": "0x3A", "pin": 18, "led_pin": 12, "action": "next" }`
- Actions: `next`, `previous`, `playpause`, `play`, `pause`, `mute`, `volume_up`,
  `volume_down`, or any Sonos HTTP API instruction such as `favorite/Bedtime`
- `max_volume`: the knob won't turn the volume above this
- `reboot_hold_s` (default 6): hold the previous and next buttons together this long to restart
  the Pi; their LEDs blink while you hold, and letting go cancels. 0 turns it off.
  `reboot_buttons` (default `["previous", "next"]`) picks the buttons by their action.
- `led_idle`, `led_flash` (0-255): SparkFun button LED brightness when idle and when pressed.
  `"leds": false` keeps the button LEDs off all the time, including the warning blink while
  you hold buttons to restart the Pi (the restart still works). The boards' power LEDs are
  wired straight to the power, so software can't switch them: see
  [Turning off the power LEDs](#turning-off-the-power-leds).
- `poll_interval_ms` (40) and `active_poll_interval_ms` (10): how often the devices are read,
  idle and just after use

### Turning off the power LEDs

The small LED on each board that lights whenever it has power isn't connected to anything
software can reach. To turn one off for good:

- **Adafruit rotary encoder:** cut the trace between the two pads of the jumper marked **LED**
  on the back with a craft knife. A blob of solder across the pads turns it back on.
- **SparkFun Qwiic Button:** look on the back for a jumper marked **LED** or **PWR**; if there
  is one, cut it the same way.
- **No jumper, or you'd rather not cut:** cover the LED with a dab of black nail varnish or a
  small piece of black electrical tape.

## Day to day

The easiest way to see how the jukebox is doing, or to change its everyday settings, is the
**Jukebox** tab of the card maker (`http://buttons.local:8090`, on your phone):

- **How it's doing:** Sonos and your room, the card reader and the last card read, the
  buttons, the screen, the software version and nightly update, and the Pi's temperature,
  power supply, memory, SD card and Wi-Fi. Anything that needs a look is listed at the top.
  Under **Services**, each part has a Restart button; there's also **Restart the Pi**.
- **Settings:** quiet time (the hours, what a card does then, and the preset to start), the
  reader's beep, the button lights, the knob's direction and step, the restart hold, and how
  long until the screen goes dark. Saving writes `usersettings.json` (keeping the last version
  as `usersettings.json.bak`) and restarts only the parts that use what changed; music on
  Sonos carries on. Everything else in the file is left as it is.

The card maker doesn't run as root, so it can't restart anything itself: it leaves the names
in `/run/jukebox/restart-request`, and `jukebox-restart.path` starts a small root script
(`deploy/restart-requested.sh`) that restarts only the services on its fixed list. Anyone on
your home network can open the card maker, so they can use these too.

To restart the Pi from the jukebox itself, hold the previous and next buttons together for 6
seconds. (Pressing them also skips a track each way first: buttons act the moment they go down.)

```bash
systemctl status 'jukebox-*' sonos-http-api        # is everything running?
journalctl -f -u 'jukebox-*' -u sonos-http-api     # follow the logs
sudo systemctl start jukebox-update                # update now
journalctl -u jukebox-update -u jukebox-health     # what the updater and health check did
```

| Service                | Does                                                        |
| ---------------------- | ----------------------------------------------------------- |
| `sonos-http-api`       | The Sonos HTTP API on port 5005                             |
| `jukebox-nfc`          | Reads cards                                                 |
| `jukebox-controls`     | Buttons and volume knob                                     |
| `jukebox-display`      | Album art, drawn to the screen with no desktop (kiosk mode) |
| `jukebox-cards`        | The card maker web app on port 8090                         |
| `jukebox-restart.path` | Restarts services when the card maker's Jukebox tab asks    |
| `jukebox-health.timer` | Health check every 2 minutes                                |
| `jukebox-update.timer` | Update nightly between 03:30 and 04:30                      |

Kiosk mode boots to the console and gives the screen to the album art: music-screen-api runs
unchanged, but instead of opening a window it draws each screen with Pillow straight to the
framebuffer (`display/`), so there's no X server or desktop at all. Log in over SSH, or on
another console with Ctrl+Alt+F2. Set `DISPLAY_MODE=desktop` in `jukebox.env` and run the
installer again to keep your desktop instead.

The display's web server (port 8080, music-screen-api's) only listens to the Pi itself
(`127.0.0.1` and `::1`): everything that talks to it runs on the Pi, and this way nothing else on
your network can put pictures on the screen or read what's playing.

## Making cards

The card maker is a small web app on the jukebox. Open `http://buttons.local:8090` (use your
Pi's hostname) on a phone or computer on your home Wi-Fi. It is not reachable from outside
your home, and nothing in it needs to be.

1. **Add music.** Search, or paste a Spotify link (Share → Copy link) to an album, song,
   podcast episode or playlist. Search shows albums, songs and episodes; tap Albums, Songs,
   Episodes or Playlists to see only those, and **Show more** for the next ten. Playlists made
   by Spotify itself (mixes, "This Is …") can't be used: Spotify doesn't share them with apps
   like this one. A song can become a card for its whole album. A public
   playlist can be imported in one go from Settings: handy as an "inbox" you fill from the
   Spotify app.
2. **Check and edit.** Fix any names that are too long or too grown-up. Edits are kept for 30
   days after your last edit, on any card, so you can go back, edit and print a card again
   later: what's on its sticker doesn't change.
3. **Print.** Tick the cards and press **Preview** to check the sheet without changing
   anything, then **Print**. You get an A4 PDF: print it at
   **100% / actual size**, not "fit to page". Each card is a square of art and a square of text
   with a fold between them; cut along the corner marks, fold, and laminate.
4. **Stick and write.** Put an NFC sticker (NTAG213 or bigger) on the back of each printed
   card, then press **Write cards** on the Cards tab. The jukebox's screen says "Let's make some
   cards!", then shows a little picture of each printed card in turn with "Hold card to write".
   Hold that card on the reader until the screen says "Written!", take it off, and hold it
   again: the jukebox reads it back the way it reads a card to play it, and says "It works!"
   before moving on to the next card. Only cards that are printed and not yet written come
   up, in the order they were printed (the same order as on the sheets).

   While cards are being written, nothing plays when a card is put on the reader. That stops
   when you press Stop, when every card is done, or after 15 minutes with nothing happening.
   A card that already has music on it is never written over unless you ask. Your phone shows
   the same messages as the screen, with buttons for everything. "Write again" on a written
   card puts it back in the queue.

   The jukebox's own buttons work too, and the bottom of the screen says what they do:

   | Button     | While writing cards                                                  |
   | ---------- | -------------------------------------------------------------------- |
   | Next       | Skip to the next card (or skip the test once a card is written)      |
   | Previous   | Back to the previous card that still needs writing                   |
   | Knob press | What the screen offers: write over a card that has music, or move on |
   | Knob turn  | Volume, as usual                                                     |

   The card maker tells the buttons with a small file, `/run/jukebox/card-writer.json`, which
   it renews while writing; if the card maker stops, the buttons control Sonos again within a
   minute.

### Setting up Spotify

The card maker looks music up with Spotify's Web API, so it needs a free Spotify developer app:

1. Sign in at [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) and
   turn on two-step verification for the account (Spotify's terms ask for it).
2. Create an app. Any name and description will do; the redirect URI is never used, so
   `http://127.0.0.1/` is fine. Tick "Web API".
3. Open the app's settings and copy the Client ID and Client secret into the card maker's
   **Settings** tab. They are checked with Spotify, then stored only on the Pi
   (`/var/lib/jukebox/spotify.json`, readable only by the jukebox user). The page never shows
   the secret again.

Or write that file yourself over SSH, as the jukebox user (no `sudo`), starting from
`deploy/spotify.json.example`:

```bash
install -m 600 deploy/spotify.json.example /var/lib/jukebox/spotify.json
nano /var/lib/jukebox/spotify.json
```

The card maker notices the change by itself; no restart is needed. If the keys are wrong, adding
a card says so. The file is outside the git checkout, so updates never touch it.

An app that isn't used for 90 days may be paused by Spotify; turn it back on in the dashboard.

### What it keeps

To stay within Spotify's developer terms, the card maker keeps only each card's link, print
order and progress for good. Names, track lists and artwork are a short-lived cache: refreshed from
Spotify after a week, and dropped a day after a card is written (a card you edited keeps its
text for 30 days after the last edit). If it's needed again, it is fetched again. Spotify web
pages are never
scraped. Check Spotify's [Developer Policy](https://developer.spotify.com/policy) yourself if
you're unsure about printing artwork for your own cards.

### BBC Sounds programmes

Paste a BBC Sounds programme's link (`https://www.bbc.co.uk/sounds/play/…`, from Share → Copy
link) into the Add box. The card maker downloads it onto the Pi with
[yt-dlp](https://github.com/yt-dlp/yt-dlp), as endkb's SoundsDownloadScript does, and makes a
card for the copy: the show on the top line, the episode on the second and its description
below, with the programme's artwork. The card holds `local:<file>`, e.g. `local:m0012abc.m4a`,
and plays the copy whenever it's read, long after the programme has gone from BBC Sounds.

- It takes a minute or two. Paste more links while it runs: they queue up and download one at
  a time, in the order you pasted them.
- A programme's episodes page (`https://www.bbc.co.uk/programmes/<id>/episodes/player`), or a
  BBC Sounds series page (`https://www.bbc.co.uk/sounds/series/<id>`), makes an
  album: its episodes (the first 100, at most) from the list the BBC Sounds website uses, in the
  series' own order (or, if that's not to be had, as the page lists them), in a folder named
  for the show (e.g.
  `CBeebies Panto Treasure Island (p0pnv4mx)`, holding `01 Treasure Island Pantomime.m4a` and so
  on),
  tagged with the show as the album. Its card holds `local:<id>/`, lists the episodes as its
  tracks, and queues them all in order, so next and previous skip between episodes. An episode
  that won't download is left out (the card maker's log says which). Downloading
  them takes a while; the card appears when they're all done, even if you close the page.
- The files are kept in `/var/lib/jukebox/media` until you delete the card.
- The artwork is square, 720×720 like the screen: the BBC's image server crops its pictures to
  the middle at any size asked for, so the card maker asks for that size, for the file, the
  screen and the printed card. An album's folder also gets it as `folder.jpg`, the cover Sonos
  shows for the album itself.
- The Sonos speakers play the files from a read-only shared folder on the Pi, `Jukebox`, which
  Sonos treats as part of your music library, so it shows each programme's title and artwork.
  Add it once in the Sonos app: Settings → System → Music Library → Add Shared Folder (on a
  computer: Manage → Music Library Settings), folder `\\<the Pi's address>\Jukebox`, user
  `sonos`, and the password from `sudo cat /etc/samba/jukebox-sonos-password`. The installer
  prints these. Only the `sonos` account can open it, and only from your home network.
- The card reader uses the Pi's current address, and Sonos the one the folder was added with,
  so give the Pi a fixed address in your router (a DHCP reservation). If it does change, add the
  folder again with the new one. `"local_library"` in `usersettings.json` overrides the address
  cards use, e.g. `"x-file-cifs://192.168.1.20/Jukebox"`.
- After each download the card maker asks Sonos to update its music library, which can take a
  minute: a card played straight away may show the file name at first.
- For a show too long for one card, download every episode by hand into the music library,
  with no card:

  ```bash
  cd ~/node-sonos-nfc && nohup python3 cards/downloads.py https://www.bbc.co.uk/sounds/series/<id> > ~/download.log 2>&1 &
  ```

  `tail -f ~/download.log` follows it; `--max N` stops at N episodes. Pasting the same show
  into the card maker afterwards would replace it with the first 100.

- BBC Sounds is UK-only, and changes now and then: the nightly update keeps yt-dlp up to date.
- The BBC's terms only allow downloads in their own app, so this is for your own listening at
  home; don't share the files.

### Adding from your iPhone's share menu

Make a Shortcut that accepts URLs from the share sheet and opens
`http://buttons.local:8090/add?link=` followed by the shared URL (Open URLs). Turn on "Show in
Share Sheet". Then, in Spotify, Share → More → your Shortcut adds the music and opens the card
maker.

## How it heals itself

| Problem                                                                       | What happens                                                                                                                                                                                                                                            |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Something is wrong and you're not at a computer                               | Hold previous and next together for 6 seconds: the Pi restarts cleanly                                                                                                                                                                                  |
| Any service crashes                                                           | systemd restarts it after a few seconds, backing off to once a minute, forever                                                                                                                                                                          |
| The NFC program or controls hang                                              | They ping systemd's watchdog; when the pings stop, systemd restarts them                                                                                                                                                                                |
| A service leaks memory                                                        | Each has a memory limit; past it, it is restarted instead of starving the Pi. The installer turns on the kernel's memory accounting (`cgroup_enable=memory` in `cmdline.txt`), which Raspberry Pi leaves off, so this needs one reboot after installing |
| The knob gives a garbled reading, or restarts                                 | A reading that jumps more than 20 clicks is ignored; if it keeps saying so, counting carries on from the new position. Volume changes go out at most 5 times a second, and 2 seconds apart after one fails, so Sonos is never flooded                   |
| pcscd crashes                                                                 | The NFC program sees the lost connection and restarts; the health check restarts pcscd if no reader shows up for 3 minutes                                                                                                                              |
| A button or the knob drops off the bus (loose cable, glitch)                  | It is reconnected in the background; the other controls keep working. If the bus number changes, it is found again                                                                                                                                      |
| The Sonos HTTP API stops answering or loses the speakers after a network blip | The health check restarts it                                                                                                                                                                                                                            |
| The display stops answering                                                   | The health check restarts it                                                                                                                                                                                                                            |
| music-screen-api's main loop crashes (e.g. on an unexpected API reply)        | The display exits and systemd restarts it, instead of freezing on the last picture                                                                                                                                                                      |
| A request to Sonos hangs                                                      | Every request has a timeout                                                                                                                                                                                                                             |
| Wi-Fi drops                                                                   | Wi-Fi power saving is off; the health check restarts Wi-Fi, and after 20 minutes down reboots (at most every 6 hours)                                                                                                                                   |
| The whole Pi locks up                                                         | The hardware watchdog reboots it                                                                                                                                                                                                                        |
| The SD card fills up                                                          | Logs are capped at 64 MB; the health check trims logs and caches at 95%                                                                                                                                                                                 |
| A mistake in `usersettings.json`                                              | The service stops with a message saying what's wrong (`journalctl -u jukebox-nfc`) instead of restarting forever                                                                                                                                        |

## How updates work

Nightly, `deploy/update.sh` checks this repo (the branch you cloned) and music-screen-api for new
commits. For each one that has changed:

1. New Node dependencies are downloaded into a staging folder first, so a failed download
   changes nothing
2. The code is fast-forwarded; local edits you made are kept, and if they conflict the update is
   skipped
3. Services restart, and after a minute the jukebox is checked: every service running, the Sonos
   HTTP API and the display answering
4. If anything is wrong, it goes back to the previous version and remembers the bad one, so it
   isn't tried again until something newer arrives

Nothing restarts on nights with no new version. When something does, the music keeps playing:
the Sonos speakers stream on their own, and the Pi only sends them commands. A card put on the
reader in the few seconds the card program is restarting is missed; put it on again. The screen
stays dark if it was dark and the same music is still playing, and the quiet time preset isn't
started again.

OS security updates install through unattended-upgrades. Turn any of this off in `jukebox.env`.

## Memory

The jukebox is built to fit on a 512 MB Pi 3 A+:

- Kiosk mode draws the album art straight to the framebuffer: no desktop and no X server, which
  saves the memory a desktop and X server take (typically well over 100 MB). The display
  process itself uses about 55 MB
- The controls use `smbus2` directly rather than Adafruit Blinka, so the knob reader is a small
  Python process
- Each Node process has a capped heap
- Bluetooth, printing, ModemManager and triggerhappy are turned off (`TRIM_SERVICES=0` keeps
  them)

## Troubleshooting

- **Controls don't respond**: `journalctl -u jukebox-controls` says which devices it found and on
  which bus. Check `sudo i2cdetect -y N` shows `36` (encoder) and your button addresses. If
  auto-detection picks the wrong bus, set `"i2c_bus": N`.
- **Volume goes the wrong way**: set `"invert": true` under `encoder`.
- **Cards aren't read**: see [Troubleshooting the card reader](../README.md#troubleshooting-the-card-reader).
  `journalctl -u jukebox-nfc` shows each card read.
- **Screen is blank**: `journalctl -u jukebox-display`. It's dark while paused, and after 5
  minutes of the same track (`Nothing has changed for 300s, screen off` in the log). If it says
  it can't use the framebuffer, check `ls /dev/fb0`.
- **Picture upside down or sideways**: set `"rotate"` under `display`.
- **Screen goes dark but stays lit** (or doesn't light): the log says which backlight control it
  found. Try `"backlight": "gpio"` or `"sysfs"`.
- **Run the tests**: `npm test` (needs the dev dependencies, `npm ci`, and Pillow for the display
  tests).
