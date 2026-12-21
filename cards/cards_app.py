#!/usr/bin/env python3
"""Jukebox card maker: a small web app on the home network.

Find music on Spotify, collect it as cards, print them on A4, and (next) write them with the
jukebox's card reader. Open http://<pi>.local:8090 on a phone or computer.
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

import print_sheet  # noqa: E402  pylint: disable=wrong-import-position
import spotify  # noqa: E402  pylint: disable=wrong-import-position
from store import Store  # noqa: E402  pylint: disable=wrong-import-position

LOG = logging.getLogger("jukebox-cards")
STATIC = os.path.join(HERE, "static")


def load_settings(path):
    defaults = {"port": 8090, "market": "GB"}
    try:
        with open(path, encoding="utf-8") as f:
            section = json.load(f).get("cards") or {}
    except (OSError, ValueError, AttributeError):
        section = {}
    return {**defaults, **section}


class CardMaker:
    def __init__(self, state_dir, settings, spotify_factory=spotify.Spotify, http=None):
        self.dir = os.path.join(state_dir, "cards")
        self.art_dir = os.path.join(self.dir, "art")
        os.makedirs(self.art_dir, exist_ok=True)
        self.credentials_file = os.path.join(state_dir, "spotify.json")
        self.settings = settings
        self.store = Store(os.path.join(self.dir, "cards.db"))
        self.spotify_factory = spotify_factory
        self.http = http  # aiohttp session for artwork and short links
        self.spotify = None
        self._load_credentials()

    # --- Spotify credentials ---

    def _load_credentials(self):
        try:
            with open(self.credentials_file, encoding="utf-8") as f:
                creds = json.load(f)
            self.spotify = self.spotify_factory(creds["client_id"], creds["client_secret"],
                                                market=self.settings.get("market"))
        except (OSError, ValueError, KeyError, TypeError):
            self.spotify = None

    async def save_credentials(self, client_id, client_secret):
        client_id, client_secret = (client_id or "").strip(), (client_secret or "").strip()
        if not client_id or not client_secret:
            raise spotify.SpotifyError("Enter both the client ID and the client secret")
        candidate = self.spotify_factory(client_id, client_secret,
                                         market=self.settings.get("market"))
        await candidate._get_token()  # pylint: disable=protected-access  # checks they work
        tmp = self.credentials_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"client_id": client_id, "client_secret": client_secret}, f)
        os.replace(tmp, self.credentials_file)
        if self.spotify is not None:
            await self.spotify.close()
        self.spotify = candidate

    def need_spotify(self):
        if self.spotify is None:
            raise spotify.SpotifyError("Add your Spotify app's client ID and secret in Settings "
                                       "first")
        return self.spotify

    # --- cards ---

    def art_path(self, card_id):
        return os.path.join(self.art_dir, "%d.jpg" % card_id)

    async def fetch_art(self, card):
        path = self.art_path(card["id"])
        if not card.get("art_url") or self.http is None:
            return
        try:
            async with self.http.get(card["art_url"]) as response:
                if response.status != 200:
                    raise OSError("HTTP %d" % response.status)
                data = await response.read()
            image = Image.open(io.BytesIO(data)).convert("RGB")
            tmp = path + ".tmp"
            image.save(tmp, "JPEG", quality=92)
            os.replace(tmp, path)
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("Couldn't fetch the picture for card %d: %s", card["id"], err)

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

    async def add(self, text):
        kind, spotify_id = await self.resolve(text)
        details = await self.need_spotify().card(kind, spotify_id)
        duplicate = bool(self.store.find_uri(details["uri"]))
        card = self.store.add(details)
        await self.fetch_art(card)
        return card, duplicate

    async def import_playlist(self, text):
        kind, spotify_id = await self.resolve(text)
        if kind != "playlist":
            raise spotify.SpotifyError("That isn't a playlist link")
        client = self.need_spotify()
        name, uris = await client.playlist_items(spotify_id)
        added, skipped = [], 0
        for uri in uris:
            if self.store.find_uri(uri):
                skipped += 1  # already a card: importing again adds only the new ones
                continue
            item_kind, item_id = spotify.parse_link(uri)
            try:
                card = self.store.add(await client.card(item_kind, item_id))
            except spotify.SpotifyError as err:
                LOG.warning("Skipping %s from the playlist: %s", uri, err)
                continue
            await self.fetch_art(card)
            added.append(card)
        return name, added, skipped

    async def make_album(self, card_id):
        card = self.store.get(card_id)
        if card is None or not card.get("album_uri"):
            raise spotify.SpotifyError("Only a track card can become its album")
        kind, spotify_id = spotify.parse_link(card["album_uri"])
        card = self.store.replace_music(card_id, await self.need_spotify().card(kind, spotify_id))
        await self.fetch_art(card)
        return card

    def sheet_cards(self, card_ids):
        """The cards to print, read here: SQLite is only used from the event loop's thread."""
        cards = [self.store.get(i) for i in card_ids]
        return [dict(c, art=self.art_path(c["id"])) for c in cards if c]

    @staticmethod
    def render_sheet(cards):
        out = io.BytesIO()
        print_sheet.render(cards, out)
        return out.getvalue()


