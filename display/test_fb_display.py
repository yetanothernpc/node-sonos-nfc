"""Tests for the framebuffer display. Run: python3 -m unittest discover -s display"""

import asyncio
import io
import os
import sys
import tempfile
import types
import urllib.parse
import unittest

from PIL import Image

import fb_display as fb
import run_screen


class FakeLoop:
    """call_later on a clock the test moves forward."""

    def __init__(self):
        self.now = 0.0
        self._timers = []

    def time(self):
        return self.now

    def call_later(self, delay, callback, *args):
        timer = FakeTimer(self.now + delay, callback, args)
        self._timers.append(timer)
        return timer

    def advance(self, seconds):
        end = self.now + seconds
        while True:
            due = [t for t in self._timers if not t.cancelled and t.when <= end]
            if not due:
                break
            timer = min(due, key=lambda t: t.when)
            self._timers.remove(timer)
            self.now = timer.when
            timer.callback(*timer.args)
        self.now = end


class FakeTimer:
    def __init__(self, when, callback, args):
        self.when, self.callback, self.args = when, callback, args
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class FakeFramebuffer:
    def __init__(self, can_blank=True):
        self.frames = []
        self.blanked = False
        self.can_blank = can_blank

    def show(self, image):
        self.frames.append(image)

    def blank(self, off):
        if not self.can_blank:
            return False
        self.blanked = off
        return True

    def close(self, unblank=True):
        if unblank:
            self.blanked = False


class FakeBacklight:
    def __init__(self):
        self.on = None

    def set_power(self, on):
        self.on = on

    def cleanup(self):
        pass


class FakeConsole:
    def restore(self):
        pass


def sonos(**changes):
    data = types.SimpleNamespace(
        status="PLAYING", type="track", raw_trackname="Song", trackname="Song",
        artist="Artist", album="Album", station="", uri="x-sonos:1", image_uri="http://art/1",
        volume=20, repeat="none", shuffle=False, crossfade=False,
        _jukebox_elapsed=0, _jukebox_track_no=1,
    )
    for key, value in changes.items():
        setattr(data, key, value)
    return data


def art(colour=(200, 30, 30)):
    return Image.new("RGB", (640, 640), colour)


class Rgb565Test(unittest.TestCase):
    def test_colours(self):
        image = Image.new("RGB", (4, 1))
        image.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)])
        # little-endian 16-bit values
        self.assertEqual(fb.to_rgb565(image), bytes.fromhex("00f8e0071f00ffff"))


class FramebufferTest(unittest.TestCase):
    def make(self, width, height, bpp, stride):
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.tmp.cleanup)
        sysfs = os.path.join(self.tmp.name, "sys", "fb0")
        os.makedirs(sysfs)
        for name, value in (("virtual_size", f"{width},{height}"),
                            ("bits_per_pixel", str(bpp)), ("stride", str(stride))):
            with open(os.path.join(sysfs, name), "w", encoding="ascii") as f:
                f.write(value + "\n")
        device = os.path.join(self.tmp.name, "fb0")
        with open(device, "wb") as f:
            f.write(b"\0" * stride * height)
        framebuffer = fb.Framebuffer(device, sysfs_root=os.path.join(self.tmp.name, "sys"))
        self.addCleanup(framebuffer.close)
        return framebuffer, device

    def test_32_bit(self):
        framebuffer, device = self.make(2, 1, 32, 8)
        framebuffer.show(Image.new("RGB", (2, 1), (1, 2, 3)))
        with open(device, "rb") as f:
            self.assertEqual(f.read(), bytes([3, 2, 1, 0, 3, 2, 1, 0]))

    def test_padded_rows(self):
        framebuffer, device = self.make(2, 2, 16, 8)  # 4 bytes of pixels + 4 of padding per row
        framebuffer.show(Image.new("RGB", (2, 2), (255, 255, 255)))
        with open(device, "rb") as f:
            self.assertEqual(f.read(), (b"\xff" * 4 + b"\0" * 4) * 2)

    def test_smaller_image_is_centred(self):
        framebuffer, device = self.make(4, 1, 32, 16)
        framebuffer.show(Image.new("RGB", (2, 1), (255, 255, 255)))
        with open(device, "rb") as f:
            data = f.read()
        self.assertEqual(data[:4], b"\0" * 4)
        self.assertEqual(data[4:8], b"\xff\xff\xff\0")

    def test_no_blanking_on_a_plain_file(self):
        framebuffer, _ = self.make(2, 1, 32, 8)
        self.assertFalse(framebuffer.blank(True))

    def test_missing_device(self):
        with self.assertRaises(fb.SonosDisplaySetupError):
            fb.Framebuffer("/nonexistent/fb9")


class ChangeDetectorTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.detector = fb.ChangeDetector(clock=lambda: self.now)

    def observe(self, data, at):
        self.now = at
        return self.detector.observe(data)

    def test_first_sight_is_a_change(self):
        self.assertEqual(self.observe(sonos(), 0), (True, True))

    def test_routine_refresh_is_not(self):
        self.observe(sonos(_jukebox_elapsed=10), 0)
        self.assertEqual(self.observe(sonos(_jukebox_elapsed=70), 60), (False, False))

    def test_volume_and_play_modes_are(self):
        self.observe(sonos(), 0)
        self.assertEqual(self.observe(sonos(volume=25, _jukebox_elapsed=5), 5), (True, False))
        self.assertEqual(self.observe(sonos(volume=25, shuffle=True, _jukebox_elapsed=6), 6),
                         (True, False))

    def test_new_track_and_new_art_are(self):
        self.observe(sonos(), 0)
        self.assertEqual(self.observe(sonos(raw_trackname="Other"), 1), (True, True))
        self.assertEqual(self.observe(sonos(raw_trackname="Other", image_uri="x"), 2),
                         (True, True))

    def test_same_track_again_in_the_queue_is(self):
        self.observe(sonos(_jukebox_track_no=1), 0)
        self.assertEqual(self.observe(sonos(_jukebox_track_no=2, _jukebox_elapsed=1), 1)[0], True)

    def test_restart_is(self):
        self.observe(sonos(_jukebox_elapsed=200), 0)
        self.assertEqual(self.observe(sonos(_jukebox_elapsed=1), 30), (True, False))

    def test_seek_is(self):
        self.observe(sonos(_jukebox_elapsed=10), 0)
        self.assertEqual(self.observe(sonos(_jukebox_elapsed=120), 20), (True, False))

    def test_pause_is(self):
        self.observe(sonos(), 0)
        self.assertEqual(self.observe(sonos(status="PAUSED_PLAYBACK"), 1)[0], True)

    def test_api_errors_are_ignored(self):
        self.observe(sonos(), 0)
        self.assertEqual(self.observe(sonos(status="API error"), 1), (False, False))
        self.assertEqual(self.observe(sonos(_jukebox_elapsed=2), 2), (False, False))


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.loop = FakeLoop()
        self.framebuffer = FakeFramebuffer()
        self.backlight = FakeBacklight()
        self.display = self.make()
        self.addCleanup(self.display.cleanup)

    def make(self, show_details=False, idle=300, **kwargs):
        return fb.DisplayController(
            self.loop, show_details, True, None, False, True, False, "DejaVu Sans Mono",
            settings={"idle_timeout_s": idle, "state_file": kwargs.get("state_file")},
            framebuffer=kwargs.get("framebuffer",
                                                                     self.framebuffer),
            backlight=self.backlight, console=FakeConsole(), clock=self.loop.time,
        )

    @property
    def on(self):
        return self.display.screen_on and self.backlight.on and not self.framebuffer.blanked

    def play(self, data, image=None):
        """What music-screen-api does for a new track."""
        fb.notify_refresh(data)
        self.display.update(None, image or art(), data)

    def test_starts_dark(self):
        self.assertFalse(self.on)

    def test_new_track_shows_its_art(self):
        self.play(sonos())
        self.assertTrue(self.on)
        self.assertEqual(self.framebuffer.frames[-1].getpixel((360, 360)), (200, 30, 30))

    def test_dark_after_five_minutes_of_the_same_track(self):
        data = sonos()
        self.play(data)
        for t in range(60, 300, 60):  # routine refreshes don't count
            self.loop.advance(60)
            data._jukebox_elapsed = t  # pylint: disable=protected-access
            fb.notify_refresh(data)
        self.assertTrue(self.on)
        self.loop.advance(61)
        self.assertFalse(self.on)
        self.assertTrue(self.display.is_showing)  # still "playing" to music-screen-api

    def test_a_change_brings_it_back_with_the_art(self):
        data = sonos()
        self.play(data)
        self.loop.advance(301)
        self.assertFalse(self.on)
        frames = len(self.framebuffer.frames)
        data.volume = 30
        data._jukebox_elapsed = 301  # pylint: disable=protected-access
        fb.notify_refresh(data)
        self.loop.advance(fb.REDRAW_DELAY_S)
        self.assertTrue(self.on)
        self.assertEqual(len(self.framebuffer.frames), frames + 1)
        self.assertEqual(self.framebuffer.frames[-1].getpixel((360, 360)), (200, 30, 30))

    def test_a_restart_brings_it_back(self):
        data = sonos(_jukebox_elapsed=0)
        self.play(data)
        self.loop.advance(400)
        data._jukebox_elapsed = 2  # pylint: disable=protected-access
        fb.notify_refresh(data)
        self.loop.advance(fb.REDRAW_DELAY_S)
        self.assertTrue(self.on)

    def test_a_change_resets_the_five_minutes(self):
        data = sonos()
        self.play(data)
        self.loop.advance(200)
        data.volume = 40
        data._jukebox_elapsed = 200  # pylint: disable=protected-access
        fb.notify_refresh(data)
        self.loop.advance(200)
        self.assertTrue(self.on)
        self.loop.advance(110)
        self.assertFalse(self.on)

    def test_a_new_track_after_going_dark(self):
        self.play(sonos())
        self.loop.advance(301)
        self.play(sonos(raw_trackname="Next", image_uri="http://art/2"), art((10, 200, 10)))
        self.assertTrue(self.on)
        self.assertEqual(self.framebuffer.frames[-1].getpixel((360, 360)), (10, 200, 10))

    def test_pause_goes_dark_and_unpause_comes_back(self):
        data = sonos()
        self.play(data)
        data.status = "PAUSED_PLAYBACK"
        fb.notify_refresh(data)
        self.display.hide_album()
        self.assertFalse(self.on)
        self.loop.advance(fb.REDRAW_DELAY_S * 5)
        self.assertFalse(self.on)  # the change doesn't wake a paused screen
        # music-screen-api on unpause
        data.status = "PLAYING"
        fb.notify_refresh(data)
        self.display.show_album()
        self.display.update(None, art(), data)
        self.assertTrue(self.on)

    def test_idle_off(self):
        self.display.cleanup()
        self.display = self.make(idle=0)
        self.play(sonos())
        self.loop.advance(100000)
        self.assertTrue(self.on)

    def test_without_blanking_the_screen_is_drawn_black(self):
        self.display.cleanup()
        framebuffer = FakeFramebuffer(can_blank=False)
        self.display = self.make(framebuffer=framebuffer)
        self.play(sonos())
        self.loop.advance(301)
        self.assertEqual(framebuffer.frames[-1].getpixel((360, 360)), (0, 0, 0))
        self.assertFalse(self.backlight.on)

    def test_details_view_and_timeout(self):
        self.display.cleanup()
        self.display = fb.DisplayController(
            self.loop, True, True, 10, False, True, False, "DejaVu Sans Mono",
            settings={"idle_timeout_s": 300}, framebuffer=self.framebuffer,
            backlight=self.backlight, console=FakeConsole(), clock=self.loop.time,
        )
        self.play(sonos())
        frame = self.framebuffer.frames[-1]
        self.assertEqual(frame.getpixel((360, 710)), (0, 0, 0))  # text area below the art
        self.assertEqual(frame.getpixel((360, 300)), (200, 30, 30))
        self.loop.advance(11)
        self.assertEqual(self.framebuffer.frames[-1].getpixel((360, 710)), (200, 30, 30))


