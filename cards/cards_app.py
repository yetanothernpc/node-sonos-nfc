#!/usr/bin/env python3
"""Jukebox card maker: a small web app on the home network.

Find music on Spotify (or download BBC Sounds programmes), collect it as cards, print them on
A4, and write them with the jukebox's card reader. Open http://<pi>.local:8090 on a phone or computer.
"""

import asyncio
import io
import json
import logging
import os
import sys
import urllib.parse

from aiohttp import web
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import downloads  # noqa: E402  pylint: disable=wrong-import-position
import jukebox  # noqa: E402  pylint: disable=wrong-import-position
import print_sheet  # noqa: E402  pylint: disable=wrong-import-position
import spotify  # noqa: E402  pylint: disable=wrong-import-position
import writer  # noqa: E402  pylint: disable=wrong-import-position
from store import Store  # noqa: E402  pylint: disable=wrong-import-position

LOG = logging.getLogger("jukebox-cards")
STATIC = os.path.join(HERE, "static")
# yt-dlp, for BBC Sounds downloads: in its own virtual environment (deploy/install.sh)
YTDLP = os.path.join(os.path.dirname(HERE), ".venv-downloads", "bin", "yt-dlp")


def load_settings(path):
    defaults = {"port": 8090, "market": "GB", "display_api": "http://127.0.0.1:8080",
                "card_writer_port": 8091, "sonos_http_api": "http://127.0.0.1:5005",
                "ytdlp": YTDLP}
    try:
        with open(path, encoding="utf-8") as f:
            everything = json.load(f)
        section = everything.get("cards") or {}
        # shared with the card reader program and the display
        shared = {k: everything[k] for k in ("display_api", "card_writer_port", "sonos_http_api")
                  if k in everything}
    except (OSError, ValueError, AttributeError):
        section, shared = {}, {}
    return {**defaults, **shared, **section}


