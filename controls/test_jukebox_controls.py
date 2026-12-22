"""Tests for jukebox_controls with fake hardware. Run: python3 -m unittest discover controls"""

import json
import os
import tempfile
import unittest
from unittest import mock

import jukebox_controls as jc


class FakeSonos:
    def __init__(self, volume=20):
        self.calls = []
        self.volume = volume

    def get(self, instruction):
        self.calls.append(instruction)
        if instruction == "state":
            return {"volume": self.volume}
        return {"status": "success"}


def drain(dispatcher):
    """Run queued jobs without the background thread."""
    while dispatcher._presses or dispatcher._volume:  # pylint: disable=protected-access
        dispatcher.run_once()


class CardWriterTest(unittest.TestCase):
    """While cards are being written, the buttons go to the card maker."""

    def setUp(self):
        import http.server  # pylint: disable=import-outside-toplevel
        import threading  # pylint: disable=import-outside-toplevel

        self.received = []
        received = self.received

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # pylint: disable=invalid-name
                length = int(self.headers["Content-Length"])
                received.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000.0
        self.writer = jc.CardWriter(self.tmp.name, clock=lambda: self.now)

    def writing(self, until):
        with open(os.path.join(self.tmp.name, "card-writer.json"), "w", encoding="utf-8") as f:
            json.dump({"url": "http://127.0.0.1:%d/api/writer/button"
                              % self.server.server_port, "until": until}, f)

    def test_buttons_go_to_the_card_maker_while_writing(self):
        self.writing(until=1060)
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos, card_writer=self.writer)
        for action in ("next", "previous", "playpause", "mute"):
            d.press(action)
        d.turn(2)
        drain(d)
        self.assertEqual(self.received, [{"button": "next"}, {"button": "previous"},
                                         {"button": "playpause"}])
        self.assertEqual(sonos.calls, ["togglemute", "volume/+4"])  # the rest still works

    def test_back_to_sonos_when_the_card_maker_stops_renewing(self):
        self.writing(until=990)
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos, card_writer=self.writer)
        d.press("next")
        drain(d)
        self.assertEqual(sonos.calls, ["next"])
        self.assertEqual(self.received, [])

    def test_no_file_or_a_broken_one_means_sonos(self):
        self.assertIsNone(self.writer.url())
        with open(os.path.join(self.tmp.name, "card-writer.json"), "w", encoding="utf-8") as f:
            f.write("{nonsense")
        self.assertFalse(self.writer.press("next"))
        self.assertFalse(jc.CardWriter(None).press("next"))

    def test_a_card_maker_that_does_not_answer_still_swallows_the_press(self):
        self.writing(until=1060)
        self.server.shutdown()
        self.server.server_close()
        writer = jc.CardWriter(self.tmp.name, timeout=0.5, clock=lambda: self.now)
        self.assertTrue(writer.press("next"))  # not a surprise track skip


