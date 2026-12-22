#!/usr/bin/env python3
"""Run music-screen-api with the framebuffer display instead of its Tk window.

    python3 run_screen.py ~/music-screen-api

music-screen-api itself is left untouched, so it can keep updating from upstream: this puts
fb_display in place of its display_controller module, notes the extra track data the screen's
change detection needs (position and track number), then runs go_sonos_highres.py as usual.
"""

import asyncio
import functools
import logging
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def instrument(sonos_data_class, notify):
    """Report every refresh of the Sonos data to `notify`, and keep the track's position."""
    original_set_track_info = sonos_data_class.set_track_info
    original_refresh = sonos_data_class.refresh
    original_set_room = sonos_data_class.set_room

    @functools.wraps(original_set_track_info)
    def set_track_info(self, payload):
        self._jukebox_elapsed = payload.get("elapsedTime")  # pylint: disable=protected-access
        self._jukebox_track_no = payload.get("trackNo")  # pylint: disable=protected-access
        return original_set_track_info(self, payload)

    @functools.wraps(original_refresh)
    async def refresh(self, *args, **kwargs):
        result = await original_refresh(self, *args, **kwargs)
        notify(self)
        return result

    @functools.wraps(original_set_room)
    def set_room(self, room):
        result = original_set_room(self, room)
        self.previous_track = None  # show the new room's music, even if it's the same track
        return result

    sonos_data_class.set_track_info = set_track_info
    sonos_data_class.refresh = refresh
    sonos_data_class.set_room = set_room


# Everything that talks to the display's web server runs on the Pi: the Sonos HTTP API's
# webhook, the NFC program, the card maker, the health check and the updater. "localhost" can
# mean either of these, so listen on both.
LOCAL_HOSTS = ("127.0.0.1", "::1")


class LocalSites:
    """Stands in for aiohttp's TCPSite: the same port, but only on the Pi's own addresses, so
    nothing else on the network can put pictures on the screen or read what's playing."""

    def __init__(self, web, runner, port, **kwargs):
        self.port = port
        self._sites = [(host, web.TCPSite(runner, host, port, **kwargs)) for host in LOCAL_HOSTS]
        self._started = []

    async def start(self):
        for host, site in self._sites:
            try:
                await site.start()
            except OSError as err:
                if host == "127.0.0.1":
                    raise
                logging.getLogger(__name__).info("Not listening on %s: %s", host, err)
                await site.stop()  # forget it, so the runner doesn't wait on it later
                continue
            self._started.append(site)
        logging.getLogger(__name__).info(
            "Display web server on port %s, for this Pi only", self.port)

    async def stop(self):
        for site in self._started:
            await site.stop()
        self._started = []


def add_card_screen_routes(webhook_module, show, show_image=None, end_image=None):
    """Add /splash and /error to music-screen-api's web server, for the NFC program to show
    "card read" and "card failed" pictures, and /picture for the card maker's own pictures
    (POST an image, ?seconds= how long; DELETE to go back to the music). Also keep the server
    to the Pi itself (see LocalSites). Done by wrapping the aiohttp module it uses, so
    music-screen-api itself needn't change."""
    web = webhook_module.web

    async def picture(request):
        if request.method == "DELETE":
            end_image()
            return web.Response(text="ok\n")
        try:
            show_image(await request.read(), float(request.query.get("seconds", 60)))
        except (ValueError, OSError) as err:
            return web.Response(status=400, text="not a picture: %s\n" % err)
        return web.Response(text="ok\n")

    async def handle(request):
        kind = request.match_info["kind"]
        if not show(kind):
            return web.Response(status=404, text="no %s picture\n" % kind)
        return web.Response(text="ok\n")

    class WebWithCardScreens:
        def __getattr__(self, name):
            return getattr(web, name)

        @staticmethod
        def Application(*args, **kwargs):  # pylint: disable=invalid-name
            app = web.Application(*args, **kwargs)
            app.router.add_get("/{kind:splash|error}", handle)
            if show_image is not None:
                app.router.add_post("/picture", picture)
                app.router.add_delete("/picture", picture)
            return app

        @staticmethod
        def TCPSite(runner, host=None, port=8080, **kwargs):  # pylint: disable=invalid-name
            del host  # music-screen-api asks for every address ("0.0.0.0")
            return LocalSites(web, runner, port, **kwargs)

    webhook_module.web = WebWithCardScreens()


def exit_on_crash(loop, cleanup):
    """music-screen-api runs everything in one task: if it dies, the process stays up but the
    screen never changes again (and still answers health checks). Exit instead, so systemd
    starts it afresh."""

    def handler(_loop, context):
        logging.getLogger(__name__).error(
            "music-screen-api crashed, exiting so it is restarted: %s",
            context.get("exception") or context.get("message"),
            exc_info=context.get("exception"),
        )
        try:
            cleanup()
        finally:
            logging.shutdown()
            os._exit(1)  # pylint: disable=protected-access

    loop.set_exception_handler(handler)


def quiet_log_file():
    """Send music-screen-api's logs only to the journal, which keeps itself small.

    Its own log_file has no size limit, and on the prototype it grew to gigabytes.
    A sonos_settings.py copied from an old install may still turn it on.
    """
    try:
        import sonos_settings  # pylint: disable=import-outside-toplevel
    except ImportError:
        return
    if getattr(sonos_settings, "log_file", None):
        logging.getLogger(__name__).info(
            "Ignoring log_file in sonos_settings.py: logs go to the journal"
        )
        sonos_settings.log_file = None


def main(argv):
    screen_dir = os.path.abspath(argv[1] if len(argv) > 1 else os.getcwd())
    script = os.path.join(screen_dir, "go_sonos_highres.py")
    if not os.path.isfile(script):
        sys.exit(f"music-screen-api not found: no {script}")

    # music-screen-api finds its images through sys.path[0], so it must come first
    sys.path[:0] = [screen_dir, HERE]
    os.chdir(screen_dir)

    import fb_display  # pylint: disable=import-outside-toplevel

    quiet_log_file()

    sys.modules["display_controller"] = fb_display
    try:
        import sonos_user_data  # pylint: disable=import-outside-toplevel
    except ImportError:
        pass  # e.g. no sonos_settings.py yet: go_sonos_highres.py explains what to do
    else:
        instrument(sonos_user_data.SonosData, fb_display.notify_refresh)
    try:
        import webhook_handler  # pylint: disable=import-outside-toplevel
    except ImportError:
        pass
    else:
        add_card_screen_routes(webhook_handler, fb_display.show_card_screen,
                               fb_display.show_screen_image, fb_display.end_screen_image)
    # go_sonos_highres.py uses asyncio.get_event_loop(), which picks this one up
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    exit_on_crash(loop, fb_display.cleanup_all)
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main(sys.argv)