class CardMaker:
    def __init__(self, state_dir, settings, spotify_factory=spotify.Spotify, http=None,
                 clock=None):
        self.dir = os.path.join(state_dir, "cards")
        self.art_dir = os.path.join(self.dir, "art")
        os.makedirs(self.art_dir, exist_ok=True)
        self.credentials_file = os.path.join(state_dir, "spotify.json")
        self.settings = settings
        self.store = Store(os.path.join(self.dir, "cards.db"), **({"clock": clock} if clock else {}))
        self.spotify_factory = spotify_factory
        self.http = http  # aiohttp session for artwork and short links
        self.spotify = None
        self.writer = None  # a writer.WriterSession, once there's a web session to talk with
        self.downloads = downloads.Downloader(
            os.path.join(state_dir, "media"),
            settings.get("ytdlp") or YTDLP, http=http)
        self._load_credentials()

    def make_writer(self, http):
        port = int(self.settings.get("port", 8090))
        reader = writer.ReaderControl(
            http, "http://127.0.0.1:%d/writer" % int(self.settings["card_writer_port"]),
            "http://127.0.0.1:%d/api/writer/event" % port)
        display = (self.settings.get("display_api") or "").rstrip("/")
        screen = writer.ScreenControl(http, display + "/picture" if display else "")
        buttons = writer.ButtonsFile(os.environ.get("JUKEBOX_RUNTIME_DIR"),
                                     "http://127.0.0.1:%d/api/writer/button" % port)
        self.writer = writer.WriterSession(self, reader, screen, buttons)

    # --- Spotify credentials ---

    def _credentials_stamp(self):
        try:
            info = os.stat(self.credentials_file)
            return (info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    def _load_credentials(self):
        """Read spotify.json: written by the Settings page, or by hand."""
        self._stamp = self._credentials_stamp()
        try:
            with open(self.credentials_file, encoding="utf-8") as f:
                creds = json.load(f)
            client_id = str(creds["client_id"]).strip()
            client_secret = str(creds["client_secret"]).strip()
            if not client_id or not client_secret:
                raise ValueError("empty")
            self.spotify = self.spotify_factory(client_id, client_secret,
                                                market=self.settings.get("market"))
        except OSError:
            self.spotify = None
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            LOG.warning("%s needs a client_id and a client_secret (%s)", self.credentials_file,
                        err)
            self.spotify = None

    def check_credentials_file(self):
        """Pick up spotify.json if it was edited by hand since it was read."""
        if self._credentials_stamp() == self._stamp:
            return
        old = self.spotify
        self._load_credentials()
        LOG.info("Read new Spotify credentials from %s", self.credentials_file)
        if old is not None:
            asyncio.ensure_future(old.close())

    async def save_credentials(self, client_id, client_secret):
        client_id, client_secret = (client_id or "").strip(), (client_secret or "").strip()
        if not client_id or not client_secret:
            raise spotify.SpotifyError("Enter both the client ID and the client secret")
        candidate = self.spotify_factory(client_id, client_secret,
                                         market=self.settings.get("market"))
        try:
            await candidate._get_token()  # pylint: disable=protected-access  # checks they work
        except BaseException:
            await candidate.close()
            raise
        tmp = self.credentials_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"client_id": client_id, "client_secret": client_secret}, f)
        os.replace(tmp, self.credentials_file)
        self._stamp = self._credentials_stamp()
        if self.spotify is not None:
            await self.spotify.close()
        self.spotify = candidate

    def need_spotify(self):
        self.check_credentials_file()
        if self.spotify is None:
            raise spotify.SpotifyError("Add your Spotify app's client ID and secret in Settings "
                                       "first")
        return self.spotify

    # --- cards ---

    def art_path(self, card_id):
        return os.path.join(self.art_dir, "%d.jpg" % card_id)

    async def fetch_art(self, card_id, art_url):
        path = self.art_path(card_id)
        if not art_url or self.http is None:
            return
        try:
            async with self.http.get(art_url) as response:
                if response.status != 200:
                    raise OSError("HTTP %d" % response.status)
                data = await response.read()
            image = Image.open(io.BytesIO(data)).convert("RGB")
            tmp = path + ".tmp"
            image.save(tmp, "JPEG", quality=92)
            os.replace(tmp, path)
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("Couldn't fetch the picture for card %d: %s", card_id, err)

    async def refresh(self, card_id):
        """Fetch Spotify's details for a card into the temporary cache."""
        card = self.store.get(card_id)
        if card is None or card["kind"] == "local":  # a download's details are ours to keep
            return card
        kind, spotify_id = spotify.parse_link(card["uri"])
        details = await self.need_spotify().card(kind, spotify_id)
        self.store.save_details(card_id, details)
        await self.fetch_art(card_id, details.get("art_url"))
        return self.store.get(card_id)

    async def with_details(self, cards):
        """Fill in details missing from the cache, a few at a time."""
        self.check_credentials_file()
        missing = [c["id"] for c in cards if not c["has_details"]]
        if missing and self.spotify is not None:
            limit = asyncio.Semaphore(4)

            async def one(card_id):
                async with limit:
                    try:
                        await self.refresh(card_id)
                    except spotify.SpotifyError as err:
                        LOG.warning("Couldn't fetch card %d from Spotify: %s", card_id, err)

            await asyncio.gather(*(one(i) for i in missing))
            cards = [self.store.get(c["id"]) for c in cards]
        return [c for c in cards if c]

    def expire(self):
        """Delete Spotify's data that has been kept as long as allowed."""
        expired = self.store.expired_details()
        self.store.drop_details(expired)
        for card_id in expired:
            self._remove_art(card_id)
        # artwork with nothing left referring to it (e.g. after a crash)
        cached = {c["id"] for c in self.store.all() if c["has_details"]}
        for name in os.listdir(self.art_dir):
            stem = name.split(".")[0]
            if not stem.isdigit() or int(stem) not in cached:
                self._remove_art(None, os.path.join(self.art_dir, name))
        if expired:
            LOG.info("Deleted cached Spotify data for %d card(s)", len(expired))

    def _remove_art(self, card_id, path=None):
        try:
            os.remove(path or self.art_path(card_id))
        except OSError:
            pass

    async def resolve(self, text):
        """(kind, id) from whatever was pasted or shared."""
        found = spotify.parse_link(text)
        if not found:
            short = spotify.find_short_link(text)
            if short and self.http is not None:
                try:
                    found = spotify.parse_link(await spotify.resolve_short_link(short, self.http)
                                               or "")
                except Exception:  # pylint: disable=broad-except
                    found = None
        if not found:
            raise spotify.SpotifyError("That doesn't look like a Spotify link. In Spotify, use "
                                       "Share → Copy link")
        return found

    async def _add_uri(self, kind, spotify_id):
        details = await self.need_spotify().card(kind, spotify_id)
        duplicate = bool(self.store.find_uri(details["uri"]))
        card_id = self.store.add(details["kind"], details["uri"])
        self.store.save_details(card_id, details)
        await self.fetch_art(card_id, details.get("art_url"))
        return self.store.get(card_id), duplicate

    async def add(self, text):
        if downloads.find_series(text):
            return await self.add_download(text, self.downloads.download_series)
        if downloads.find_link(text):
            return await self.add_download(text)
        return await self._add_uri(*await self.resolve(text))

    async def add_download(self, text, download=None):
        """Download a BBC Sounds programme (or all of a programme's episodes, as an album) and
        make a card that plays the copy on the Pi."""
        try:
            details = await (download or self.downloads.download)(text)
        except downloads.DownloadError as err:
            LOG.warning("Download of %s failed: %s", text.strip()[:200], err)
            raise
        existing = self.store.find_uri(details["uri"])
        if existing:  # downloaded again: refresh that card rather than make another
            card_id = existing[0]["id"]
        else:
            card_id = self.store.add(details["kind"], details["uri"])
        self.store.save_details(card_id, details)
        await self.fetch_art(card_id, details.get("art_url"))
        LOG.info("Downloaded %s for card %d", details["uri"], card_id)
        await self.reindex()
        return self.store.get(card_id), bool(existing)

    async def reindex(self):
        """Ask Sonos to look through its music library again, so it knows the new download's
        title and artwork when its card plays."""
        if self.http is None:
            return
        url = (self.settings.get("sonos_http_api") or "http://127.0.0.1:5005").rstrip("/")
        try:
            async with self.http.get(url + "/reindex") as response:
                if response.status != 200:
                    raise OSError("HTTP %d" % response.status)
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("Couldn't ask Sonos to update its music library: %s", err)

    def delete(self, card_id):
        card = self.store.get(card_id)
        self.store.delete(card_id)
        self._remove_art(card_id)
        if card and card["kind"] == "local":
            self.downloads.remove(card["uri"])

    async def import_playlist(self, text):
        kind, spotify_id = await self.resolve(text)
        if kind != "playlist":
            raise spotify.SpotifyError("That isn't a playlist link")
        name, uris = await self.need_spotify().playlist_items(spotify_id)
        added, skipped = 0, 0
        for uri in uris:
            if self.store.find_uri(uri):
                skipped += 1  # already a card: importing again adds only the new ones
                continue
            try:
                await self._add_uri(*spotify.parse_link(uri))
                added += 1
            except spotify.SpotifyError as err:
                LOG.warning("Skipping %s from the playlist: %s", uri, err)
        return name, added, skipped

    async def make_album(self, card_id):
        card = self.store.get(card_id)
        if card is not None and card["kind"] == "track" and not card["album_uri"]:
            card = await self.refresh(card_id)
        if card is None or card["kind"] != "track" or not card["album_uri"]:
            raise spotify.SpotifyError("Only a track card can become its album")
        album_uri = card["album_uri"]
        self.store.set_music(card_id, "album", album_uri)
        self._remove_art(card_id)
        return await self.refresh(card_id)

    async def sheet_cards(self, card_ids):
        """The cards to print, with fresh-enough details. SQLite stays on this thread.
        Cards not printed yet show the numbers Print would give them, so a preview matches."""
        cards = await self.with_details([c for c in map(self.store.get, card_ids) if c])
        next_number = self.store.next_number()
        sheet = []
        for card in cards:
            if card["number"] is None:
                card = dict(card, number=next_number)
                next_number += 1
            sheet.append(dict(card, art=self.art_path(card["id"])))
        return sheet

    @staticmethod
    def render_sheet(cards):
        out = io.BytesIO()
        print_sheet.render(cards, out)
        return out.getvalue()


