"""Tests for the old-timing screen setup: config.txt edits and the panel's setup commands."""

import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import screen_init  # noqa: E402  pylint: disable=wrong-import-position
import screen_timing as st  # noqa: E402  pylint: disable=wrong-import-position

CONFIG = """# For more options and information see
dtparam=i2c_arm=off
dtparam=audio=on
dtoverlay=vc4-kms-v3d
max_framebuffers=2

[cm5]
dtoverlay=dwc2,dr_mode=host

[all]
enable_uart=1
dtoverlay=vc4-kms-dpi-hyperpixel4sq
"""


class ScreenTimingTest(unittest.TestCase):
    def test_old_timing(self):
        text = st.apply(CONFIG, "old")
        lines = text.splitlines()
        self.assertIn("#jukebox-screen-timing# dtoverlay=vc4-kms-dpi-hyperpixel4sq", lines)
        self.assertFalse(any(st.HYPERPIXEL.match(line) for line in lines))
        added = lines[lines.index(st.START):]
        self.assertEqual(added[1], "[all]")
        self.assertIn("dtoverlay=vc4-kms-dpi-generic", added)
        self.assertIn("dtparam=clock-frequency=35113500", added)
        self.assertIn("dtparam=pixclk-invert", added)
        self.assertIn(st.BUTTONS_BUS, added)
        self.assertEqual(added[-2:], ["dtoverlay=", st.END])  # later dtparams go to the base
        self.assertEqual(st.current(text), "old")
        self.assertTrue(all(len(line) <= 80 for line in lines))

    def test_old_timing_with_todays_clock_edge(self):
        text = st.apply(CONFIG, "old-normal-edge")
        self.assertNotIn("pixclk-invert", text)
        self.assertEqual(st.current(text), "old-normal-edge")

    def test_back_to_standard_restores_the_file(self):
        self.assertEqual(st.apply(st.apply(CONFIG, "old"), "standard"), CONFIG)
        self.assertEqual(st.current(CONFIG), "standard")

    def test_switching_and_repeating_change_nothing_else(self):
        once = st.apply(CONFIG, "old")
        self.assertEqual(st.apply(once, "old"), once)
        switched = st.apply(once, "old-normal-edge")
        self.assertEqual(switched.count(st.START), 1)
        self.assertEqual(st.apply(switched, "old"), once)
        self.assertEqual(st.apply(CONFIG, "standard"), CONFIG)

    def test_the_old_timing_matches_the_old_driver(self):
        # dpi_timings=720 0 15 15 15 720 0 10 10 10 0 0 0 60 0 35113500 6
        params = dict(re.findall(r"(\w[\w-]*)=(\d+)", " ".join(st.OLD_TIMING)))
        self.assertEqual([params[k] for k in ("hactive", "hfp", "hsync", "hbp")],
                         ["720", "15", "15", "15"])
        self.assertEqual([params[k] for k in ("vactive", "vfp", "vsync", "vbp")],
                         ["720", "10", "10", "10"])
        self.assertEqual(params["clock-frequency"], "35113500")

    def test_refuses_a_config_without_the_hyperpixel(self):
        with self.assertRaises(ValueError):
            st.apply("dtoverlay=vc4-kms-v3d\n", "old")
        with self.assertRaises(ValueError):
            st.apply(CONFIG, "fast")
        self.assertIsNone(st.current("dtoverlay=vc4-kms-v3d\n"))

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(CONFIG)
            self.assertEqual(st.main(["uses-old-timing", "--config", path]), 1)
            self.assertEqual(st.main(["old", "--config", path]), 0)
            self.assertEqual(st.main(["uses-old-timing", "--config", path]), 0)
            backups = [n for n in os.listdir(tmp) if n.startswith("config.txt.before-screen")]
            self.assertEqual(len(backups), 1)
            with open(os.path.join(tmp, backups[0]), encoding="utf-8") as f:
                self.assertEqual(f.read(), CONFIG)
            self.assertEqual(st.main(["standard", "--config", path]), 0)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), CONFIG)
            self.assertEqual(st.main(["old", "--config", os.path.join(tmp, "missing")]), 1)


class PanelSetupTest(unittest.TestCase):
    def test_the_commands_are_the_kernel_drivers_then_wake_up(self):
        words = [w for w in screen_init.COMMANDS if w is not screen_init.WAIT]
        self.assertEqual(len(words), 254)
        self.assertEqual(words[:5], [0x0ff, 0x1ff, 0x198, 0x106, 0x104])
        self.assertEqual(screen_init.COMMANDS[-6:],
                         [0x011, 0x100, None, 0x029, 0x100, None])  # sleep out, display on
        self.assertTrue(all(0 <= w < 0x200 for w in words))

    def test_one_word_is_nine_bits_msb_first_read_on_the_rising_clock(self):
        pins = {screen_init.CS: True, screen_init.MOSI: False, screen_init.CLK: True}
        read, events = [], []

        def write(pin, high):
            if pin == screen_init.CLK and high and not pins[pin]:
                self.assertFalse(pins[screen_init.CS])  # selected while clocking
                read.append(int(pins[screen_init.MOSI]))
            pins[pin] = high
            events.append((pin, high))

        screen_init.send([0x1a5], write, sleep=lambda s: None)
        self.assertEqual(read, [1, 1, 0, 1, 0, 0, 1, 0, 1])
        self.assertEqual(events[0], (screen_init.CS, False))
        self.assertEqual(events[-1], (screen_init.CS, True))

    def test_main_drives_the_pins_and_leaves_them_pulled_up(self):
        import types  # pylint: disable=import-outside-toplevel
        from unittest import mock  # pylint: disable=import-outside-toplevel

        enum = types.SimpleNamespace
        line = types.ModuleType("gpiod.line")
        line.Value = enum(ACTIVE="high", INACTIVE="low")
        line.Direction = enum(INPUT="in", OUTPUT="out")
        line.Bias = enum(PULL_UP="up", DISABLED="none")
        log = []

        class Lines:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                log.append("released")

            def set_value(self, offset, value):
                log.append((offset, value))

            def reconfigure_lines(self, config):
                log.append(config)

        class Chip:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def line_offset_from_id(self, name):
                if self.path.endswith("0"):
                    raise OSError(2, "not here")
                return int(name[4:])

        gpiod = types.ModuleType("gpiod")
        gpiod.line = line
        gpiod.Chip = Chip
        gpiod.LineSettings = lambda **kw: kw
        gpiod.request_lines = lambda path, consumer, config: (log.append((path, config)), Lines())[1]
        with mock.patch.dict(sys.modules, {"gpiod": gpiod, "gpiod.line": line}), \
                mock.patch.object(screen_init.glob, "glob", return_value=["/dev/gpiochip0", "/dev/gpiochip1"]), \
                mock.patch.object(screen_init.time, "sleep"):
            self.assertEqual(screen_init.main(), 0)
        self.assertEqual(log[0][0], "/dev/gpiochip1")
        self.assertEqual(list(log[0][1]), [(18, 26, 27)])
        writes = [e for e in log if isinstance(e, tuple) and isinstance(e[0], int)]
        self.assertEqual(len([w for w in writes if w[0] == 27 and w[1] == "high"]), 254 * 9)
        self.assertEqual(log[-2][(18, 27)]["bias"], "up")
        self.assertEqual(log[-1], "released")

    def test_waits(self):
        slept = []
        screen_init.send([None], lambda pin, high: self.fail("wrote"), sleep=slept.append)
        self.assertEqual(slept, [screen_init.WAIT_S])


if __name__ == "__main__":
    sys.exit(unittest.main())
