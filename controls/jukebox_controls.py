#!/usr/bin/env python3
"""Physical controls for the jukebox: I2C buttons and a rotary encoder drive the Sonos HTTP API.

  * Qwiic / STEMMA QT buttons (SparkFun Qwiic Button, or any seesaw board with a button)
    skip to the next or previous track
  * an Adafruit I2C STEMMA QT rotary encoder (seesaw) sets the volume, and pressing it plays
    or pauses

Settings come from the "controls" section of usersettings.json (see usersettings.json.example).
The I2C bus is found automatically unless one is set: on the HyperPixel its number varies from
one Pi and OS image to the next.

Built to run unattended under systemd:
  * a device that stops answering (loose cable, glitch on the bus) is reconnected in the
    background with backoff, without stopping the others
  * requests to Sonos run on their own thread with a timeout, so a slow speaker never makes the
    controls feel stuck, and turns of the knob made while a request is in flight are added up
    and sent as one change
  * systemd's watchdog is pinged from the main loop, so a hang gets the service restarted

Holding the previous and next buttons together for 6 seconds restarts the Pi.
"""

import collections
import glob
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("jukebox-controls")

DEFAULT_SETTINGS = {
    "sonos_http_api": "http://127.0.0.1:5005",
    "sonos_room": "Living Room",
}

STEADY_CONFIRM_MS = 50  # button_sensitivity "low"

DEFAULT_CONTROLS = {
    # "auto" finds the bus the devices are on, or give the number N of /dev/i2c-N
    "i2c_bus": "auto",
    # How often to read the devices when idle, and for a while after any activity
    "poll_interval_ms": 40,
    "active_poll_interval_ms": 10,
    "request_timeout_s": 4,
    "encoder": {
        "enabled": True,
        "address": "0x36",
        "button_pin": 24,
        # Volume change per click of the knob
        "volume_step": 2,
        # Set true if turning clockwise turns the volume down
        "invert": False,
        "press_action": "playpause",
    },
    "buttons": [
        {"type": "sparkfun", "address": "0x6F", "action": "previous"},
        {"type": "sparkfun", "address": "0x5B", "action": "next"},
    ],
    # SparkFun Qwiic Button: the button's own debounce (ms), and how long after a press
    # to read it again to confirm it before acting (guards against electrical glitches)
    "button_debounce_ms": 20,
    "button_confirm_ms": 20,
    # "low" for wiring that picks up noise: a SparkFun button press only counts if the button
    # still reads as held STEADY_CONFIRM_MS later, and its own "has been clicked" latch (which
    # a burst of noise can set) is ignored. A very quick tap may then be missed.
    "button_sensitivity": "normal",
    # The knob won't turn the volume above this (0-100)
    "max_volume": 100,
    # SparkFun Qwiic Button LED brightness (0-255) when idle and briefly when pressed. With
    # "leds": false they never light, not even to warn while holding buttons to restart the Pi
    "leds": True,
    "led_idle": 0,
    "led_flash": 255,
    # Hold all of these buttons (by action) this long to restart the Pi; 0 turns it off
    "reboot_buttons": ["previous", "next"],
    "reboot_hold_s": 6,
    # Exit (so systemd starts afresh) if no device has answered for this long
    "give_up_after_s": 600,
}

# Button actions and the Sonos HTTP API instruction each sends. Anything else is sent as is,
# e.g. "favorite/Bedtime" or "say/hello".
ACTIONS = {
    "next": "next",
    "previous": "previous",
    "playpause": "playpause",
    "play": "play",
    "pause": "pause",
    "mute": "togglemute",
    "volume_up": None,
    "volume_down": None,
}

ACTIVE_FOR_S = 1.5
LED_FLASH_S = 0.15


def parse_address(value):
    """Accept 54, "54", "0x36"."""
    if isinstance(value, int):
        return value
    return int(str(value), 0)


def merge(defaults, overrides):
    result = dict(defaults)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def load_settings(path):
    """Read usersettings.json; return (general settings, controls settings)."""
    raw = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        LOG.warning("%s not found, using defaults", path)
    settings = merge(DEFAULT_SETTINGS, {k: v for k, v in raw.items() if k != "controls"})
    controls = merge(DEFAULT_CONTROLS, raw.get("controls"))
    return settings, controls


# --------------------------------------------------------------------------------------------
# systemd


