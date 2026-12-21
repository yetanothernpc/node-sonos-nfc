"""Album art for music-screen-api, drawn straight to the Linux framebuffer: no X, no Tk, no desktop.

A drop-in replacement for music-screen-api's display_controller module (same DisplayController
interface), loaded by run_screen.py. Each screen is composed with Pillow and written to
/dev/fb0, only when something changes.

The screen goes dark (whole display powered down where the hardware allows, and the backlight
off) when:
  * playback is paused or stopped (music-screen-api calls hide_album), or
  * nothing has changed for `idle_timeout_s` (default 5 minutes)

"Changed" means something you'd notice: play state, track or album art, artist, album, station,
volume, shuffle, repeat, crossfade, or the track restarting or being seeked. The routine refreshes
music-screen-api makes when nothing is new don't count. Any such change lights the screen again,
with the right art.

Settings, in the "display" section of the jukebox's usersettings.json ($JUKEBOX_SETTINGS):
  idle_timeout_s  seconds of no change before the screen goes dark; 0 never (default 300)
  framebuffer     framebuffer device (default /dev/fb0)
  rotate          0, 90, 180 or 270 degrees clockwise, if the image is the wrong way up
  font            font file or fontconfig name (default: sonos_settings' use_font_family,
                  else DejaVu Sans Mono)
  backlight       auto, sysfs, gpio or none (default auto: sysfs if the kernel drives it, else
                  GPIO 19 like music-screen-api)
"""

import fcntl
import io
import glob
import json
import logging
import mmap
import os
import shutil
import subprocess
import time

from PIL import Image, ImageChops, ImageDraw, ImageFont

_LOGGER = logging.getLogger(__name__)

SCREEN_W = 720
SCREEN_H = 720

DEFAULT_SETTINGS = {
    "idle_timeout_s": 300,
    "framebuffer": "/dev/fb0",
    "rotate": 0,
    "font": None,
    "backlight": "auto",
}

# A restart or seek: the position is this far from where it should be by now
SEEK_TOLERANCE_S = 15
# Wait this long after a change before redrawing it, so music-screen-api has finished with the
# new data first (it cleans up track names after fetching them)
REDRAW_DELAY_S = 1.5
# Whether the screen was dark, and for what: kept in RAM (/run) across restarts of the display,
# so restarting it (e.g. the nightly update) doesn't light a dark screen for music that was
# already playing. Gone after a reboot.
STATE_FILE = os.path.join(os.environ.get("JUKEBOX_RUNTIME_DIR", "/run/jukebox"), "display.json")
IMAGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images")
# Pictures shown when a card is read or fails: (file, seconds). The "card read" one stays until
# the new music's art arrives, or this long at most.
CARD_SCREENS = {"splash": ("splash.jpg", 10), "error": ("error.jpg", 5)}
# Longest a picture sent to /picture stays up: the card maker sends it again to keep it there,
# so one that stops sending can't leave it on the screen
MAX_PICTURE_S = 600

FBIOBLANK = 0x4611
FB_BLANK_UNBLANK = 0
FB_BLANK_POWERDOWN = 4
KDSETMODE = 0x4B3A
KD_TEXT = 0
KD_GRAPHICS = 1


class SonosDisplaySetupError(Exception):
    """Error connecting to Sonos display."""


def load_settings():
    path = os.environ.get("JUKEBOX_SETTINGS")
    settings = dict(DEFAULT_SETTINGS)
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                settings.update(json.load(f).get("display") or {})
        except (OSError, ValueError) as err:
            _LOGGER.error("Couldn't read display settings from %s: %s", path, err)
    return settings


# ---------------------------------------------------------------------------------------------
# Hardware


def to_rgb565(image):
    """RGB image -> little-endian RGB565 bytes, using Pillow's C code rather than a Python loop."""
    r, g, b = image.split()
    # high byte: rrrrrggg, low byte: gggbbbbb. The bit ranges don't overlap, so adding is OR.
    high = ImageChops.add(r.point(lambda v: v & 0xF8), g.point(lambda v: v >> 5))
    low = ImageChops.add(g.point(lambda v: (v << 3) & 0xE0), b.point(lambda v: v >> 3))
    return Image.merge("LA", (low, high)).tobytes()