def card_json(card):
    return {k: card[k] for k in ("id", "kind", "uri", "title", "subtitle", "tracks", "status",
                                 "number", "album_uri", "has_details", "edited")}


def make_app(maker, box=None):
    """The web app. `box` (a jukebox.Jukebox) adds the Jukebox tab's status and settings."""
    routes = web.RouteTableDef()

    def error(message, status=400):
        return web.json_response({"error": message}, status=status)

    def card_id(request):
        try:
            return int(request.match_info["id"])
        except ValueError as err:
            raise web.HTTPNotFound() from err

    @routes.get("/")
    async def index(_request):
        return web.FileResponse(os.path.join(STATIC, "index.html"))

    @routes.get("/status")
    async def status(_request):
        maker.check_credentials_file()
        return web.json_response({"ok": True, "spotify": maker.spotify is not None})

    @routes.get("/api/settings")
    async def get_settings(_request):
        maker.check_credentials_file()
        client_id = getattr(maker.spotify, "client_id", "") or ""
        return web.json_response({
            "spotify": maker.spotify is not None,
            "client_id": client_id[:6] + "…" if client_id else "",
            "market": maker.settings.get("market"),
        })

    @routes.post("/api/settings")
    async def post_settings(request):
        body = await request.json()
        try:
            await maker.save_credentials(body.get("client_id"), body.get("client_secret"))
        except spotify.SpotifyError as err:
            return error(str(err))
        except Exception as err:  # pylint: disable=broad-except
            return error("Couldn't reach Spotify: %s" % err, 502)
        return web.json_response({"spotify": True})

    @routes.get("/api/search")
    async def search(request):
        query = request.query.get("q", "").strip()
        if not query:
            return web.json_response({"results": [], "next": None})
        try:
            offset = max(0, int(request.query.get("offset", 0)))
        except ValueError:
            offset = 0
        try:
            results, next_offset = await maker.need_spotify().search(
                query, request.query.get("type", "all"), offset)
        except spotify.SpotifyError as err:
            return error(str(err))
        return web.json_response({"results": results, "next": next_offset})

    @routes.get("/api/cards")
    async def list_cards(_request):
        maker.expire()
        cards = await maker.with_details(maker.store.all())
        return web.json_response({"cards": [card_json(c) for c in cards]})

    @routes.post("/api/cards")
    async def add_card(request):
        body = await request.json()
        try:
            if body.get("import"):
                name, added, skipped = await maker.import_playlist(body.get("link", ""))
                return web.json_response({"playlist": name, "added": added,
                                          "skipped": skipped})
            card, duplicate = await maker.add(body.get("link") or body.get("uri") or "")
        except (spotify.SpotifyError, downloads.DownloadError) as err:
            return error(str(err))
        return web.json_response({"card": card_json(card), "duplicate": duplicate})

    @routes.get("/add")
    async def add_from_shortcut(request):
        """For an iOS Shortcut on the share sheet: open /add?link=<shared link>."""
        try:
            card, _ = await maker.add(request.query.get("link", ""))
            raise web.HTTPFound("/#added-%d" % card["id"])
        except (spotify.SpotifyError, downloads.DownloadError) as err:
            raise web.HTTPFound("/#error-" + urllib.parse.quote(str(err))) from err

    @routes.get("/api/downloads")
    async def download_queue(_request):
        """Whether a BBC Sounds download is running, and how many are waiting behind it."""
        loader = maker.downloads
        return web.json_response({"busy": loader.busy, "waiting": loader.waiting})

    @routes.patch("/api/cards/{id}")
    async def edit_card(request):
        body = await request.json()
        number = card_id(request)
        card = maker.store.get(number)
        if card is None:
            return error("No such card", 404)
        if "status" in body:
            maker.store.set_status(number, body["status"])
        if any(k in body for k in ("title", "subtitle", "tracks")):
            try:
                if not card["has_details"]:
                    await maker.refresh(number)
            except spotify.SpotifyError as err:
                return error(str(err))
            maker.store.edit_details(number, body)
        card = maker.store.get(number)
        return web.json_response({"card": card_json(card)})

    @routes.post("/api/cards/{id}/album")
    async def make_album(request):
        try:
            card = await maker.make_album(card_id(request))
        except spotify.SpotifyError as err:
            return error(str(err))
        return web.json_response({"card": card_json(card)})

    @routes.delete("/api/cards/{id}")
    async def delete_card(request):
        number = card_id(request)
        maker.delete(number)
        return web.json_response({"deleted": number})

    @routes.get("/art/{id}.jpg")
    async def art(request):
        path = maker.art_path(card_id(request))
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "max-age=3600"})

    @routes.post("/api/print")
    async def print_cards(request):
        body = await request.json()
        ids = sorted(int(i) for i in body.get("ids") or [])
        if not ids:
            return error("Choose some cards to print")
        maker.store.mark_printed(ids)
        return web.json_response({"url": "/sheet.pdf?ids=" + ",".join(map(str, ids))})

    @routes.get("/sheet.pdf")
    async def sheet(request):
        try:
            ids = [int(i) for i in request.query.get("ids", "").split(",") if i]
        except ValueError as err:
            raise web.HTTPBadRequest() from err
        cards = await maker.sheet_cards(sorted(ids))
        pdf = await asyncio.get_running_loop().run_in_executor(None, maker.render_sheet, cards)
        return web.Response(body=pdf, content_type="application/pdf",
                            headers={"Content-Disposition": 'inline; filename="cards.pdf"'})

    # --- writing cards with the jukebox's reader ---

    def writer_state():
        state = maker.writer.state() if maker.writer else {"active": False}
        if not state["active"]:
            state["waiting"] = len([c for c in maker.store.all() if c["status"] == "printed"])
        state["available"] = maker.writer is not None
        return state

    @routes.get("/api/writer")
    async def get_writer(_request):
        return web.json_response(writer_state())

    @routes.post("/api/writer")
    async def writer_action(request):
        body = await request.json()
        if maker.writer is None:
            return error("Card writing isn't available")
        try:
            await maker.writer.action(str(body.get("action", "")))
        except writer.WriterError as err:
            return error(str(err))
        return web.json_response(writer_state())

    @routes.post("/api/writer/button")
    async def writer_button(request):
        """From the jukebox's buttons (controls/jukebox_controls.py) on this Pi only."""
        if request.remote not in ("127.0.0.1", "::1") or maker.writer is None:
            raise web.HTTPForbidden()
        body = await request.json()
        await maker.writer.button(str(body.get("button", "")))
        return web.json_response(writer_state())

    @routes.post("/api/writer/event")
    async def writer_event(request):
        """From the card reader program on this Pi only."""
        if request.remote not in ("127.0.0.1", "::1") or maker.writer is None:
            raise web.HTTPForbidden()
        return web.json_response(await maker.writer.event(await request.json()))

    if box is not None:
        add_jukebox_routes(routes, box, error)

    app = web.Application(client_max_size=64 * 1024)
    app.add_routes(routes)
    app.router.add_static("/static/", STATIC)
    return app