def sd_notify(message):
    """Send a message to systemd's notify socket, if we were started with one."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError as err:
        LOG.debug("sd_notify failed: %s", err)


def write_status(status):
    directory = os.environ.get("JUKEBOX_RUNTIME_DIR")
    if not directory:
        return
    path = os.path.join(directory, "controls-status.json")
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(status, f)
        os.replace(path + ".tmp", path)
    except OSError as err:
        LOG.debug("Could not write %s: %s", path, err)


# --------------------------------------------------------------------------------------------
# Sonos


class Sonos:
    """Minimal Sonos HTTP API client. The room follows room: cards, via the state file the NFC
    program writes."""

    def __init__(self, api, default_room, timeout, state_dir=None):
        self.api = api.rstrip("/")
        self.default_room = default_room
        self.timeout = timeout
        self.room_file = os.path.join(state_dir, "room") if state_dir else None
        self._room_cache = (None, default_room)

    @property
    def room(self):
        if not self.room_file:
            return self.default_room
        try:
            mtime = os.stat(self.room_file).st_mtime
        except OSError:
            return self.default_room
        if mtime != self._room_cache[0]:
            try:
                with open(self.room_file, encoding="utf-8") as f:
                    room = f.read().strip() or self.default_room
            except OSError:
                room = self.default_room
            self._room_cache = (mtime, room)
        return self._room_cache[1]

    def get(self, instruction):
        url = "%s/%s/%s" % (self.api, urllib.parse.quote(self.room, safe=""), instruction)
        LOG.info("-> %s", url)
        with urllib.request.urlopen(url, timeout=self.timeout) as res:
            body = res.read()
        try:
            return json.loads(body)
        except ValueError:
            return body.decode(errors="replace")


class CardWriter:
    """While the card maker is writing cards, the buttons step through the cards instead of
    controlling Sonos. The card maker says so with a small file in the runtime directory, which
    it renews while writing: an old one (the card maker stopped) is ignored."""

    BUTTONS = ("next", "previous", "playpause")

    def __init__(self, runtime_dir, timeout=2, clock=time.time):
        self.path = os.path.join(runtime_dir, "card-writer.json") if runtime_dir else None
        self.timeout = timeout
        self.clock = clock

    def url(self):
        if not self.path:
            return None
        try:
            with open(self.path, encoding="utf-8") as f:
                info = json.load(f)
            if float(info["until"]) > self.clock():
                return str(info["url"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def press(self, action):
        """True if the card maker took the press."""
        if action not in self.BUTTONS:
            return False
        url = self.url()
        if not url:
            return False
        request = urllib.request.Request(
            url, data=json.dumps({"button": action}).encode(), method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout):
                pass
            LOG.info("Card writing: %s", action)
        except (urllib.error.URLError, OSError) as err:
            LOG.warning("Card writing: the card maker didn't take %s (%s)", action, err)
        return True  # don't skip a track in the middle of writing cards


class Dispatcher:
    """Runs Sonos requests on a background thread. Presses are queued (at most a few: mashing a
    button while Sonos is unreachable shouldn't skip ten tracks later); knob turns are added up
    so a fast spin becomes a single volume change.

    Volume changes go out at most every VOLUME_EVERY_S, and only every RETRY_AFTER_S after one
    fails, so a knob that misbehaves can't flood Sonos with requests."""

    VOLUME_EVERY_S = 0.2
    RETRY_AFTER_S = 2.0
    REPEAT_WARNING_EVERY_S = 60

    def __init__(self, sonos, volume_step=2, max_volume=100, max_queued=4, card_writer=None,
                 clock=time.monotonic):
        self.sonos = sonos
        self.card_writer = card_writer
        self.volume_step = volume_step
        self.max_volume = max_volume
        self.clock = clock
        self._cv = threading.Condition()
        self._presses = collections.deque(maxlen=max_queued)
        self._volume = 0
        self._volume_at = 0  # when the next volume change may go out
        self._stop = False
        self._last_error = None
        self._last_error_at = 0
        self._repeats = 0

    def press(self, action):
        with self._cv:
            if action == "volume_up":
                self._volume += self.volume_step
            elif action == "volume_down":
                self._volume -= self.volume_step
            else:
                self._presses.append(action)
            self._cv.notify()

    def turn(self, clicks):
        if not clicks:
            return
        with self._cv:
            self._volume += clicks * self.volume_step
            self._cv.notify()

    def stop(self):
        with self._cv:
            self._stop = True
            self._cv.notify()

    def _next_job(self):
        with self._cv:
            while True:
                if self._stop:
                    return None
                if self._presses:
                    return ("press", self._presses.popleft())
                if not self._volume:
                    self._cv.wait()
                    continue
                wait = self._volume_at - self.clock()
                if wait > 0:
                    self._cv.wait(wait)  # meanwhile, more turns are added up
                    continue
                delta = max(-30, min(30, self._volume))
                self._volume -= delta
                return ("volume", delta)

    def run_once(self):
        """Do one job; False once stopped."""
        job = self._next_job()
        if job is None:
            return False
        kind, value = job
        failed = True
        try:
            if kind == "press":
                if not (self.card_writer and self.card_writer.press(value)):
                    self.sonos.get(ACTIONS.get(value) or value)
            else:
                self.change_volume(value)
            failed = False
        except (urllib.error.URLError, OSError, ValueError) as err:
            self._warn(err)
        if kind == "volume":
            with self._cv:
                self._volume_at = self.clock() + (
                    self.RETRY_AFTER_S if failed else self.VOLUME_EVERY_S)
        return True

    def _warn(self, err):
        """Log a failed request; the same failure again only once a minute, with a count."""
        message = str(err)
        now = self.clock()
        if message == self._last_error and now - self._last_error_at < self.REPEAT_WARNING_EVERY_S:
            self._repeats += 1
            return
        if self._repeats and message == self._last_error:
            LOG.warning("Sonos request failed: %s (and %d more times)", message, self._repeats)
        else:
            LOG.warning("Sonos request failed: %s", message)
        self._last_error, self._last_error_at, self._repeats = message, now, 0

    def change_volume(self, delta):
        if delta > 0 and self.max_volume < 100:
            state = self.sonos.get("state")
            current = state.get("volume") if isinstance(state, dict) else None
            if isinstance(current, int):
                target = min(self.max_volume, current + delta)
                if target > current:
                    self.sonos.get("volume/%d" % target)
                return
        self.sonos.get("volume/%+d" % delta)

    def run(self):
        while self.run_once():
            pass


# --------------------------------------------------------------------------------------------
# I2C


class SMBusI2C:
    """Just enough of CircuitPython's busio.I2C, on top of smbus2, for the seesaw library. This
    avoids loading Adafruit Blinka, which is a lot of code to hold in memory just to read a
    knob."""

    def __init__(self, bus_number):
        import smbus2  # pylint: disable=import-outside-toplevel

        self._smbus2 = smbus2
        self.bus = smbus2.SMBus(bus_number)
        self._lock = threading.Lock()

    def try_lock(self):
        return self._lock.acquire(False)

    def unlock(self):
        self._lock.release()

    def writeto(self, address, buffer, *, start=0, end=None):
        data = bytes(buffer[start:end])
        if not data:
            self.bus.write_quick(address)
            return
        self.bus.i2c_rdwr(self._smbus2.i2c_msg.write(address, data))

    def readfrom_into(self, address, buffer, *, start=0, end=None):
        end = len(buffer) if end is None else end
        msg = self._smbus2.i2c_msg.read(address, end - start)
        self.bus.i2c_rdwr(msg)
        buffer[start:end] = bytes(msg)

    def writeto_then_readfrom(
        self, address, out_buffer, in_buffer, *, out_start=0, out_end=None, in_start=0, in_end=None
    ):
        in_end = len(in_buffer) if in_end is None else in_end
        write = self._smbus2.i2c_msg.write(address, bytes(out_buffer[out_start:out_end]))
        read = self._smbus2.i2c_msg.read(address, in_end - in_start)
        self.bus.i2c_rdwr(write, read)
        in_buffer[in_start:in_end] = bytes(read)

    def close(self):
        self.bus.close()


def seesaw_class():
    """Import the seesaw library without Adafruit Blinka. adafruit_bus_device imports busio and
    circuitpython_typing only for type annotations, so stand-ins are enough."""
    for name, attrs in (
        ("busio", ("I2C",)),
        ("circuitpython_typing", ("ReadableBuffer", "WriteableBuffer")),
    ):
        if name not in sys.modules:
            stub = types.ModuleType(name)
            for attr in attrs:
                setattr(stub, attr, object)
            sys.modules[name] = stub
    from adafruit_seesaw.seesaw import Seesaw  # pylint: disable=import-outside-toplevel

    return Seesaw


def probe(bus, address):
    """True if something answers at address (like i2cdetect: quick write, else read a byte)."""
    try:
        bus.write_quick(address)
        return True
    except OSError:
        pass
    try:
        bus.read_byte(address)
        return True
    except OSError:
        return False


# Addresses none of the supported controls use: if these answer too, the bus is acknowledging
# everything (e.g. a Pi 4's HDMI display-data bus with no screen plugged in) and is ignored
DECOY_ADDRESSES = (0x0B, 0x2A, 0x75)


def is_display_bus(number, sysfs="/sys/class/i2c-adapter"):
    """The HDMI display-data (DDC) buses: by name, or by the Pi's HDMI I2C driver."""
    base = "%s/i2c-%d" % (sysfs, number)
    try:
        with open(base + "/name", encoding="utf-8") as f:
            name = f.read().lower()
        if "hdmi" in name or "ddc" in name:
            return True
    except OSError:
        pass
    try:
        driver = os.path.basename(os.readlink(base + "/device/driver"))
    except OSError:
        return False
    return driver == "brcmstb-i2c"


def find_bus(addresses, smbus_factory=None, devices_glob="/dev/i2c-*",
             sysfs="/sys/class/i2c-adapter"):
    """Return the number of the I2C bus most of `addresses` answer on, or None."""
    if smbus_factory is None:
        import smbus2  # pylint: disable=import-outside-toplevel

        smbus_factory = smbus2.SMBus
    decoys = [a for a in DECOY_ADDRESSES if a not in addresses]
    best, best_hits = None, 0
    for path in sorted(glob.glob(devices_glob), key=lambda p: int(p.rsplit("-", 1)[1])):
        number = int(path.rsplit("-", 1)[1])
        if is_display_bus(number, sysfs):
            LOG.debug("I2C bus %d: HDMI display bus, skipped", number)
            continue
        try:
            bus = smbus_factory(number)
        except OSError:
            continue
        try:
            false_hits = sum(1 for address in decoys if probe(bus, address))
            hits = 0 if false_hits else sum(1 for address in addresses if probe(bus, address))
        finally:
            bus.close()
        if false_hits:
            LOG.debug("I2C bus %d answers at every address, skipped", number)
            continue
        LOG.debug("I2C bus %d: %d of %d devices answer", number, hits, len(addresses))
        if hits > best_hits:
            best, best_hits = number, hits
    return best


class Device:
    """A device that can drop off the bus and come back. Subclasses implement _open and _poll."""

    MAX_BACKOFF_S = 30

    def __init__(self, name, address):
        self.name = name
        self.address = address
        self.online = False
        self._retry_at = 0
        self._backoff = 1
        self._reported_error = None

    def poll(self, bus, dispatcher, now):
        """Read the device; returns True if anything happened."""
        if not self.online:
            if now < self._retry_at:
                return False
            try:
                self._open(bus)
            except Exception as err:  # pylint: disable=broad-except
                self._failed(err, now)
                return False
            self.online = True
            self._backoff = 1
            self._reported_error = None
            LOG.info("%s at 0x%02x on bus %s connected", self.name, self.address, bus)
        try:
            return self._poll(dispatcher, now)
        except Exception as err:  # pylint: disable=broad-except
            self.online = False
            self._failed(err, now)
            return False

    def _failed(self, err, now):
        message = "%s: %s" % (type(err).__name__, err)
        if message != self._reported_error:
            LOG.warning(
                "%s at 0x%02x not answering (%s), will keep trying", self.name, self.address, message
            )
            self._reported_error = message
        self._retry_at = now + self._backoff
        self._backoff = min(self.MAX_BACKOFF_S, self._backoff * 2)
        self._close()

    def _close(self):
        pass

    def close(self):
        if self.online:
            try:
                self._close()
            except Exception:  # pylint: disable=broad-except
                pass
        self.online = False


class Edge:
    """Turns a pressed/released reading into one press event, ignoring contact bounce."""

    def __init__(self, lockout_s=0.12):
        self.pressed = False
        self.lockout_s = lockout_s
        self._last_press = -1e9

    def update(self, pressed, now):
        fired = pressed and not self.pressed and now - self._last_press >= self.lockout_s
        if fired:
            self._last_press = now
        self.pressed = pressed
        return fired


class SeesawEncoder(Device):
    """Adafruit I2C STEMMA QT rotary encoder (seesaw firmware).

    Reads the knob's position and works out the turn from the last reading, as the prototype
    did. The encoder's own "movement since last read" register isn't used: on the jukebox it
    kept reporting a click that never happened, which held the volume at full."""

    # A reading this far from the last one is a garbled read, not a turn...
    MAX_CLICKS_PER_POLL = 20
    # ...unless it keeps saying so: then the encoder restarted, so count on from there
    RESYNC_AFTER = 3

    def __init__(self, address, button_pin=24, invert=False, press_action="playpause",
                 seesaw_factory=None):
        super().__init__("Rotary encoder", address)
        self.button_pin = button_pin
        self.invert = invert
        self.press_action = press_action
        self._seesaw_factory = seesaw_factory
        self._seesaw = None
        self._i2c = None
        self._position = 0
        self._unlikely = 0
        self._edge = Edge()

    def _open(self, bus):
        if self._seesaw_factory:
            self._seesaw = self._seesaw_factory(bus, self.address)
        else:
            self._i2c = SMBusI2C(bus)
            self._seesaw = seesaw_class()(self._i2c, addr=self.address)
        self._seesaw.pin_mode(self.button_pin, self._seesaw.INPUT_PULLUP)
        self._position = self._seesaw.encoder_position()  # movement before now doesn't count
        self._unlikely = 0
        self._edge = Edge()

    def _moved(self):
        position = self._seesaw.encoder_position()
        moved = position - self._position
        if abs(moved) > self.MAX_CLICKS_PER_POLL:
            self._unlikely += 1
            if self._unlikely < self.RESYNC_AFTER:
                return 0  # keep the last good position: the next good read counts from it
            LOG.info("%s position jumped from %d to %d, counting on from there",
                     self.name, self._position, position)
            moved = 0
        self._unlikely = 0
        self._position = position
        return moved

    def _poll(self, dispatcher, now):
        moved = self._moved()
        # This encoder counts clockwise as negative
        clicks = moved if self.invert else -moved
        pressed = not self._seesaw.digital_read(self.button_pin)
        active = False
        if clicks:
            dispatcher.turn(clicks)
            active = True
        if self._edge.update(pressed, now):
            dispatcher.press(self.press_action)
            active = True
        return active or pressed

    def _close(self):
        if self._i2c:
            try:
                self._i2c.close()
            except OSError:
                pass
        self._i2c = None
        self._seesaw = None


class SeesawButton(Device):
    """A button on a seesaw board, e.g. the Adafruit LED Arcade Button 1x4 STEMMA QT."""

    def __init__(self, address, pin, action, led_pin=None, seesaw_factory=None):
        super().__init__("Button %s" % action, address)
        self.pin = pin
        self.action = action
        self.led_pin = led_pin
        self._seesaw_factory = seesaw_factory
        self._seesaw = None
        self._i2c = None
        self._edge = Edge()

    def _open(self, bus):
        if self._seesaw_factory:
            self._seesaw = self._seesaw_factory(bus, self.address)
        else:
            self._i2c = SMBusI2C(bus)
            self._seesaw = seesaw_class()(self._i2c, addr=self.address)
        self._seesaw.pin_mode(self.pin, self._seesaw.INPUT_PULLUP)
        self._edge = Edge()

    @property
    def pressed(self):
        return self.online and self._edge.pressed

    def set_indicator(self, on):
        if self.online and self.led_pin is not None:
            self._seesaw.analog_write(self.led_pin, 255 if on else 0)

    def _poll(self, dispatcher, now):
        pressed = not self._seesaw.digital_read(self.pin)
        if self.led_pin is not None and pressed != self._edge.pressed:
            self._seesaw.analog_write(self.led_pin, 255 if pressed else 0)
        if self._edge.update(pressed, now):
            dispatcher.press(self.action)
            return True
        return pressed

    def _close(self):
        if self._i2c:
            try:
                self._i2c.close()
            except OSError:
                pass
        self._i2c = None
        self._seesaw = None


class SparkFunButton(Device):
    """SparkFun Qwiic Button. Reads its status register once per poll: acts the moment the
    button goes down, and the button's own "has been clicked" latch catches a tap too quick to
    see between polls."""

    STATUS_REGISTER = 0x03
    CLICKED = 0x02
    PRESSED = 0x04
    # Only the low 3 bits of the status register are used: anything else is a garbled read
    UNUSED_BITS = 0xF8

    def __init__(self, address, action, led_idle=0, led_flash=255, button_factory=None,
                 debounce_ms=20, confirm_ms=20, sleep=time.sleep, taps=True):
        super().__init__("Button %s" % action, address)
        self.action = action
        self.debounce_ms = debounce_ms
        self.confirm_s = confirm_ms / 1000.0
        # False: only a press seen held down counts, not the button's "has been clicked" latch
        self.taps = taps
        self._sleep = sleep
        self.led_idle = led_idle
        self.led_flash = led_flash
        self._button_factory = button_factory
        self._button = None
        self._was_pressed = False
        self._fired = False
        self._released_polls = 0
        self._glitches = 0
        self._glitch_logged_at = float("-inf")
        self._led_off_at = None

    def _open(self, bus):
        if self._button_factory:
            self._button = self._button_factory(bus, self.address)
        else:
            import qwiic_i2c  # pylint: disable=import-outside-toplevel
            import qwiic_button  # pylint: disable=import-outside-toplevel

            driver = qwiic_i2c.getI2CDriver(iBus=bus)
            self._button = qwiic_button.QwiicButton(self.address, driver)
        if not self._button.begin():
            raise OSError("no Qwiic Button answering")
        if self.debounce_ms:
            self._button.set_debounce_time(int(self.debounce_ms))
        self._button.clear_event_bits()
        self._set_led(self.led_idle)
        self._was_pressed = False
        self._fired = False
        self._released_polls = 2

    @property
    def pressed(self):
        return self.online and self._was_pressed

    def set_indicator(self, on):
        if self.online and self.led_flash:  # a flash of 0 means the LED stays as it is
            self._set_led(self.led_flash if on else self.led_idle)

    def _set_led(self, brightness):
        if brightness:
            self._button.LED_on(brightness)
        else:
            self._button.LED_off()

    def _glitch(self, status, again, now):
        """A press that wasn't there a moment later. Logged, at most once a minute, as a clue to
        electrical noise on the I2C wires."""
        self._glitches += 1
        if now - self._glitch_logged_at >= 60:
            LOG.info("%s: ignored %d press%s not there a moment later (last: status 0x%02x, then "
                     "%s)", self.name, self._glitches, "" if self._glitches == 1 else "es",
                     status, "garbled" if again is None else "0x%02x" % again)
            self._glitches = 0
            self._glitch_logged_at = now

    def _read_status(self):
        status = self._button._i2c.readByte(  # pylint: disable=protected-access
            self.address, self.STATUS_REGISTER
        )
        if status & self.UNUSED_BITS:
            return None
        return status

    def _poll(self, dispatcher, now):
        status = self._read_status()
        if status is None:
            return self._was_pressed  # garbled read: ignore it, keep the last state
        pressed = bool(status & self.PRESSED)
        clicked = bool(status & self.CLICKED)
        fire = False
        if pressed and not self._was_pressed:
            fire = True
        elif clicked and not self._fired and self.taps:
            fire = True  # a tap that came and went between two polls
        if fire and self._fired:
            fire = False  # still the press we acted on: not yet seen fully released
        again = None
        if fire and self.confirm_s:
            # Read again a moment later: a real press is still down, or has left the
            # "clicked" latch set; a glitch on the wires has gone
            self._sleep(self.confirm_s)
            again = self._read_status()
            wanted = self.PRESSED | self.CLICKED if self.taps else self.PRESSED
            if again is None or not again & wanted:
                self._glitch(status, again, now)
                return False
        if fire:
            self._fired = True
        if clicked:
            self._button.clear_event_bits()
        if pressed or clicked:
            self._released_polls = 0
        else:
            # Ready for the next press only once the button reads up, with its latch clear, twice
            # running: a garbled read, or a clear that didn't take, can't turn one press into two
            self._released_polls += 1
            if self._released_polls >= 2:
                self._fired = False
        self._was_pressed = pressed

        if fire:
            LOG.info("%s: %s (status 0x%02x, then 0x%02x)", self.name,
                     "pressed" if pressed else "tapped between polls", status,
                     again if again is not None else status)
            dispatcher.press(self.action)
            if self.led_flash:
                self._set_led(self.led_flash)
                self._led_off_at = now + LED_FLASH_S
        elif self._led_off_at and now >= self._led_off_at and not pressed:
            self._set_led(self.led_idle)
            self._led_off_at = None
        return fire or pressed

    def _close(self):
        self._button = None


def build_devices(controls):
    devices = []
    encoder = controls.get("encoder") or {}
    if encoder.get("enabled", True):
        devices.append(
            SeesawEncoder(
                parse_address(encoder.get("address", "0x36")),
                button_pin=int(encoder.get("button_pin", 24)),
                invert=bool(encoder.get("invert", False)),
                press_action=encoder.get("press_action", "playpause"),
            )
        )
    leds = bool(controls.get("leds", True))
    sensitivity = controls.get("button_sensitivity", "normal")
    if sensitivity not in ("normal", "low"):
        raise ValueError("button_sensitivity must be 'normal' or 'low', not %r" % sensitivity)
    confirm_ms = int(controls.get("button_confirm_ms", 20))
    if sensitivity == "low":
        confirm_ms = max(confirm_ms, STEADY_CONFIRM_MS)
        LOG.info("Button sensitivity low: a press must be held %d ms", confirm_ms)
    for button in controls.get("buttons") or []:
        kind = button.get("type", "sparkfun")
        address = parse_address(button["address"])
        action = button["action"]
        if kind == "sparkfun":
            devices.append(
                SparkFunButton(
                    address,
                    action,
                    led_idle=int(controls.get("led_idle", 0)) if leds else 0,
                    led_flash=int(controls.get("led_flash", 255)) if leds else 0,
                    debounce_ms=int(controls.get("button_debounce_ms", 20)),
                    confirm_ms=confirm_ms,
                    taps=sensitivity != "low",
                )
            )
        elif kind == "seesaw":
            led = button.get("led_pin") if leds else None
            devices.append(
                SeesawButton(
                    address, int(button["pin"]), action,
                    led_pin=int(led) if led is not None else None,
                )
            )
        else:
            raise ValueError("Unknown button type %r (use 'sparkfun' or 'seesaw')" % kind)
    return devices


def reboot_pi():
    """Clean restart of the Pi. The installer lets this user run exactly this through sudo."""
    try:
        result = subprocess.run(["sudo", "-n", "/usr/bin/systemctl", "reboot"],
                                capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as err:
        LOG.error("Couldn't restart the Pi: %s", err)
        return False
    if result.returncode != 0:
        LOG.error("Couldn't restart the Pi: %s", (result.stderr or result.stdout).strip())
        return False
    return True


class HoldToReboot:
    """Restart the Pi when all the given buttons are held down together for `hold_s`.

    Their LEDs blink while they're held, as a warning; letting go of any of them cancels. Each
    button must have been seen released since the service started (or since the last attempt),
    so a stuck or shorted button can't restart the Pi over and over at every boot."""

    BLINK_S = 0.25

    def __init__(self, buttons, hold_s, reboot=reboot_pi):
        self.buttons = buttons
        self.hold_s = hold_s
        self.reboot = reboot
        self._released = {id(b): False for b in buttons}
        self._held_since = None
        self._blink = None

    def update(self, now):
        """Returns True while the buttons are being held (keeps the polling quick)."""
        pressed = [button.pressed for button in self.buttons]
        for button, down in zip(self.buttons, pressed):
            if not down:
                self._released[id(button)] = True

        if not (all(pressed) and all(self._released.values())):
            if self._held_since is not None:
                LOG.info("Restart cancelled")
                self._held_since = None
                self._indicate(False)
            return False

        if self._held_since is None:
            self._held_since = now
            LOG.warning("Keep holding for %gs to restart the jukebox", self.hold_s)
        held = now - self._held_since
        if held >= self.hold_s:
            LOG.warning("Restarting the Pi: buttons held for %gs", self.hold_s)
            self._indicate(True)
            # Whatever happens, the buttons must be let go before this can happen again
            self._released = {key: False for key in self._released}
            self._held_since = None
            if not self.reboot():
                self._indicate(False)
            return True
        self._indicate(int(held / self.BLINK_S) % 2 == 0)
        return True

    def _indicate(self, on):
        if on == self._blink:
            return
        self._blink = on
        for button in self.buttons:
            try:
                button.set_indicator(on)
            except Exception:  # pylint: disable=broad-except
                pass  # the LED is only a courtesy

    @classmethod
    def from_settings(cls, devices, controls, reboot=reboot_pi):
        hold_s = float(controls.get("reboot_hold_s") or 0)
        actions = list(controls.get("reboot_buttons") or [])
        if hold_s <= 0 or not actions:
            return None
        buttons = []
        for action in actions:
            matches = [d for d in devices
                       if isinstance(d, (SparkFunButton, SeesawButton)) and d.action == action]
            if not matches:
                LOG.warning("No %r button, so holding buttons won't restart the Pi", action)
                return None
            buttons.append(matches[0])
        if len(buttons) < 2:
            LOG.warning("Restarting needs at least two buttons held together: turned off")
            return None
        LOG.info("Hold %s together for %gs to restart the Pi", " and ".join(actions), hold_s)
        return cls(buttons, hold_s, reboot)


# --------------------------------------------------------------------------------------------
# Main loop


class Controller:
    REDETECT_AFTER_S = 30
    WATCHDOG_EVERY_S = 5

    def __init__(self, devices, dispatcher, controls, bus_finder=find_bus, clock=time.monotonic,
                 hold_to_reboot=None):
        self.devices = devices
        self.hold_to_reboot = hold_to_reboot
        self.dispatcher = dispatcher
        self.controls = controls
        self.bus_finder = bus_finder
        self.clock = clock
        self.bus = None
        self.stopping = threading.Event()
        self._last_online = clock()
        self._last_detect = -1e9
        self._last_status = None
        self._active_until = 0

    def choose_bus(self, now):
        configured = self.controls.get("i2c_bus", "auto")
        if configured not in (None, "", "auto"):
            self.bus = int(configured)
            return
        self._last_detect = now
        found = self.bus_finder([d.address for d in self.devices])
        if found is None:
            if self.bus is None:
                LOG.warning("None of the controls answer on any I2C bus yet; will keep looking")
            return
        if found != self.bus:
            LOG.info("Controls found on I2C bus %d", found)
            for device in self.devices:
                device.close()
            self.bus = found

    def step(self):
        """One pass over the devices; returns how long to sleep."""
        now = self.clock()
        if self.bus is None or (
            not any(d.online for d in self.devices)
            and now - self._last_online > self.REDETECT_AFTER_S
            and now - self._last_detect > self.REDETECT_AFTER_S
        ):
            self.choose_bus(now)

        active = False
        if self.bus is not None:
            for device in self.devices:
                if device.poll(self.bus, self.dispatcher, now):
                    active = True
            if self.hold_to_reboot and self.hold_to_reboot.update(now):
                active = True

        online = [d.name for d in self.devices if d.online]
        if online:
            self._last_online = now
        status = {"bus": self.bus, "online": online,
                  "offline": [d.name for d in self.devices if not d.online]}
        if status != self._last_status:
            self._last_status = status
            write_status(status)

        if active:
            self._active_until = now + ACTIVE_FOR_S
        if active or now < self._active_until:
            return self.controls["active_poll_interval_ms"] / 1000
        return self.controls["poll_interval_ms"] / 1000

    def gave_up(self):
        return self.clock() - self._last_online > self.controls["give_up_after_s"]

    def run(self):
        last_ping = 0
        sd_notify("READY=1")
        while not self.stopping.is_set():
            delay = self.step()
            now = self.clock()
            if now - last_ping >= self.WATCHDOG_EVERY_S:
                sd_notify("WATCHDOG=1")
                last_ping = now
            if self.gave_up():
                LOG.error(
                    "No controls have answered for %ds, exiting so systemd starts afresh",
                    self.controls["give_up_after_s"],
                )
                return 1
            self.stopping.wait(delay)
        return 0

    def close(self):
        for device in self.devices:
            if isinstance(device, SparkFunButton) and device.online:
                try:
                    device._button.LED_off()  # pylint: disable=protected-access
                except Exception:  # pylint: disable=broad-except
                    pass
            device.close()


def main(argv=None):
    logging.basicConfig(
        level=os.environ.get("JUKEBOX_LOG_LEVEL", "INFO"),
        format="%(levelname)s %(message)s",
    )
    argv = sys.argv[1:] if argv is None else argv
    settings_path = (
        argv[0] if argv else os.environ.get("JUKEBOX_SETTINGS", "usersettings.json")
    )
    try:
        settings, controls = load_settings(settings_path)
        devices = build_devices(controls)
    except (ValueError, KeyError, TypeError) as err:
        LOG.error("Problem with the controls settings in %s: %s", settings_path, err)
        return 78  # EX_CONFIG: systemd won't restart-loop on a settings mistake

    sonos = Sonos(
        settings["sonos_http_api"],
        settings["sonos_room"],
        controls["request_timeout_s"],
        state_dir=os.environ.get("JUKEBOX_STATE_DIR"),
    )
    dispatcher = Dispatcher(
        sonos,
        volume_step=int(controls["encoder"].get("volume_step", 2)),
        max_volume=int(controls.get("max_volume", 100)),
        card_writer=CardWriter(os.environ.get("JUKEBOX_RUNTIME_DIR")),
    )
    worker = threading.Thread(target=dispatcher.run, name="sonos", daemon=True)
    worker.start()

    controller = Controller(devices, dispatcher, controls,
                            hold_to_reboot=HoldToReboot.from_settings(devices, controls))

    def stop(signum, _frame):
        LOG.info("Received signal %d, exiting", signum)
        controller.stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    LOG.info("Jukebox controls starting: %d devices, room %s", len(devices), sonos.room)
    try:
        return controller.run()
    finally:
        controller.close()
        dispatcher.stop()


if __name__ == "__main__":
    sys.exit(main())