class DispatcherTest(unittest.TestCase):
    def test_turns_are_added_up_into_one_request(self):
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos, volume_step=2)
        for _ in range(5):
            d.turn(1)
        d.turn(-1)
        drain(d)
        self.assertEqual(sonos.calls, ["volume/+8"])

    def test_presses_map_to_instructions(self):
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos)
        d.press("next")
        d.press("mute")
        d.press("favorite/Bedtime")
        drain(d)
        self.assertEqual(sonos.calls, ["next", "togglemute", "favorite/Bedtime"])

    def test_only_a_few_presses_are_queued(self):
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos, max_queued=2)
        for _ in range(10):
            d.press("next")
        drain(d)
        self.assertEqual(sonos.calls, ["next", "next"])

    def test_max_volume_caps_turning_up(self):
        sonos = FakeSonos(volume=48)
        d = jc.Dispatcher(sonos, volume_step=5, max_volume=50)
        d.turn(3)
        drain(d)
        self.assertEqual(sonos.calls, ["state", "volume/50"])

    def test_at_max_volume_nothing_is_sent(self):
        sonos = FakeSonos(volume=50)
        d = jc.Dispatcher(sonos, max_volume=50)
        d.turn(1)
        drain(d)
        self.assertEqual(sonos.calls, ["state"])

    def test_turning_down_ignores_max_volume(self):
        sonos = FakeSonos(volume=50)
        d = jc.Dispatcher(sonos, volume_step=1, max_volume=50)
        d.turn(-3)
        drain(d)
        self.assertEqual(sonos.calls, ["volume/-3"])

    def test_volume_changes_are_spaced_out_and_turns_meanwhile_added_up(self):
        now = [100.0]
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos, volume_step=1, clock=lambda: now[0])
        d.turn(1)
        d.run_once()
        d.turn(1)
        d.turn(1)
        waits = []

        def wait(timeout=None):
            waits.append(timeout)
            now[0] += timeout

        d._cv.wait = wait  # pylint: disable=protected-access
        d.run_once()
        self.assertEqual(sonos.calls, ["volume/+1", "volume/+2"])
        self.assertAlmostEqual(waits[0], jc.Dispatcher.VOLUME_EVERY_S)

    def test_after_a_failure_the_next_volume_change_waits_longer(self):
        now = [100.0]
        sonos = mock.Mock()
        sonos.get.side_effect = [OSError("HTTP Error 500"), {"ok": 1}]
        d = jc.Dispatcher(sonos, clock=lambda: now[0])
        d.turn(1)
        d.run_once()
        d.turn(1)
        waits = []

        def wait(timeout=None):
            waits.append(timeout)
            now[0] += timeout

        d._cv.wait = wait  # pylint: disable=protected-access
        d.run_once()
        self.assertAlmostEqual(waits[0], jc.Dispatcher.RETRY_AFTER_S)

    def test_presses_do_not_wait_behind_volume_changes(self):
        now = [100.0]
        sonos = FakeSonos()
        d = jc.Dispatcher(sonos, clock=lambda: now[0])
        d.turn(1)
        d.run_once()
        d.turn(1)
        d.press("next")
        d.run_once()
        self.assertEqual(sonos.calls[-1], "next")

    def test_the_same_failure_is_logged_once_a_minute(self):
        now = [100.0]
        d = jc.Dispatcher(FakeSonos(), clock=lambda: now[0])
        with self.assertLogs(jc.LOG, "WARNING") as logs:
            for _ in range(50):
                d._warn(OSError("HTTP Error 500"))  # pylint: disable=protected-access
                now[0] += 0.2
            now[0] += 60
            d._warn(OSError("HTTP Error 500"))  # pylint: disable=protected-access
        self.assertEqual(len(logs.output), 2)
        self.assertIn("and 49 more times", logs.output[1])

    def test_a_failed_request_does_not_stop_the_worker(self):
        sonos = mock.Mock()
        sonos.get.side_effect = [OSError("unreachable"), {"ok": 1}]
        d = jc.Dispatcher(sonos)
        d.press("next")
        d.press("previous")
        drain(d)
        self.assertEqual(sonos.get.call_count, 2)


class FakeQwiicButton:
    def __init__(self):
        self.status = 0
        self.connected = True
        self.cleared = 0
        self.led = 0
        self._i2c = self
        self.fail = False
        self.debounce = None
        self.reads = []  # if set, readByte returns these in turn, then self.status

    # QwiicButton API
    def set_debounce_time(self, ms):
        self.debounce = ms

    def begin(self):
        return self.connected

    def is_connected(self):
        return self.connected

    def clear_event_bits(self):
        self.status &= ~jc.SparkFunButton.CLICKED
        self.cleared += 1

    def LED_on(self, brightness):  # pylint: disable=invalid-name
        self.led = brightness

    def LED_off(self):  # pylint: disable=invalid-name
        self.led = 0

    # driver API
    def readByte(self, address, register):  # pylint: disable=invalid-name,unused-argument
        if self.fail:
            raise OSError("Remote I/O error")
        if self.reads:
            return self.reads.pop(0)
        return self.status