def add_jukebox_routes(routes, box, error):
    @routes.get("/api/jukebox/status")
    async def jukebox_status(_request):
        return web.json_response(await box.status())

    @routes.get("/api/jukebox/settings")
    async def jukebox_settings(_request):
        try:
            settings = box.settings()
        except (OSError, ValueError) as err:
            return error("Couldn't read the settings: %s" % err, 500)
        return web.json_response({**settings, "presets": await box.presets()})

    @routes.post("/api/jukebox/settings")
    async def save_jukebox_settings(request):
        try:
            restarted = box.save(await request.json())
        except jukebox.SettingsError as err:
            return error(str(err))
        except (OSError, ValueError) as err:
            return error("Couldn't save the settings: %s" % err, 500)
        return web.json_response({"restarted": restarted})

    @routes.post("/api/jukebox/restart")
    async def jukebox_restart(request):
        body = await request.json()
        try:
            box.restart(str(body.get("service", "")))
        except jukebox.SettingsError as err:
            return error(str(err))
        except OSError as err:
            return error("Couldn't ask for the restart: %s" % err, 500)
        return web.json_response({"ok": True})


async def run(state_dir, settings_file):
    import aiohttp  # pylint: disable=import-outside-toplevel

    settings = load_settings(settings_file)
    async with aiohttp.ClientSession(timeout=spotify.TIMEOUT) as http:
        maker = CardMaker(state_dir, settings, http=http)
        maker.make_writer(http)
        box = jukebox.Jukebox(settings_file, os.environ.get("JUKEBOX_RUNTIME_DIR"), state_dir,
                              os.path.dirname(HERE), http=http)
        runner = web.AppRunner(make_app(maker, box), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(settings["port"])).start()
        LOG.info("Card maker on port %s%s", settings["port"], "" if maker.spotify else
                 " (add Spotify credentials in Settings, or in %s)" % maker.credentials_file)

        async def expire_hourly():
            while True:
                try:
                    maker.expire()
                except Exception:  # pylint: disable=broad-except
                    LOG.exception("Couldn't clear old Spotify data")
                await asyncio.sleep(3600)

        expiry = asyncio.ensure_future(expire_hourly())
        try:
            await asyncio.Event().wait()
        finally:
            expiry.cancel()
            await maker.writer.stop("the card maker is stopping")
            if maker.spotify is not None:
                await maker.spotify.close()
            await runner.cleanup()


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    state_dir = os.environ.get("JUKEBOX_STATE_DIR", "/var/lib/jukebox")
    settings_file = os.environ.get("JUKEBOX_SETTINGS",
                                   os.path.join(os.path.dirname(HERE), "usersettings.json"))
    try:
        asyncio.run(run(state_dir, settings_file))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