def card_json(card):
    return {k: card[k] for k in ("id", "kind", "uri", "title", "subtitle", "tracks", "status",
                                 "number", "album_uri")}


def make_app(maker):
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
        return web.json_response({"ok": True, "spotify": maker.spotify is not None})

    @routes.get("/api/settings")
    async def get_settings(_request):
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
            return web.json_response({"results": []})
        try:
            return web.json_response({"results": await maker.need_spotify().search(query)})
        except spotify.SpotifyError as err:
            return error(str(err))

    @routes.get("/api/cards")
    async def list_cards(_request):
        return web.json_response({"cards": [card_json(c) for c in maker.store.all()]})

    @routes.post("/api/cards")
    async def add_card(request):
        body = await request.json()
        try:
            if body.get("import"):
                name, added, skipped = await maker.import_playlist(body.get("link", ""))
                return web.json_response({"playlist": name, "added": len(added),
                                          "skipped": skipped})
            card, duplicate = await maker.add(body.get("link") or body.get("uri") or "")
        except spotify.SpotifyError as err:
            return error(str(err))
        return web.json_response({"card": card_json(card), "duplicate": duplicate})

    @routes.get("/add")
    async def add_from_shortcut(request):
        """For an iOS Shortcut on the share sheet: open /add?link=<shared link>."""
        try:
            card, _ = await maker.add(request.query.get("link", ""))
            raise web.HTTPFound("/#added-%d" % card["id"])
        except spotify.SpotifyError as err:
            raise web.HTTPFound("/#error-" + urllib.parse.quote(str(err))) from err

    @routes.patch("/api/cards/{id}")
    async def edit_card(request):
        body = await request.json()
        number = card_id(request)
        if "status" in body:
            maker.store.set_status(number, body["status"])
        card = maker.store.update(number, body)
        if card is None:
            return error("No such card", 404)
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
        maker.store.delete(number)
        try:
            os.remove(maker.art_path(number))
        except OSError:
            pass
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
        cards = maker.sheet_cards(ids)
        pdf = await asyncio.get_running_loop().run_in_executor(None, maker.render_sheet, cards)
        return web.Response(body=pdf, content_type="application/pdf",
                            headers={"Content-Disposition": 'inline; filename="cards.pdf"'})

    app = web.Application(client_max_size=64 * 1024)
    app.add_routes(routes)
    app.router.add_static("/static/", STATIC)
    return app


async def run(state_dir, settings_file):
    import aiohttp  # pylint: disable=import-outside-toplevel

    settings = load_settings(settings_file)
    async with aiohttp.ClientSession(timeout=spotify.TIMEOUT) as http:
        maker = CardMaker(state_dir, settings, http=http)
        runner = web.AppRunner(make_app(maker), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(settings["port"])).start()
        LOG.info("Card maker on port %s%s", settings["port"],
                 "" if maker.spotify else " (add Spotify credentials in Settings)")
        try:
            await asyncio.Event().wait()
        finally:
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