class SparkFunButtonTest(unittest.TestCase):
    def setUp(self):
        self.hw = FakeQwiicButton()
        self.button = jc.SparkFunButton(
            0x6F, "next", button_factory=lambda bus, addr: self.hw, sleep=lambda s: None
        )
        self.d = mock.Mock()

    def poll(self, now):
        return self.button.poll(1, self.d, now)

    def test_sets_the_buttons_own_debounce(self):
        self.poll(0)
        self.assertEqual(self.hw.debounce, 20)

    def test_glitch_that_is_gone_on_the_second_read_is_ignored(self):
        self.poll(0)
        self.hw.reads = [jc.SparkFunButton.PRESSED, 0]
        self.poll(0.1)
        self.d.press.assert_not_called()
        # a real press afterwards still works
        self.hw.status = jc.SparkFunButton.PRESSED
        self.poll(0.2)
        self.d.press.assert_called_once_with("next")

    def test_garbled_status_is_ignored(self):
        self.poll(0)
        self.hw.status = 0xFF
        self.poll(0.1)
        self.poll(0.2)
        self.d.press.assert_not_called()

    def test_press_fires_once_on_the_way_down(self):
        self.poll(0)
        self.hw.status = jc.SparkFunButton.PRESSED
        self.poll(0.1)
        self.poll(0.2)
        # released: the button latches "clicked"
        self.hw.status = jc.SparkFunButton.CLICKED
        self.poll(0.3)
        self.poll(0.4)
        self.d.press.assert_called_once_with("next")

    def test_a_tap_between_polls_still_fires(self):
        self.poll(0)
        self.hw.status = jc.SparkFunButton.CLICKED
        self.poll(0.1)
        self.d.press.assert_called_once_with("next")
        self.assertEqual(self.hw.status, 0)

    def test_a_clear_that_doesnt_take_isnt_a_second_press(self):
        self.poll(0)
        self.hw.status = jc.SparkFunButton.PRESSED
        self.poll(0.1)
        self.hw.clear_event_bits = lambda: None  # the write is lost on the wires
        self.hw.status = jc.SparkFunButton.CLICKED
        for t in (0.2, 0.3, 0.4):
            self.poll(t)
        self.d.press.assert_called_once_with("next")

    def test_a_dropped_bit_while_held_isnt_a_second_press(self):
        self.poll(0)
        self.hw.status = jc.SparkFunButton.PRESSED
        self.poll(0.1)
        self.hw.reads = [0]  # one read with the "pressed" bit lost
        self.poll(0.2)
        self.poll(0.3)
        self.d.press.assert_called_once_with("next")

    def test_presses_after_a_release_still_work(self):
        self.poll(0)
        for start in (1, 2, 3):
            self.hw.status = jc.SparkFunButton.PRESSED
            self.poll(start)
            self.hw.status = jc.SparkFunButton.CLICKED
            self.poll(start + 0.1)
            self.poll(start + 0.2)
            self.poll(start + 0.3)
        self.assertEqual(self.d.press.call_count, 3)
        self.hw.status = jc.SparkFunButton.CLICKED  # a quick tap, between two polls
        self.poll(4)
        self.assertEqual(self.d.press.call_count, 4)

    def test_ignored_presses_are_logged_once_a_minute(self):
        self.poll(0)
        with self.assertLogs(jc.LOG, "INFO") as logs:
            for t in (1, 2, 3, 70):
                self.hw.reads = [jc.SparkFunButton.PRESSED, 0]
                self.poll(t)
        self.d.press.assert_not_called()
        self.assertEqual(len(logs.output), 2)
        self.assertIn("ignored 1 press not there", logs.output[0])
        self.assertIn("ignored 3 presses", logs.output[1])

    def test_presses_are_logged_with_what_was_read(self):
        self.poll(0)
        self.hw.status = jc.SparkFunButton.CLICKED
        with self.assertLogs(jc.LOG, "INFO") as logs:
            self.poll(0.1)
        self.assertIn("Button next: tapped between polls (status 0x02, then 0x02)", logs.output[0])

    def test_steady_mode_ignores_the_clicked_latch(self):
        self.button.taps = False
        self.poll(0)
        self.hw.status = jc.SparkFunButton.CLICKED  # noise set the latch, or a very quick tap
        self.poll(0.1)
        self.d.press.assert_not_called()
        self.assertEqual(self.hw.status, 0)  # still cleared

    def test_steady_mode_needs_the_press_still_held(self):
        self.button.taps = False
        self.poll(0)
        self.hw.reads = [jc.SparkFunButton.PRESSED, jc.SparkFunButton.CLICKED]  # let go too soon
        self.poll(0.1)
        self.d.press.assert_not_called()
        self.hw.status = 0
        self.poll(0.2)
        self.poll(0.3)
        self.hw.status = jc.SparkFunButton.PRESSED  # a proper press
        self.poll(0.4)
        self.d.press.assert_called_once_with("next")

    def test_led_flashes_on_press(self):
        self.poll(0)
        self.hw.status = jc.SparkFunButton.CLICKED
        self.poll(0.1)
        self.assertEqual(self.hw.led, 255)
        self.poll(0.1 + jc.LED_FLASH_S + 0.01)
        self.assertEqual(self.hw.led, 0)

    def test_no_flash_when_flash_is_zero(self):
        self.button.led_flash = 0
        self.poll(0)
        self.hw.status = jc.SparkFunButton.CLICKED
        self.poll(0.1)
        self.d.press.assert_called_once_with("next")
        self.assertEqual(self.hw.led, 0)

    def test_reconnects_after_dropping_off_the_bus(self):
        self.poll(0)
        self.assertTrue(self.button.online)
        self.hw.fail = True
        self.poll(1)
        self.assertFalse(self.button.online)
        self.hw.fail = False
        self.poll(1.5)  # still backing off
        self.assertFalse(self.button.online)
        self.poll(2.1)
        self.assertTrue(self.button.online)

    def test_backoff_grows_while_missing(self):
        self.hw.connected = False
        self.poll(0)
        self.poll(1)
        self.poll(3)
        self.assertEqual(self.button._retry_at, 7)  # pylint: disable=protected-access


