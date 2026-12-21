"""Writing cards with the jukebox's own card reader.

Started from the web app. Steps through every card that has been printed but not written, in
number order. For each one the jukebox's screen shows a little picture of the card and "Hold
card to write". Once it's written, take it off and hold it again: it is read back the way the
jukebox reads a card to play it, and checked.

The card reader program (lib/card_writer.js) does the reading and writing. While a session
runs, it sends every card put on the reader here (event()), and writes whatever link the
answer says. Neither side trusts the other to stay up: the reader's write mode lapses unless
it is renewed (HEARTBEAT_S), and so does the picture on the screen.
"""

import asyncio
import json
import logging
import os
import time

import screens

LOG = logging.getLogger("jukebox-cards")

INTRO_S = 3  # "Let's make some cards!"
TESTED_S = 2.5  # "It works!" before the next card
DONE_S = 6  # "All done!" before the screen goes back to the music
HEARTBEAT_S = 20  # renew write mode and the screen this often
WRITE_MODE_TTL_S = 60
SCREEN_TTL_S = 90
IDLE_STOP_S = 15 * 60  # nobody has touched it for this long: stop

# What the jukebox's buttons do, at the bottom of the screen
FOOTERS = {
    "write": "Back / next button: change card",
    "problem": "Back / next button: change card",
    "overwrite": "Back / next button: change card",
    "written": "Next button: skip the test",
    "test": "Next button: skip the test",
}


class WriterError(Exception):
    """Something to tell the person using the web app."""


class ReaderControl:
    """The card reader program's write mode (lib/card_writer.js), on this Pi."""

    def __init__(self, http, url, callback):
        self.http, self.url, self.callback = http, url, callback

    async def start(self, ttl_s=WRITE_MODE_TTL_S):
        async with self.http.put(self.url, json={"callback": self.callback, "ttl_s": ttl_s},
                                 timeout=3) as response:
            if response.status != 200:
                raise OSError("card reader said %d: %s" % (response.status,
                                                            await response.text()))

    async def stop(self):
        async with self.http.delete(self.url, timeout=3):
            pass


class ScreenControl:
    """The jukebox's screen (display/run_screen.py's /picture)."""

    def __init__(self, http, url):
        self.http, self.url = http, url

    async def show(self, jpeg, seconds=SCREEN_TTL_S):
        if not self.url:
            return
        async with self.http.post(self.url, params={"seconds": str(seconds)}, data=jpeg,
                                  headers={"Content-Type": "image/jpeg"}, timeout=3):
            pass

    async def clear(self):
        if not self.url:
            return
        async with self.http.delete(self.url, timeout=3):
            pass


class ButtonsFile:
    """Tells the jukebox's buttons (controls/jukebox_controls.py) to come here while writing:
    a file in the runtime directory, renewed with each heartbeat, so a card maker that stops
    can't keep the buttons for long."""

    def __init__(self, runtime_dir, url, clock=time.time):
        self.path = os.path.join(runtime_dir, "card-writer.json") if runtime_dir else None
        self.url, self.clock = url, clock

    def claim(self, seconds=WRITE_MODE_TTL_S):
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"url": self.url, "until": self.clock() + seconds}, f)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except OSError as err:
            LOG.warning("Writing cards: the buttons won't help (%s)", err)

    def release(self):
        if self.path:
            try:
                os.remove(self.path)
            except OSError:
                pass