class RestartTest(unittest.TestCase):
    """Restarting the display (e.g. the nightly update) mustn't light a dark screen."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_file = os.path.join(self.tmp.name, "display.json")
        self.loop = FakeLoop()
        self.framebuffer = FakeFramebuffer()
        self.backlight = FakeBacklight()

    def start(self):
        self.display = ControllerTest.make(self, state_file=self.state_file)
        return self.display

    on = ControllerTest.on

    def play(self, data, image=None):
        ControllerTest.play(self, data, image)

    def test_dark_screen_stays_dark_after_a_restart_for_the_same_music(self):
        data = sonos()
        self.start()
        self.play(data)
        self.loop.advance(301)
        self.assertFalse(self.on)
        self.display.cleanup()
        self.assertFalse(self.on)  # stopping doesn't light it either

        self.start()
        self.play(sonos())  # what music-screen-api does when it starts
        self.assertFalse(self.on)
        # ...and a real change still brings it back
        changed = sonos(volume=35)
        fb.notify_refresh(changed)
        self.loop.advance(fb.REDRAW_DELAY_S)
        self.assertTrue(self.on)
        self.display.cleanup()

    def test_different_music_after_a_restart_is_shown(self):
        self.start()
        self.play(sonos())
        self.loop.advance(301)
        self.display.cleanup()
        self.start()
        self.play(sonos(trackname="New", raw_trackname="New", image_uri="http://art/2"))
        self.assertTrue(self.on)
        self.display.cleanup()

    def test_a_lit_screen_is_lit_again_after_a_restart(self):
        self.start()
        self.play(sonos())
        self.display.cleanup()
        self.start()
        self.play(sonos())
        self.assertTrue(self.on)
        self.display.cleanup()


class CardScreenTest(unittest.TestCase):
    """The "card read" and "card failed" pictures."""

    def setUp(self):
        self.loop = FakeLoop()
        self.framebuffer = FakeFramebuffer()
        self.backlight = FakeBacklight()
        self.display = ControllerTest.make(self)
        self.addCleanup(self.display.cleanup)

    on = ControllerTest.on
    play = ControllerTest.play

    def colour(self):
        return self.framebuffer.frames[-1].getpixel((360, 360))

    def test_splash_shows_while_dark_then_the_new_music_replaces_it(self):
        self.assertTrue(fb.show_card_screen("splash"))
        self.assertTrue(self.on)
        splash = self.framebuffer.frames[-1]
        # Sonos stops for a moment while it loads the card's music: keep the picture up
        self.display.hide_album()
        self.assertTrue(self.on)
        self.assertIs(self.framebuffer.frames[-1], splash)
        self.play(sonos(), art((10, 200, 10)))
        self.assertTrue(self.on)
        self.assertEqual(self.colour(), (10, 200, 10))
        self.loop.advance(20)  # the splash's own timer is gone
        self.assertEqual(self.colour(), (10, 200, 10))

    def test_splash_goes_dark_if_nothing_plays(self):
        fb.show_card_screen("splash")
        self.loop.advance(fb.CARD_SCREENS["splash"][1] + 0.1)
        self.assertFalse(self.on)

    def test_error_stays_up_then_returns_to_the_music(self):
        self.play(sonos(), art((200, 30, 30)))
        fb.show_card_screen("error")
        error = self.framebuffer.frames[-1]
        self.play(sonos(trackname="Other", raw_trackname="Other"), art((1, 2, 3)))
        self.assertIs(self.framebuffer.frames[-1], error)  # not cut short
        self.loop.advance(fb.CARD_SCREENS["error"][1] + 0.1)
        self.assertTrue(self.on)
        self.assertEqual(self.colour(), (1, 2, 3))

    def test_error_while_paused_goes_dark_again(self):
        fb.show_card_screen("error")
        self.assertTrue(self.on)
        self.loop.advance(fb.CARD_SCREENS["error"][1] + 0.1)
        self.assertFalse(self.on)

    def test_unknown_picture(self):
        self.assertFalse(fb.show_card_screen("nope"))

    @staticmethod
    def jpeg(colour):
        buffer = io.BytesIO()
        Image.new("RGB", (100, 100), colour).save(buffer, "JPEG")
        return buffer.getvalue()

    def test_card_maker_picture_stays_up_through_music_until_ended(self):
        self.play(sonos(), art((200, 30, 30)))
        fb.show_screen_image(self.jpeg((0, 0, 250)), 60)
        self.assertEqual(self.colour()[2] > 200, True)
        self.play(sonos(trackname="Other", raw_trackname="Other"), art((1, 2, 3)))
        self.display.hide_album()
        self.loop.advance(30)
        self.assertTrue(self.on)
        self.assertGreater(self.colour()[2], 200)
        fb.end_screen_image()
        self.assertFalse(self.on)  # paused meanwhile: dark again

    def test_card_maker_picture_ends_by_itself(self):
        self.play(sonos(), art((200, 30, 30)))
        fb.show_screen_image(self.jpeg((0, 0, 250)), 5)
        self.loop.advance(5.1)
        self.assertEqual(self.colour(), (200, 30, 30))

    def test_card_maker_picture_time_is_capped_and_junk_refused(self):
        fb.show_screen_image(self.jpeg((0, 0, 250)), 10**9)
        self.loop.advance(fb.MAX_PICTURE_S + 1)
        self.assertFalse(self.on)
        with self.assertRaises(OSError):
            fb.show_screen_image(b"not a picture", 5)


class ComposeTest(unittest.TestCase):
    def test_overlay_and_spotify_code(self):
        fonts = fb.Fonts(fb.find_font("DejaVu Sans Mono"))
        code = Image.new("RGB", (200, 50), (54, 138, 125))
        frame = fb.compose(art(), code, sonos(trackname="A very long track name " * 3), fonts,
                           details=True, show_artist_and_album=True, show_play_state=True,
                           overlay_text=True, show_spotify_code=True)
        self.assertEqual(frame.size, (720, 720))
        self.assertEqual(frame.getpixel((600, 20)), (54, 138, 125))
        self.assertEqual(frame.getpixel((10, 360)), (200, 30, 30))

    def test_wrap(self):
        from PIL import ImageDraw  # pylint: disable=import-outside-toplevel

        draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        font = fb.Fonts(fb.find_font(None)).get(27)
        lines = fb.wrap(draw, "word " * 40, font, 600)
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(draw.textlength(line, font=font) <= 600 for line in lines))


class InstrumentTest(unittest.TestCase):
    def test_reports_refreshes_and_keeps_position(self):
        seen = []

        class SonosData:  # the parts of music-screen-api's class we wrap
            previous_track = "x"

            def set_track_info(self, payload):
                return "id"

            async def refresh(self, payload=None):
                self.set_track_info(payload)

            def set_room(self, room):
                self.room = room

        run_screen.instrument(SonosData, seen.append)
        data = SonosData()
        asyncio.run(data.refresh({"elapsedTime": 42, "trackNo": 3}))
        self.assertEqual(seen, [data])
        self.assertEqual((data._jukebox_elapsed, data._jukebox_track_no), (42, 3))  # pylint: disable=protected-access
        data.set_room("Kitchen")
        self.assertIsNone(data.previous_track)


class LogFileTest(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop("sonos_settings", None)

    def test_old_settings_log_file_is_ignored(self):
        settings = types.ModuleType("sonos_settings")
        settings.log_file = "~/music-screen-api.log"
        sys.modules["sonos_settings"] = settings
        run_screen.quiet_log_file()
        self.assertIsNone(settings.log_file)

    def test_settings_without_log_file_are_left_alone(self):
        settings = types.ModuleType("sonos_settings")
        sys.modules["sonos_settings"] = settings
        run_screen.quiet_log_file()
        self.assertFalse(hasattr(settings, "log_file"))


class CardScreenRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def test_routes(self):
        from aiohttp import web  # pylint: disable=import-outside-toplevel
        from aiohttp.test_utils import TestClient, TestServer  # pylint: disable=import-outside-toplevel

        shown = []

        def show_image(data, seconds):
            if data != b"jpeg":
                raise ValueError("junk")
            shown.append((data, seconds))

        module = types.SimpleNamespace(web=web)
        run_screen.add_card_screen_routes(module, lambda kind: kind == "splash", show_image,
                                          lambda: shown.append("end"))
        async with TestClient(TestServer(module.web.Application())) as client:
            self.assertEqual((await client.get("/splash")).status, 200)
            self.assertEqual((await client.get("/error")).status, 404)
            self.assertEqual((await client.post("/picture?seconds=30", data=b"jpeg")).status, 200)
            self.assertEqual((await client.post("/picture", data=b"junk")).status, 400)
            self.assertEqual((await client.delete("/picture")).status, 200)
        self.assertEqual(shown, [(b"jpeg", 30.0), "end"])

    async def test_the_server_only_listens_to_this_pi(self):
        import socket  # pylint: disable=import-outside-toplevel
        from aiohttp import web  # pylint: disable=import-outside-toplevel

        with socket.socket() as probe:  # a free port
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        module = types.SimpleNamespace(web=web)
        run_screen.add_card_screen_routes(module, lambda kind: True)
        runner = web.AppRunner(module.web.Application())
        await runner.setup()
        site = module.web.TCPSite(runner, "0.0.0.0", port)  # as music-screen-api asks
        await site.start()
        try:
            hosts = {urllib.parse.urlsplit(s.name).hostname for s in runner.sites
                     if s in site._started}  # pylint: disable=protected-access
            self.assertIn("127.0.0.1", hosts)
            self.assertNotIn("0.0.0.0", hosts)
            self.assertTrue(hosts <= set(run_screen.LOCAL_HOSTS))
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
        finally:
            await site.stop()
            await runner.cleanup()


if __name__ == "__main__":
    sys.exit(unittest.main())