class HoldToRebootTest(unittest.TestCase):
    def setUp(self):
        self.hw = {"previous": FakeQwiicButton(), "next": FakeQwiicButton()}
        self.buttons = [
            jc.SparkFunButton(0x6F, "previous", button_factory=lambda b, a: self.hw["previous"],
                              sleep=lambda s: None),
            jc.SparkFunButton(0x6E, "next", button_factory=lambda b, a: self.hw["next"],
                              sleep=lambda s: None),
        ]
        self.reboots = []
        self.reboot_result = True
        self.combo = jc.HoldToReboot.from_settings(
            self.buttons, jc.DEFAULT_CONTROLS, reboot=self.reboot)
        self.d = mock.Mock()
        self.now = 0
        self.run_for(0.1)  # both connect, released

    def reboot(self):
        self.reboots.append(self.now)
        return self.reboot_result

    def hold(self, *names):
        for name, hw in self.hw.items():
            hw.status = jc.SparkFunButton.PRESSED if name in names else 0

    def run_for(self, seconds, step=0.05):
        end = self.now + seconds
        while self.now < end:
            self.now = round(self.now + step, 3)
            for button in self.buttons:
                button.poll(1, self.d, self.now)
            self.combo.update(self.now)

    def test_holding_both_for_six_seconds_restarts(self):
        self.hold("previous", "next")
        self.run_for(5.9)
        self.assertEqual(self.reboots, [])
        self.run_for(0.2)
        self.assertEqual(len(self.reboots), 1)
        self.run_for(10)  # still held: only once
        self.assertEqual(len(self.reboots), 1)

    def test_leds_blink_while_held(self):
        self.hold("previous", "next")
        seen = set()
        for _ in range(20):
            self.run_for(0.1)
            seen.add(self.hw["next"].led)
        self.assertEqual(seen, {0, 255})
        self.hold()
        self.run_for(0.5)
        self.assertEqual(self.hw["next"].led, 0)

    def test_with_leds_off_nothing_lights_but_the_restart_still_works(self):
        for button in self.buttons:
            button.led_flash = button.led_idle = 0
        self.hold("previous", "next")
        seen = set()
        for _ in range(65):
            self.run_for(0.1)
            seen.update(hw.led for hw in self.hw.values())
        self.assertEqual(seen, {0})
        self.assertEqual(len(self.reboots), 1)

    def test_letting_go_early_cancels(self):
        self.hold("previous", "next")
        self.run_for(4)
        self.hold("next")
        self.run_for(0.2)
        self.hold("previous", "next")
        self.run_for(4)  # the count starts again
        self.assertEqual(self.reboots, [])

    def test_one_button_alone_does_nothing(self):
        self.hold("next")
        self.run_for(10)
        self.assertEqual(self.reboots, [])

    def test_a_button_held_since_startup_must_be_released_first(self):
        for hw in self.hw.values():
            hw.status = jc.SparkFunButton.PRESSED
        combo = jc.HoldToReboot(self.buttons, 6, reboot=self.reboot)
        self.combo = combo
        self.run_for(10)
        self.assertEqual(self.reboots, [])  # stuck buttons: no reboot loop
        self.hold()
        self.run_for(0.2)
        self.hold("previous", "next")
        self.run_for(6.1)
        self.assertEqual(len(self.reboots), 1)

    def test_after_a_failed_restart_let_go_and_try_again(self):
        self.reboot_result = False
        self.hold("previous", "next")
        self.run_for(10)
        self.assertEqual(len(self.reboots), 1)
        self.hold()
        self.run_for(0.2)
        self.hold("previous", "next")
        self.run_for(6.1)
        self.assertEqual(len(self.reboots), 2)

    def test_settings(self):
        self.assertIsNone(jc.HoldToReboot.from_settings(
            self.buttons, jc.merge(jc.DEFAULT_CONTROLS, {"reboot_hold_s": 0})))
        self.assertIsNone(jc.HoldToReboot.from_settings(self.buttons[:1], jc.DEFAULT_CONTROLS))
        combo = jc.HoldToReboot.from_settings(
            self.buttons, jc.merge(jc.DEFAULT_CONTROLS, {"reboot_hold_s": 3}))
        self.assertEqual(combo.hold_s, 3)

    def test_reboot_command(self):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            self.assertTrue(jc.reboot_pi())
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0], ["sudo", "-n", "/usr/bin/systemctl", "reboot"])
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr="not allowed")
            self.assertFalse(jc.reboot_pi())