class Framebuffer:
    """A Linux framebuffer device: write whole frames, and power the display down and up."""

    def __init__(self, device="/dev/fb0", sysfs_root="/sys/class/graphics"):
        self.device = device
        name = os.path.basename(device)
        sysfs = os.path.join(sysfs_root, name)
        try:
            self.width, self.height = (
                int(v) for v in self._read(sysfs, "virtual_size").split(",")
            )
            self.bpp = int(self._read(sysfs, "bits_per_pixel"))
            try:
                self.stride = int(self._read(sysfs, "stride"))
            except OSError:
                self.stride = self.width * self.bpp // 8
            self.fd = os.open(device, os.O_RDWR)
        except (OSError, ValueError) as err:
            raise SonosDisplaySetupError(f"Can't use framebuffer {device}: {err}") from err
        if self.bpp not in (16, 24, 32):
            raise SonosDisplaySetupError(f"{device}: {self.bpp} bits per pixel isn't supported")
        self.size = self.stride * self.height
        self._map = mmap.mmap(self.fd, self.size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
        self.blanked = False
        _LOGGER.info("Framebuffer %s: %dx%d, %d bits per pixel", device, self.width, self.height,
                     self.bpp)

    @staticmethod
    def _read(sysfs, attribute):
        with open(os.path.join(sysfs, attribute), encoding="ascii") as f:
            return f.read().strip()

    def to_bytes(self, image):
        """Convert an image the size of the screen to this framebuffer's pixel format."""
        if image.size != (self.width, self.height):
            canvas = Image.new("RGB", (self.width, self.height))
            canvas.paste(image, ((self.width - image.width) // 2, (self.height - image.height) // 2))
            image = canvas
        image = image.convert("RGB")
        if self.bpp == 32:
            return image.tobytes("raw", "BGRX")
        if self.bpp == 24:
            return image.tobytes("raw", "BGR")
        return to_rgb565(image)

    def show(self, image):
        data = self.to_bytes(image)
        row = self.width * self.bpp // 8
        if row == self.stride:
            self._map[: len(data)] = data
        else:
            for y in range(self.height):
                self._map[y * self.stride : y * self.stride + row] = data[y * row : (y + 1) * row]

    def blank(self, off):
        """Power the display down (True) or up (False). False if the driver can't."""
        try:
            fcntl.ioctl(self.fd, FBIOBLANK, FB_BLANK_POWERDOWN if off else FB_BLANK_UNBLANK)
        except OSError as err:
            _LOGGER.debug("Framebuffer blanking not supported: %s", err)
            return False
        self.blanked = off
        return True

    def close(self, unblank=True):
        try:
            if self.blanked and unblank:
                self.blank(False)
            self._map.close()
            os.close(self.fd)
        except (OSError, ValueError):
            pass


class Console:
    """Stops the text console drawing (text, cursor) over the picture: puts our terminal in
    graphics mode. Needs the tty as controlling terminal (the systemd unit's TTYPath)."""

    def __init__(self, fd=0):
        self.fd = fd
        self.active = False
        try:
            if os.isatty(fd):
                fcntl.ioctl(fd, KDSETMODE, KD_GRAPHICS)
                self.active = True
        except OSError as err:
            _LOGGER.warning("Couldn't hide the text console (%s): it may show over the art", err)

    def restore(self):
        if self.active:
            try:
                fcntl.ioctl(self.fd, KDSETMODE, KD_TEXT)
            except OSError:
                pass
            self.active = False


class SysfsBacklight:
    """Backlight the kernel drives (e.g. the HyperPixel's on current Raspberry Pi OS)."""

    def __init__(self, root="/sys/class/backlight"):
        paths = sorted(glob.glob(os.path.join(root, "*", "bl_power")))
        if not paths:
            raise OSError("no backlight in " + root)
        self.path = paths[0]
        with open(self.path, encoding="ascii") as f:
            current = f.read().strip() or "0"
        with open(self.path, "w", encoding="ascii") as f:  # fails without permission
            f.write(current)  # unchanged: don't light the screen just to check

    def set_power(self, on):
        with open(self.path, "w", encoding="ascii") as f:
            f.write("0" if on else "4")

    def cleanup(self):
        pass


class NoBacklight:
    def set_power(self, on):
        pass

    def cleanup(self):
        pass


def make_backlight(kind):
    if kind in ("auto", "sysfs"):
        try:
            backlight = SysfsBacklight()
            _LOGGER.info("Backlight: %s", backlight.path)
            return backlight
        except OSError as err:
            if kind == "sysfs":
                _LOGGER.error("Can't control the backlight through sysfs: %s", err)
                return NoBacklight()
    if kind in ("auto", "gpio"):
        try:
            from hyperpixel_backlight import Backlight  # music-screen-api's, GPIO 19

            backlight = Backlight()
            if getattr(backlight, "active", False):
                _LOGGER.info("Backlight: GPIO")
                return backlight
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("GPIO backlight not available: %s", err)
    return NoBacklight()


# ---------------------------------------------------------------------------------------------
# Drawing


def find_font(name):
    """A TrueType font file for a file path or fontconfig family name."""
    candidates = []
    if name and os.path.isfile(name):
        return name
    if name and shutil.which("fc-match"):
        try:
            found = subprocess.run(["fc-match", "-f", "%{file}", name], capture_output=True,
                                   text=True, timeout=5, check=False).stdout.strip()
            if found:
                candidates.append(found)
        except (OSError, subprocess.SubprocessError):
            pass
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


class Fonts:
    """Fonts by Tk point size (Tk draws 1pt as 4/3 px on these screens), cached."""

    def __init__(self, path):
        self.path = path
        self._cache = {}

    def get(self, points):
        if points not in self._cache:
            pixels = round(points * 4 / 3)
            if self.path:
                self._cache[points] = ImageFont.truetype(self.path, pixels)
            else:
                try:
                    self._cache[points] = ImageFont.load_default(pixels)
                except TypeError:  # Pillow < 10.1
                    self._cache[points] = ImageFont.load_default()
        return self._cache[points]


def wrap(draw, text, font, width):
    """Split text into lines no wider than width, at spaces where possible (like Tk)."""
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split(" "):
            candidate = f"{line} {word}" if line else word
            if draw.textlength(candidate, font=font) <= width or not line:
                line = candidate
            else:
                lines.append(line)
                line = word
            # A single word wider than the screen: break it
            while draw.textlength(line, font=font) > width and len(line) > 1:
                cut = len(line)
                while cut > 1 and draw.textlength(line[:cut], font=font) > width:
                    cut -= 1
                lines.append(line[:cut])
                line = line[cut:]
        lines.append(line)
    return lines


def text_block(text, font, wraplength):
    """Render centred, wrapped white text on black, like a Tk Label."""
    scratch = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lines = wrap(scratch, text, font, wraplength)
    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    width = max(int(scratch.textlength(line, font=font)) for line in lines) + 4
    block = Image.new("RGB", (width, line_h * len(lines) + 4), "black")
    draw = ImageDraw.Draw(block)
    for i, line in enumerate(lines):
        x = (width - draw.textlength(line, font=font)) / 2
        draw.text((x, 2 + i * line_h), line, font=font, fill="white")
    return block


def layout(display_trackname, detail_text, show_artist_and_album):
    """Thumbnail size and track font size: music-screen-api's own rules."""
    n = len(display_trackname)
    if show_artist_and_album:
        if n > 27:
            thumb = 565 if len(detail_text) > 54 else 590
            track_pt = 27 if detail_text == "" else 22
        else:
            thumb = 600 if len(detail_text) > 54 else 620
            if detail_text == "":
                track_pt = 37
                thumb += 20
            else:
                track_pt = 27
        if 27 < n < 34:
            thumb += 40
    else:
        if n > 22:
            thumb, track_pt = 610, 27
        else:
            thumb, track_pt = 640, 37
        if 22 < n < 35:
            thumb += 40
    return thumb, track_pt


def resize(image, length):
    return image.convert("RGB").resize((length, length), Image.Resampling.LANCZOS)


def texts_for(sonos_data, show_artist_and_album, show_play_state):
    display_trackname = sonos_data.trackname or sonos_data.station or ""
    detail_text = ""
    if show_artist_and_album:
        prefix = sonos_data.artist if sonos_data.artist != display_trackname else None
        detail_text = " • ".join(filter(None, [prefix, sonos_data.album or None]))
    play_state_text = ""
    if show_play_state:
        play_state_text = " • ".join([
            "Volume: " + str(sonos_data.volume or None),
            "Shuffle: " + str(sonos_data.shuffle or None).capitalize(),
            "Repeat: " + str(sonos_data.repeat or None).capitalize(),
            "Crossfade: " + str(sonos_data.crossfade or None).capitalize(),
        ])
    return display_trackname, detail_text, play_state_text


def compose(image, code_image, sonos_data, fonts, *, details, show_artist_and_album,
            show_play_state, overlay_text, show_spotify_code):
    """One full screen, laid out as music-screen-api's Tk version does."""
    screen = Image.new("RGB", (SCREEN_W, SCREEN_H), "black")
    display_trackname, detail_text, play_state_text = texts_for(
        sonos_data, show_artist_and_album, show_play_state)
    show_code = bool(show_spotify_code and code_image is not None and detail_text != "")

    if not details:
        screen.paste(resize(image, SCREEN_W), (0, 0))
    else:
        thumb, track_pt = layout(display_trackname, detail_text, show_artist_and_album)
        if overlay_text:
            screen.paste(resize(image, SCREEN_W), (0, 0))
        else:
            screen.paste(resize(image, thumb), ((SCREEN_W - thumb) // 2, 0))

        # Bottom: detail line at the very bottom, track name above it
        bottom = SCREEN_H
        if detail_text and show_artist_and_album:
            block = text_block(detail_text, fonts.get(14), 600)
            bottom -= block.height + 2
            screen.paste(block, ((SCREEN_W - block.width) // 2, bottom))
            bottom -= 2
        if display_trackname:
            block = text_block(display_trackname, fonts.get(track_pt), 600)
            bottom -= block.height + 2
            screen.paste(block, ((SCREEN_W - block.width) // 2, bottom))

        if show_play_state and play_state_text:
            block = text_block(play_state_text, fonts.get(14), 700)
            screen.paste(block, ((SCREEN_W - block.width) // 2, 2))

    if show_code:
        code = code_image.convert("RGB")
        screen.paste(code, (SCREEN_W - code.width - 10, 2))
    return screen


# ---------------------------------------------------------------------------------------------
# What counts as a change


def track_key(sonos_data):
    return tuple(getattr(sonos_data, name, None) for name in (
        "type", "raw_trackname", "artist", "album", "station", "uri", "image_uri"))


def state_key(sonos_data):
    return (
        getattr(sonos_data, "status", None),
        track_key(sonos_data),
        getattr(sonos_data, "_jukebox_track_no", None),
        tuple(getattr(sonos_data, name, None)
              for name in ("volume", "repeat", "shuffle", "crossfade")),
    )


class ChangeDetector:
    """Tells a real change from a routine refresh."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._key = None
        self._elapsed = None
        self._at = None

    def observe(self, sonos_data):
        """Returns (changed, track_changed)."""
        status = getattr(sonos_data, "status", None)
        if status in (None, "", "API error"):
            return False, False  # the API being unreachable isn't something to show
        now = self.clock()
        key = state_key(sonos_data)
        elapsed = getattr(sonos_data, "_jukebox_elapsed", None)
        previous_key, previous_elapsed, previous_at = self._key, self._elapsed, self._at
        self._key, self._elapsed, self._at = key, elapsed, now

        if previous_key is None:
            return True, True
        track_changed = key[1] != previous_key[1]
        if key != previous_key:
            return True, track_changed
        # Same everything: was the track restarted or seeked?
        if (status == "PLAYING" and isinstance(elapsed, (int, float))
                and isinstance(previous_elapsed, (int, float))):
            expected = previous_elapsed + (now - previous_at)
            if abs(elapsed - expected) > SEEK_TOLERANCE_S:
                return True, False
        return False, False


# ---------------------------------------------------------------------------------------------
# The controller music-screen-api drives

_CONTROLLERS = []


def notify_refresh(sonos_data):
    """Called by run_screen.py after every refresh of the Sonos data."""
    for controller in _CONTROLLERS:
        controller.observe(sonos_data)


def show_card_screen(kind):
    """Called by run_screen.py's /splash and /error web routes. Returns False if unknown."""
    shown = False
    for controller in _CONTROLLERS:
        shown = controller.show_picture(kind) or shown
    return shown


def show_screen_image(data, seconds):
    """Called by run_screen.py's POST /picture: show an image (e.g. from the card maker) for up
    to `seconds`. Raises ValueError if it isn't an image."""
    with Image.open(io.BytesIO(data)) as image:
        frame = image.convert("RGB").resize((SCREEN_W, SCREEN_H), Image.LANCZOS)
    seconds = min(max(float(seconds), 1), MAX_PICTURE_S)
    for controller in _CONTROLLERS:
        controller.show_image(frame, seconds)


def end_screen_image():
    """Called by run_screen.py's DELETE /picture: back to the music."""
    for controller in _CONTROLLERS:
        controller.end_image()


def cleanup_all():
    """Give the screen back to the console, e.g. before exiting after a crash."""
    for controller in list(_CONTROLLERS):
        controller.cleanup()


class DisplayController:  # pylint: disable=too-many-instance-attributes
    """Same interface as music-screen-api's display_controller.DisplayController."""

    SCREEN_W = SCREEN_W
    SCREEN_H = SCREEN_H

    def __init__(self, loop, show_details, show_artist_and_album, show_details_timeout,
                 overlay_text, show_play_state, show_spotify_code, use_font_family,
                 *, settings=None, framebuffer=None, backlight=None, console=None,
                 clock=time.monotonic):
        self.loop = loop
        self.show_details = show_details
        self.show_artist_and_album = show_artist_and_album
        self.show_details_timeout = show_details_timeout
        self.overlay_text = overlay_text
        self.show_play_state = show_play_state
        self.show_spotify_code = show_spotify_code

        self.settings = settings if settings is not None else load_settings()
        self.idle_timeout = float(self.settings.get("idle_timeout_s") or 0)
        self.rotate = int(self.settings.get("rotate") or 0) % 360
        self.fonts = Fonts(find_font(self.settings.get("font") or use_font_family))

        self.console = console if console is not None else Console()
        self.framebuffer = framebuffer or Framebuffer(
            self.settings.get("framebuffer") or "/dev/fb0",
            # for testing on a computer without the screen
            sysfs_root=self.settings.get("framebuffer_sysfs") or "/sys/class/graphics",
        )
        self.backlight = backlight or make_backlight(self.settings.get("backlight", "auto"))
        self.detector = ChangeDetector(clock)

        self.is_showing = False  # what music-screen-api sees: not paused
        self.screen_on = True
        self.details = False
        self._content = None  # (image, code_image, sonos_data) last given to update()
        self.timeout_future = None
        self._idle_future = None
        self._redraw_future = None
        self.state_file = self.settings.get("state_file", STATE_FILE)
        self._resume_dark = None  # the state the screen was dark for, before a restart
        self._last_key = None
        if self.state_file:
            try:
                with open(self.state_file, encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("dark"):
                    self._resume_dark = saved.get("key")
            except (OSError, ValueError, AttributeError):
                pass
        self._picture = None  # "splash" or "error" while one is on the screen
        self._picture_future = None
        self._pictures = {}

        self._power(False)
        _CONTROLLERS.append(self)

    # --- music-screen-api interface ---

    def show_album(self, show_details=None, detail_timeout=None):
        """Show album with optional detail display and timeout."""
        def handle_timeout():
            self.timeout_future = None
            self.show_album(show_details=False)

        if show_details is not None:
            self.details = bool(show_details)
        if show_details and detail_timeout:
            if self.timeout_future:
                self.timeout_future.cancel()
            self.timeout_future = self.loop.call_later(detail_timeout, handle_timeout)
        self.is_showing = True
        self._draw()
        self._wake()

    def hide_album(self):
        """Paused or stopped: screen dark."""
        if self.timeout_future:
            self.timeout_future.cancel()
            self.timeout_future = None
        self.details = False
        self._cancel(self._redraw_future)
        self._cancel(self._idle_future)
        if self.is_showing:
            _LOGGER.info("Not playing, screen off")
        self.is_showing = False
        self._power(False)

    def update(self, code_image, image, sonos_data):
        """New track or art."""
        if self._picture == "splash":
            self._end_picture(redraw=False)  # the new music has arrived
        self._cancel(self._redraw_future)
        self._content = (image, code_image, sonos_data)
        self.show_album(self.show_details, self.show_details_timeout)

    def cleanup(self):
        for future in (self.timeout_future, self._idle_future, self._redraw_future,
                       self._picture_future):
            self._cancel(future)
        if self in _CONTROLLERS:
            _CONTROLLERS.remove(self)
        # Leave the screen as it is: a restart (e.g. the nightly update) shouldn't light a dark
        # screen in the night. Stopped for good, the console comes back on the next key press.
        self.framebuffer.close(unblank=self.screen_on)
        self.console.restore()
        self.backlight.cleanup()

    # --- change tracking ---

    def observe(self, sonos_data):
        changed, track_changed = self.detector.observe(sonos_data)
        if changed:
            key = json.loads(json.dumps(state_key(sonos_data), default=str))
            first, self._last_key = self._last_key is None, key
            if first and self._resume_dark is not None and key == self._resume_dark:
                _LOGGER.info("Same music as before the restart, and the screen was dark: "
                             "keeping it dark")
                self._resume_dark = key
                return
            self._resume_dark = None
        if not changed or not self.is_showing:
            return
        _LOGGER.debug("Change seen%s", " (new track)" if track_changed else "")
        self._restart_idle_timer()
        # A new track is drawn by music-screen-api's update() once the art is fetched. Anything
        # else (volume, a restart, ...) we redraw ourselves, from the art we already have.
        self._cancel(self._redraw_future)
        delay = REDRAW_DELAY_S * (4 if track_changed else 1)
        self._redraw_future = self.loop.call_later(delay, self._redraw_after_change)

    def _redraw_after_change(self):
        self._redraw_future = None
        if self.is_showing:
            self._draw()
            self._wake()

    # --- card read / card failed pictures ---

    def show_picture(self, kind):
        image = self._load_picture(kind)
        if image is None:
            return False
        self._cancel(self._picture_future)
        self._picture = kind
        self._show_frame(image)
        self._power(True)
        self._picture_future = self.loop.call_later(CARD_SCREENS[kind][1], self._end_picture)
        return True

    def show_image(self, frame, seconds):
        """An image sent to /picture. Stays up through music changes until it ends."""
        self._cancel(self._picture_future)
        self._picture = "image"
        self._show_frame(frame)
        self._power(True)
        self._picture_future = self.loop.call_later(seconds, self._end_picture)

    def end_image(self):
        if self._picture == "image":
            self._end_picture()

    def _load_picture(self, kind):
        if kind not in CARD_SCREENS:
            return None
        if kind not in self._pictures:
            path = self.settings.get(kind + "_image") or os.path.join(
                IMAGES_DIR, CARD_SCREENS[kind][0])
            try:
                with Image.open(path) as image:
                    self._pictures[kind] = image.convert("RGB").resize(
                        (SCREEN_W, SCREEN_H), Image.LANCZOS)
            except OSError as err:
                _LOGGER.warning("No %s picture: %s", kind, err)
                self._pictures[kind] = None
        return self._pictures[kind]

    def _end_picture(self, redraw=True):
        self._cancel(self._picture_future)
        self._picture_future = None
        self._picture = None
        if not redraw:
            return
        # Back to whatever the screen would be showing now
        if self.is_showing and self._content is not None:
            self._draw()
            self._wake()
        else:
            self._power(False)

    # --- screen ---

    def _draw(self):
        if self._content is None or self._picture:
            return  # a picture is up: drawn when it ends
        image, code_image, sonos_data = self._content
        frame = compose(image, code_image, sonos_data, self.fonts, details=self.details,
                        show_artist_and_album=self.show_artist_and_album,
                        show_play_state=self.show_play_state, overlay_text=self.overlay_text,
                        show_spotify_code=self.show_spotify_code)
        self._show_frame(frame)

    def _show_frame(self, frame):
        if self.rotate:
            frame = frame.rotate(-self.rotate)
        try:
            self.framebuffer.show(frame)
        except (OSError, ValueError) as err:
            _LOGGER.error("Couldn't draw to the framebuffer: %s", err)

    def _wake(self):
        if self._resume_dark is not None:
            return  # dark since before a restart, and nothing has changed since
        if not self.screen_on:
            _LOGGER.info("Screen on")
        self._power(True)
        self._restart_idle_timer()

    def _restart_idle_timer(self):
        self._cancel(self._idle_future)
        self._idle_future = None
        if self.idle_timeout > 0:
            self._idle_future = self.loop.call_later(self.idle_timeout, self._idle)

    def _idle(self):
        self._idle_future = None
        _LOGGER.info("Nothing has changed for %ds, screen off", self.idle_timeout)
        self._power(False)

    def _power(self, on):
        """Screen on or off: the backlight, and the display itself where the driver allows."""
        if not on and self._picture:
            return  # e.g. Sonos stops briefly while a card's music loads: keep the picture up
        self.screen_on = on
        self._save_state(dark=not on)
        try:
            self.backlight.set_power(on)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("Backlight: %s", err)
        if not self.framebuffer.blank(not on) and not on:
            # The display can't be powered down: at least show nothing. (Turning back on
            # always redraws first.)
            try:
                self.framebuffer.show(Image.new("RGB", (SCREEN_W, SCREEN_H), "black"))
            except (OSError, ValueError):
                pass

    def _save_state(self, dark):
        if not self.state_file:
            return
        key = self._resume_dark if self._resume_dark is not None else self._last_key
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"dark": dark, "key": key}, f)
            os.replace(tmp, self.state_file)
        except OSError:
            pass  # e.g. no /run/jukebox: then a restart just shows the art again

    @staticmethod
    def _cancel(future):
        if future is not None:
            future.cancel()