class WriterSession:  # pylint: disable=too-many-instance-attributes
    """One session of writing cards. All on the event loop, like the rest of the app."""

    def __init__(self, maker, reader, screen, buttons=None, clock=time.monotonic):
        self.maker, self.store = maker, maker.store
        self.reader, self.screen = reader, screen
        self.buttons = buttons or ButtonsFile(None, None)
        self.clock = clock
        self.active = False
        self.step = "off"
        self.card = None
        self.heading, self.lines = "", []
        self.queue = []
        self.skipped = set()
        self.written = 0
        self.uid = None  # the card just written, waiting to be tested
        self.overwrite = None  # (card UID that holds other music, what it holds)
        self.allow_overwrite = None  # a card UID it's OK to write over
        self.problem = None
        self.last_activity = clock()
        self._screen = None  # (kind, args) of the current picture, to send again
        self._screen_version = 0
        self._timer = None
        self._heartbeat = None

    # --- what the web app sees ---

    def state(self):
        remaining = [i for i in self.queue if i not in self.skipped
                     and (self.store.get(i) or {}).get("status") == "printed"]
        card = None
        if self.card:
            card = {k: self.card.get(k) for k in ("id", "number", "title", "subtitle", "uri",
                                                  "kind")}
        return {
            "active": self.active,
            "step": self.step,
            "heading": self.heading,
            "lines": self.lines,
            "card": card,
            "written": self.written,
            "remaining": len(remaining),
            "problem": self.problem,
            "can_overwrite": self.step == "overwrite",
            "can_skip_test": self.step in ("written", "test"),
        }

    # --- starting and stopping ---

    def waiting_cards(self):
        return [c for c in self.store.all() if c["status"] == "printed"]

    async def start(self):
        if self.active:
            return
        cards = sorted(self.waiting_cards(), key=lambda c: (c["number"] or 0, c["id"]))
        if not cards:
            raise WriterError("There are no printed cards waiting to be written. Print some "
                              "first.")
        try:
            await self.reader.start()
        except Exception as err:  # pylint: disable=broad-except
            raise WriterError("The card reader isn't answering, so cards can't be written "
                              "right now (%s)" % err) from err
        await self.maker.with_details(cards)  # names and art for the screen
        self.queue = [c["id"] for c in cards]
        self.skipped, self.written = set(), 0
        self.active, self.card = True, None
        self.last_activity = self.clock()
        self.buttons.claim()
        n = len(cards)
        LOG.info("Writing cards: %d to write", n)
        self._set("intro", "Let's make some cards!",
                  ["%d card%s to write" % (n, "" if n == 1 else "s")])
        self._after(INTRO_S, self._next_card)
        self._heartbeat = asyncio.ensure_future(self._keep_alive())

    async def stop(self, reason="stopped"):
        if not self.active:
            return
        LOG.info("Writing cards: %s, %d written", reason, self.written)
        self.active = False
        self.step, self.card = "off", None
        self.heading, self.lines = "", []
        self._cancel_timer()
        if self._heartbeat is not None and self._heartbeat is not asyncio.current_task():
            self._heartbeat.cancel()
        self._heartbeat = None
        self._screen_version += 1  # nothing still on its way may land after this
        self.buttons.release()
        for action in (self.reader.stop, self.screen.clear):
            try:
                await action()
            except Exception as err:  # pylint: disable=broad-except
                LOG.warning("Writing cards: couldn't tidy up (%s)", err)

    async def _keep_alive(self):
        while self.active:
            await asyncio.sleep(HEARTBEAT_S)
            if not self.active:
                return
            if self.clock() - self.last_activity > IDLE_STOP_S:
                await self.stop("nothing happened for a while")
                return
            self.buttons.claim()
            try:
                await self.reader.start()
            except Exception as err:  # pylint: disable=broad-except
                LOG.warning("Writing cards: card reader not answering (%s)", err)
                self.problem = "The card reader isn't answering"
            else:
                if self.problem == "The card reader isn't answering":
                    self.problem = None
            self._send_screen()

    # --- moving through the cards ---

    def _next_card(self):
        self.uid = self.overwrite = self.allow_overwrite = self.problem = None
        for card_id in self.queue:
            card = self.store.get(card_id)
            if card_id in self.skipped or card is None or card["status"] != "printed":
                continue
            self.card = card
            self._set("write", "Hold card to write", [self._position()])
            return
        self.card = None
        if self.written:
            self._set("done", "All done!", ["%d card%s made" % (
                self.written, "" if self.written == 1 else "s")])
        else:
            self._set("done", "Finished", ["No cards were written"])
        self._after(DONE_S, lambda: asyncio.ensure_future(self.stop("finished")))

    def _position(self):
        try:
            return "Card %d of %d" % (self.queue.index(self.card["id"]) + 1, len(self.queue))
        except (ValueError, TypeError):
            return ""

    async def action(self, name):
        """A button in the web app."""
        self.last_activity = self.clock()
        if name == "start":
            await self.start()
        elif name == "stop":
            await self.stop()
        elif not self.active:
            raise WriterError("Card writing isn't on")
        elif name == "skip_card" and self.card is not None:
            self.skipped.add(self.card["id"])
            self._next_card()
        elif name == "skip_test" and self.step in ("written", "test"):
            self._next_card()
        elif name == "overwrite" and self.step == "overwrite":
            self.allow_overwrite = self.overwrite[0]
            self._set("write", "Hold the card again to write over it",
                      ["Take it off first"])
        else:
            raise WriterError("That can't be done right now")

    async def button(self, name):
        """The jukebox's own buttons. Next and previous move between cards; the knob does
        what the screen offers."""
        if not self.active:
            return
        self.last_activity = self.clock()
        step = self.step
        if name == "previous":
            self._previous_card()
        elif step == "intro" or (name == "playpause" and step == "tested"):
            self._cancel_timer()
            self._next_card()
        elif step == "done":
            await self.stop("finished")
        elif name == "next":
            if step in ("written", "test", "tested"):
                self._cancel_timer()
                self._next_card()
            elif self.card is not None:
                self.skipped.add(self.card["id"])
                self._next_card()
        elif name == "playpause" and step == "overwrite":
            await self.action("overwrite")

    def _previous_card(self):
        """Back to the last card before this one that still needs writing."""
        if self.card is None or self.card["id"] not in self.queue:
            return
        earlier = self.queue[:self.queue.index(self.card["id"])]
        for card_id in reversed(earlier):
            card = self.store.get(card_id)
            if card is not None and card["status"] == "printed":
                self._cancel_timer()
                self.skipped.discard(card_id)
                self.uid = self.overwrite = self.allow_overwrite = self.problem = None
                self.card = card
                self._set("write", "Hold card to write", [self._position()])
                return

    # --- the card reader ---

    async def event(self, event):
        """From lib/card_writer.js. Answer quickly: the card is on the reader."""
        if not self.active:
            return {}
        self.last_activity = self.clock()
        kind = event.get("event")
        if kind == "tap":
            return self._tap(event)
        if kind == "written":
            self._written(event)
        elif kind == "off" and self.step == "written" and event.get("uid") == self.uid:
            self._set("test", "Now hold it again to test it", [self._position()])
        return {}

    def _tap(self, event):
        if self.step == "intro":
            self._cancel_timer()
            self._next_card()
        if self.step in ("written", "test"):
            return self._test(event)
        if self.step not in ("write", "overwrite", "problem") or self.card is None:
            return {}  # e.g. "It works!" or "All done!" is showing

        uid, texts = event.get("uid"), event.get("texts") or []
        uri = self.card["uri"]
        if event.get("error"):
            return self._trouble("Couldn't read that card", "Hold it still on the reader")
        if not event.get("formatted", True):
            return self._trouble("This card can't hold music", "Try a different card")
        if not event.get("writable", True):
            return self._trouble("This card is locked", "Try a different card")
        if uri in texts:  # written already, e.g. the reader lost touch just after writing
            self._mark_written(uid)
            return {}
        if texts and uid != self.allow_overwrite:
            other = next((c for t in texts for c in self.store.find_uri(t)), None)
            self.overwrite = (uid, texts)
            if other and other.get("number"):
                lines = ["It's card #%d. Use a new card, or press the knob to write over it" %
                         other["number"]]
            else:
                lines = ["Use a new card, or press the knob to write over it"]
            self._set("overwrite", "This card already has music on it", lines,
                      accent=screens.PROBLEM)
            return {}
        LOG.info("Writing card #%s (%s) to %s", self.card["number"], uri, uid)
        return {"write": uri}

    def _trouble(self, heading, line):
        self.problem = heading
        self._set("problem", heading, [line], accent=screens.PROBLEM)
        return {}

    def _written(self, event):
        if self.card is None or self.step not in ("write", "overwrite", "problem"):
            return
        if event.get("ok"):
            self._mark_written(event.get("uid"))
            return
        reasons = {
            "locked": ("This card is locked", "Try a different card"),
            "not_ndef": ("This card can't hold music", "Try a different card"),
            "too_long": ("This card is too small", "Try a bigger sticker, like an NTAG215"),
        }
        heading, line = reasons.get(event.get("code"), (
            "That didn't work", "Hold the card still and try again"))
        LOG.warning("Writing card #%s failed: %s", self.card["number"],
                    event.get("error") or event.get("texts"))
        self._trouble(heading, line)

    def _mark_written(self, uid):
        self.store.mark_written(self.card["id"], uid)
        self.written += 1
        self.uid = uid
        self.problem = None
        self._set("written", "Written!", ["Take the card off,", "then hold it again to test it"],
                  accent=screens.GOOD)

    def _test(self, event):
        uid, texts = event.get("uid"), event.get("texts") or []
        if event.get("error"):
            self._set(self.step, "Couldn't read that card", ["Hold it still on the reader"],
                      accent=screens.PROBLEM)
            return {}
        if self.card["uri"] in texts:
            LOG.info("Card #%s tested: it works", self.card["number"])
            self._set("tested", "It works!", ["Card #%d is ready to play" % self.card["number"]],
                      big=True)
            self._after(TESTED_S, self._next_card)
        elif uid == self.uid:
            # It read back fine just now, but not this time: write it again
            self.store.set_status(self.card["id"], "printed")
            self.written -= 1
            self._set("write", "That didn't work", ["Hold the card to write it again"],
                      accent=screens.PROBLEM)
        else:
            self._set(self.step, "That's a different card",
                      ["Hold card #%d to test it" % self.card["number"]],
                      accent=screens.PROBLEM)
        return {}

    # --- the screen ---

    def _set(self, step, heading, lines, accent=None, big=False):
        self.step, self.heading, self.lines = step, heading, list(lines)
        if self.card is not None and not big:
            self._screen = ("card", (self.card, self.maker.art_path(self.card["id"]), heading,
                                     tuple(lines), accent, FOOTERS.get(step, "")))
        else:
            colour = screens.GOOD if step == "tested" else screens.BACKGROUND
            self._screen = ("title", (heading, tuple(lines), colour, step == "tested"))
        self._send_screen()

    def _send_screen(self):
        if self._screen is None or not self.active:
            return
        self._screen_version += 1
        asyncio.ensure_future(self._push(self._screen_version, *self._screen))

    async def _push(self, version, kind, args):
        render = screens.card_screen if kind == "card" else screens.title_screen
        try:
            jpeg = await asyncio.get_running_loop().run_in_executor(None, render, *args)
            if version == self._screen_version:  # a newer picture isn't already on its way
                await self.screen.show(jpeg)
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("Writing cards: couldn't show the picture (%s)", err)

    # --- timers ---

    def _after(self, seconds, callback):
        self._cancel_timer()
        self._timer = asyncio.get_running_loop().call_later(seconds, callback)

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