class FakeSeesaw:
    INPUT_PULLUP = 2

    def __init__(self):
        self.position = 0
        self.button_up = True
        self.fail = False
        self.reads = []  # if set, the next position reads return these instead

    def pin_mode(self, pin, mode):
        pass

    def encoder_position(self):
        if self.fail:
            raise OSError("Remote I/O error")
        if self.reads:
            return self.reads.pop(0)
        return self.position

    def digital_read(self, pin):
        return self.button_up


class SeesawEncoderTest(unittest.TestCase):
    def setUp(self):
        self.hw = FakeSeesaw()
        self.d = mock.Mock()

    def encoder(self, **kwargs):
        return jc.SeesawEncoder(0x36, seesaw_factory=lambda bus, addr: self.hw, **kwargs)

    def test_clockwise_turns_volume_up(self):
        enc = self.encoder()
        enc.poll(1, self.d, 0)
        self.hw.position -= 3  # this encoder counts clockwise as negative
        self.assertTrue(enc.poll(1, self.d, 0.1))
        self.d.turn.assert_called_once_with(3)

    def test_invert(self):
        enc = self.encoder(invert=True)
        enc.poll(1, self.d, 0)
        self.hw.position -= 3
        enc.poll(1, self.d, 0.1)
        self.d.turn.assert_called_once_with(-3)

    def test_press_plays_or_pauses_once(self):
        enc = self.encoder()
        enc.poll(1, self.d, 0)
        self.hw.button_up = False
        for t in (0.1, 0.2, 0.3):
            enc.poll(1, self.d, t)
        self.hw.button_up = True
        enc.poll(1, self.d, 0.4)
        self.d.press.assert_called_once_with("playpause")

    def test_contact_bounce_is_ignored(self):
        enc = self.encoder()
        enc.poll(1, self.d, 0)
        for t, up in ((1.00, False), (1.02, True), (1.04, False), (1.06, True)):
            self.hw.button_up = up
            enc.poll(1, self.d, t)
        self.assertEqual(self.d.press.call_count, 1)

    def test_movement_from_before_connecting_is_ignored(self):
        self.hw.position = 40
        enc = self.encoder()
        enc.poll(1, self.d, 0)
        enc.poll(1, self.d, 0.1)
        self.d.turn.assert_not_called()

    def test_a_knob_left_alone_sends_nothing(self):
        enc = self.encoder()
        for t in range(100):
            self.assertFalse(enc.poll(1, self.d, t / 10))
        self.d.turn.assert_not_called()

    def test_a_garbled_reading_is_not_a_turn(self):
        enc = self.encoder()
        enc.poll(1, self.d, 0)
        self.hw.reads = [-16777216, 0]  # one bad read, then the true position again
        enc.poll(1, self.d, 0.1)
        enc.poll(1, self.d, 0.2)
        self.d.turn.assert_not_called()

    def test_a_turn_after_a_garbled_reading_still_counts(self):
        enc = self.encoder()
        enc.poll(1, self.d, 0)
        self.hw.reads = [99999, -2]
        enc.poll(1, self.d, 0.1)
        enc.poll(1, self.d, 0.2)
        self.d.turn.assert_called_once_with(2)

    def test_after_the_encoder_restarts_it_counts_on_from_its_new_position(self):
        enc = self.encoder()
        self.hw.position = 500
        enc.poll(1, self.d, 0)
        self.hw.position = 0  # the encoder restarted
        for t in (0.1, 0.2, 0.3):
            enc.poll(1, self.d, t)
        self.d.turn.assert_not_called()
        self.hw.position = -1
        enc.poll(1, self.d, 0.4)
        self.d.turn.assert_called_once_with(1)


