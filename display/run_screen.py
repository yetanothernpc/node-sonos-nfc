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


def main(argv):
    screen_dir = os.path.abspath(argv[1] if len(argv) > 1 else os.getcwd())
    script = os.path.join(screen_dir, "go_sonos_highres.py")
    if not os.path.isfile(script):
        sys.exit(f"music-screen-api not found: no {script}")

    # music-screen-api finds its images through sys.path[0], so it must come first
    sys.path[:0] = [screen_dir, HERE]
    os.chdir(screen_dir)

    import fb_display  # pylint: disable=import-outside-toplevel

    sys.modules["display_controller"] = fb_display
    try:
        import sonos_user_data  # pylint: disable=import-outside-toplevel
    except ImportError:
        pass  # e.g. no sonos_settings.py yet: go_sonos_highres.py explains what to do
    else:
        instrument(sonos_user_data.SonosData, fb_display.notify_refresh)
    # go_sonos_highres.py uses asyncio.get_event_loop(), which picks this one up
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    exit_on_crash(loop, fb_display.cleanup_all)
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main(sys.argv)