class FakeBus:
    def __init__(self, present):
        self.present = present

    def write_quick(self, address):
        if address not in self.present:
            raise OSError("nack")

    def read_byte(self, address):
        raise OSError("nack")

    def close(self):
        pass


class FindBusTest(unittest.TestCase):
    def test_picks_the_bus_with_most_devices(self):
        buses = {1: set(), 3: {0x36}, 11: {0x36, 0x6F, 0x6E}}
        with tempfile.TemporaryDirectory() as tmp:
            for n in buses:
                open(os.path.join(tmp, "i2c-%d" % n), "w").close()
            found = jc.find_bus(
                [0x36, 0x6F, 0x6E],
                smbus_factory=lambda n: FakeBus(buses[n]),
                devices_glob=os.path.join(tmp, "i2c-*"),
            )
        self.assertEqual(found, 11)

    def test_skips_a_bus_that_answers_at_every_address(self):
        # What a Pi 4 does: bus 20 (HDMI, nothing plugged in) acknowledges everything
        everything = set(range(0x03, 0x78))
        buses = {20: everything, 21: everything, 22: {0x36, 0x6F, 0x5B}}
        with tempfile.TemporaryDirectory() as tmp:
            for n in buses:
                open(os.path.join(tmp, "i2c-%d" % n), "w").close()
            found = jc.find_bus(
                [0x36, 0x6F, 0x5B],
                smbus_factory=lambda n: FakeBus(buses[n]),
                devices_glob=os.path.join(tmp, "i2c-*"),
                sysfs=os.path.join(tmp, "sys"),
            )
        self.assertEqual(found, 22)

    def test_skips_the_pis_hdmi_buses(self):
        buses = {20: {0x36, 0x6F, 0x5B}, 22: {0x36, 0x6F, 0x5B}}
        with tempfile.TemporaryDirectory() as tmp:
            for n in buses:
                open(os.path.join(tmp, "i2c-%d" % n), "w").close()
            # /sys/class/i2c-adapter/i2c-20/device/driver -> .../brcmstb-i2c
            device = os.path.join(tmp, "sys", "i2c-20", "device")
            os.makedirs(device)
            os.makedirs(os.path.join(tmp, "drivers", "brcmstb-i2c"))
            os.symlink(os.path.join(tmp, "drivers", "brcmstb-i2c"),
                       os.path.join(device, "driver"))
            found = jc.find_bus(
                [0x36, 0x6F, 0x5B],
                smbus_factory=lambda n: FakeBus(buses[n]),
                devices_glob=os.path.join(tmp, "i2c-*"),
                sysfs=os.path.join(tmp, "sys"),
            )
        self.assertEqual(found, 22)

    def test_none_when_nothing_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "i2c-1"), "w").close()
            found = jc.find_bus(
                [0x36], smbus_factory=lambda n: FakeBus(set()),
                devices_glob=os.path.join(tmp, "i2c-*"),
            )
        self.assertIsNone(found)


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.hw = FakeSeesaw()
        self.encoder = jc.SeesawEncoder(0x36, seesaw_factory=lambda bus, addr: self.hw)
        self.controls = jc.merge(jc.DEFAULT_CONTROLS, {})
        self.finder = mock.Mock(return_value=11)
        self.controller = jc.Controller(
            [self.encoder], mock.Mock(), self.controls,
            bus_finder=self.finder, clock=lambda: self.now,
        )

    def test_finds_bus_and_polls_faster_after_activity(self):
        self.assertEqual(self.controller.step(), 0.04)
        self.assertEqual(self.controller.bus, 11)
        self.hw.position = 1
        self.assertEqual(self.controller.step(), 0.01)
        self.now = 5
        self.assertEqual(self.controller.step(), 0.04)

    def test_looks_for_the_bus_again_when_everything_drops_off(self):
        self.controller.step()
        self.hw.fail = True
        self.now = 1
        self.controller.step()
        self.finder.return_value = 13
        self.now = 40
        self.controller.step()
        self.assertEqual(self.controller.bus, 13)

    def test_configured_bus_is_used_as_is(self):
        self.controls["i2c_bus"] = 3
        self.controller.step()
        self.assertEqual(self.controller.bus, 3)
        self.finder.assert_not_called()

    def test_gives_up_eventually(self):
        self.hw.fail = True
        self.controller.step()
        self.now = self.controls["give_up_after_s"] + 1
        self.assertTrue(self.controller.gave_up())


class SettingsTest(unittest.TestCase):
    def test_merges_with_defaults(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"sonos_room": "Den", "controls": {"encoder": {"volume_step": 5}}}, f)
        try:
            settings, controls = jc.load_settings(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(settings["sonos_room"], "Den")
        self.assertEqual(controls["encoder"]["volume_step"], 5)
        self.assertEqual(controls["encoder"]["button_pin"], 24)
        self.assertEqual(controls["i2c_bus"], "auto")

    def test_addresses(self):
        self.assertEqual(jc.parse_address("0x36"), 0x36)
        self.assertEqual(jc.parse_address(54), 54)
        self.assertEqual(jc.parse_address("54"), 54)

    def test_builds_devices(self):
        controls = jc.merge(jc.DEFAULT_CONTROLS, {
            "buttons": [{"type": "seesaw", "address": "0x3A", "pin": 18, "action": "next"}]
        })
        devices = jc.build_devices(controls)
        self.assertIsInstance(devices[0], jc.SeesawEncoder)
        self.assertIsInstance(devices[1], jc.SeesawButton)

    def test_leds_false_turns_every_button_led_off(self):
        controls = jc.merge(jc.DEFAULT_CONTROLS, {
            "leds": False, "led_idle": 40,
            "buttons": [{"address": "0x6F", "action": "previous"},
                        {"type": "seesaw", "address": "0x3A", "pin": 18, "action": "next",
                         "led_pin": 12}],
        })
        _, sparkfun, seesaw = jc.build_devices(controls)
        self.assertEqual((sparkfun.led_idle, sparkfun.led_flash), (0, 0))
        self.assertIsNone(seesaw.led_pin)

    def test_low_sensitivity_makes_buttons_wait_for_a_steady_press(self):
        controls = jc.merge(jc.DEFAULT_CONTROLS, {"button_sensitivity": "low"})
        buttons = jc.build_devices(controls)[1:]
        self.assertEqual([(b.confirm_s, b.taps) for b in buttons], [(0.05, False)] * 2)
        normal = jc.build_devices(jc.DEFAULT_CONTROLS)[1]
        self.assertEqual((normal.confirm_s, normal.taps), (0.02, True))
        with self.assertRaises(ValueError):
            jc.build_devices(jc.merge(jc.DEFAULT_CONTROLS, {"button_sensitivity": "high"}))

    def test_rejects_unknown_button_type(self):
        controls = jc.merge(jc.DEFAULT_CONTROLS, {
            "buttons": [{"type": "magic", "address": 1, "action": "next"}]
        })
        with self.assertRaises(ValueError):
            jc.build_devices(controls)


class SonosTest(unittest.TestCase):
    def test_room_follows_room_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            sonos = jc.Sonos("http://api:5005/", "Living Room", 1, state_dir=tmp)
            self.assertEqual(sonos.room, "Living Room")
            with open(os.path.join(tmp, "room"), "w", encoding="utf-8") as f:
                f.write("Kids Room\n")
            self.assertEqual(sonos.room, "Kids Room")

    def test_url_quotes_room(self):
        sonos = jc.Sonos("http://api:5005", "Ryan & Kim/Den", 1)
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"status":"success"}'
        with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(sonos.get("next"), {"status": "success"})
        urlopen.assert_called_once_with("http://api:5005/Ryan%20%26%20Kim%2FDen/next", timeout=1)


if __name__ == "__main__":
    unittest.main()
