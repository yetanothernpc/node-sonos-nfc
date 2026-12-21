"""Tests for the card maker, against a fake Spotify Web API."""

import io
import json
import os
import sys
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cards_app  # noqa: E402
import spotify  # noqa: E402

ALBUM_ID = "1" * 22
TRACK_ID = "2" * 22
EPISODE_ID = "3" * 22
PLAYLIST_ID = "4" * 22
SHOW_ID = "5" * 22


def jpeg(colour=(200, 30, 30)):
    out = io.BytesIO()
    Image.new("RGB", (640, 640), colour).save(out, "JPEG")
    return out.getvalue()


class FakeSpotify:
    """Just enough of api.spotify.com and accounts.spotify.com, in Spotify's own formats."""

    def __init__(self):
        self.tokens = 0
        self.requests = []
        self.base = None  # set once the server is running

    def image(self, name):
        return [{"url": "%s/img/%s.jpg" % (self.base, name), "width": 640, "height": 640},
                {"url": "%s/img/%s-small.jpg" % (self.base, name), "width": 64, "height": 64}]

    def album(self):
        return {
            "type": "album", "uri": "spotify:album:" + ALBUM_ID, "name": "Songs for Rainy Days",
            "artists": [{"name": "The Woodland Band"}], "images": self.image("album"),
            "tracks": {"items": [{"name": "Track %d" % n} for n in range(1, 51)],
                       "next": "%s/v1/albums/%s/tracks?offset=50" % (self.base, ALBUM_ID)},
        }

    def track(self):
        return {
            "type": "track", "uri": "spotify:track:" + TRACK_ID, "name": "Puddle Jumping",
            "artists": [{"name": "The Woodland Band"}, {"name": "Friends"}],
            "album": {"uri": "spotify:album:" + ALBUM_ID, "name": "Songs for Rainy Days",
                      "images": self.image("album")},
        }

    def episode(self):
        return {
            "type": "episode", "uri": "spotify:episode:" + EPISODE_ID,
            "name": "The Brave Little Penguin", "description": "A penguin learns to swim.",
            "images": self.image("episode"), "show": {"name": "Story Time"},
        }

    def app(self):
        routes = web.RouteTableDef()

        def authorised(request):
            self.requests.append(str(request.rel_url))
            return request.headers.get("Authorization") == "Bearer good-token"

        @routes.post("/api/token")
        async def token(request):
            if request.headers.get("Authorization") != "Basic aWQ6c2VjcmV0":  # id:secret
                return web.json_response({"error": "invalid_client"}, status=400)
            self.tokens += 1
            return web.json_response({"access_token": "good-token", "expires_in": 3600})

        @routes.get("/v1/albums/{id}")
        async def album(request):
            if not authorised(request):
                return web.json_response({}, status=401)
            return web.json_response(self.album())

        @routes.get("/v1/albums/{id}/tracks")
        async def album_tracks(request):
            authorised(request)
            return web.json_response({"items": [{"name": "Track %d" % n} for n in range(51, 56)],
                                      "next": None})

        @routes.get("/v1/tracks/{id}")
        async def track(request):
            authorised(request)
            return web.json_response(self.track())

        @routes.get("/v1/episodes/{id}")
        async def episode(request):
            authorised(request)
            return web.json_response(self.episode())

        @routes.get("/v1/playlists/{id}")
        async def playlist(request):
            authorised(request)
            return web.json_response({
                "type": "playlist", "uri": "spotify:playlist:" + PLAYLIST_ID,
                "name": "Jukebox cards", "images": self.image("playlist"),
                "tracks": {"items": [{"track": self.track()}, {"track": self.episode()},
                                     {"track": None}], "next": None},
            })

        @routes.get("/v1/search")
        async def search(request):
            authorised(request)
            return web.json_response({
                "albums": {"items": [self.album()]},
                "tracks": {"items": [self.track()]},
                "episodes": {"items": [self.episode(), None]},
            })

        @routes.get("/img/{name}")
        async def img(_request):
            return web.Response(body=jpeg(), content_type="image/jpeg")

        app = web.Application()
        app.add_routes(routes)
        return app


class LinkTest(unittest.TestCase):
    def test_links_and_uris(self):
        self.assertEqual(spotify.parse_link(
            "https://open.spotify.com/album/%s?si=abc" % ALBUM_ID), ("album", ALBUM_ID))
        self.assertEqual(spotify.parse_link(
            "Listen to this! https://open.spotify.com/intl-de/track/%s" % TRACK_ID),
            ("track", TRACK_ID))
        self.assertEqual(spotify.parse_link("spotify:episode:" + EPISODE_ID),
                         ("episode", EPISODE_ID))
        self.assertIsNone(spotify.parse_link("https://example.com/album/123"))
        self.assertEqual(spotify.find_short_link("Look https://spotify.link/AbCd12 ok"),
                         "https://spotify.link/AbCd12")


class CardMakerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeSpotify()
        self.spotify_server = TestServer(self.fake.app())
        await self.spotify_server.start_server()
        self.fake.base = str(self.spotify_server.make_url("")).rstrip("/")

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = self.fake.base

        def factory(client_id, client_secret, market="GB"):
            return spotify.Spotify(client_id, client_secret, market=market,
                                   api=base + "/v1", token_url=base + "/api/token")

        import aiohttp  # pylint: disable=import-outside-toplevel
        self.http = aiohttp.ClientSession()
        self.now = 1_000_000.0
        self.maker = cards_app.CardMaker(self.tmp.name, {"market": "GB"},
                                         spotify_factory=factory, http=self.http,
                                         clock=lambda: self.now)
        self.client = TestClient(TestServer(cards_app.make_app(self.maker)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        if self.maker.spotify:
            await self.maker.spotify.close()
        await self.http.close()
        await self.spotify_server.close()
        self.maker.store.close()

    async def connect(self):
        r = await self.client.post("/api/settings",
                                   json={"client_id": "id", "client_secret": "secret"})
        self.assertEqual(r.status, 200, await r.text())

    async def add(self, link):
        r = await self.client.post("/api/cards", json={"link": link})
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        return body["card"]

    async def test_needs_credentials_first(self):
        r = await self.client.post("/api/cards", json={"link": "spotify:album:" + ALBUM_ID})
        self.assertEqual(r.status, 400)
        self.assertIn("Settings", (await r.json())["error"])

    async def test_wrong_credentials_are_refused_and_not_saved(self):
        r = await self.client.post("/api/settings",
                                   json={"client_id": "id", "client_secret": "nope"})
        self.assertEqual(r.status, 400)
        self.assertFalse(os.path.exists(self.maker.credentials_file))

    async def test_credentials_are_saved_privately_and_not_shown(self):
        await self.connect()
        self.assertEqual(os.stat(self.maker.credentials_file).st_mode & 0o777, 0o600)
        settings = await (await self.client.get("/api/settings")).json()
        self.assertTrue(settings["spotify"])
        self.assertNotIn("secret", json.dumps(settings))

    async def test_album_card_has_every_track_and_the_art(self):
        await self.connect()
        card = await self.add("https://open.spotify.com/album/%s?si=x" % ALBUM_ID)
        self.assertEqual(card["kind"], "album")
        self.assertEqual(card["uri"], "spotify:album:" + ALBUM_ID)
        self.assertEqual(card["title"], "The Woodland Band")
        self.assertEqual(card["subtitle"], "Songs for Rainy Days")
        self.assertEqual(len(card["tracks"]), 55)  # second page fetched too
        art = await self.client.get("/art/%d.jpg" % card["id"])
        self.assertEqual(art.status, 200)
        self.assertTrue(any("market=GB" in r for r in self.fake.requests))

    async def test_track_card_can_become_its_album(self):
        await self.connect()
        card = await self.add("https://open.spotify.com/track/" + TRACK_ID)
        self.assertEqual(card["title"], "The Woodland Band, Friends")
        self.assertEqual(card["tracks"], ["Puddle Jumping"])
        r = await self.client.post("/api/cards/%d/album" % card["id"])
        album = (await r.json())["card"]
        self.assertEqual(album["id"], card["id"])
        self.assertEqual(album["kind"], "album")
        self.assertEqual(album["uri"], "spotify:album:" + ALBUM_ID)

    async def test_episode_card(self):
        await self.connect()
        card = await self.add("spotify:episode:" + EPISODE_ID)
        self.assertEqual((card["title"], card["subtitle"]),
                         ("Story Time", "The Brave Little Penguin"))
        self.assertEqual(card["tracks"], ["A penguin learns to swim."])

    async def test_a_whole_podcast_is_explained(self):
        await self.connect()
        r = await self.client.post("/api/cards",
                                   json={"link": "https://open.spotify.com/show/" + SHOW_ID})
        self.assertIn("episode", (await r.json())["error"])

    async def test_not_a_link(self):
        await self.connect()
        r = await self.client.post("/api/cards", json={"link": "hello"})
        self.assertIn("Share", (await r.json())["error"])

    async def test_duplicates_are_flagged(self):
        await self.connect()
        await self.add("spotify:album:" + ALBUM_ID)
        r = await self.client.post("/api/cards", json={"link": "spotify:album:" + ALBUM_ID})
        self.assertTrue((await r.json())["duplicate"])

    async def test_playlist_import_skips_what_is_already_there(self):
        await self.connect()
        await self.add("spotify:track:" + TRACK_ID)
        link = "https://open.spotify.com/playlist/" + PLAYLIST_ID
        r = await self.client.post("/api/cards", json={"link": link, "import": True})
        body = await r.json()
        self.assertEqual((body["playlist"], body["added"], body["skipped"]),
                         ("Jukebox cards", 1, 1))
        r = await self.client.post("/api/cards", json={"link": link, "import": True})
        self.assertEqual((await r.json())["added"], 0)

    async def test_search(self):
        await self.connect()
        results = (await (await self.client.get("/api/search?q=rain")).json())["results"]
        self.assertEqual([r["kind"] for r in results], ["album", "track", "episode"])
        self.assertTrue(results[0]["thumb"].endswith("-small.jpg"))

    async def test_edit_print_numbers_and_pdf(self):
        await self.connect()
        first = await self.add("spotify:album:" + ALBUM_ID)
        second = await self.add("spotify:episode:" + EPISODE_ID)
        r = await self.client.patch("/api/cards/%d" % first["id"],
                                    json={"subtitle": "Rainy Days", "tracks": ["One", "Two"]})
        self.assertEqual((await r.json())["card"]["tracks"], ["One", "Two"])

        r = await self.client.post("/api/print", json={"ids": [second["id"], first["id"]]})
        url = (await r.json())["url"]
        cards = (await (await self.client.get("/api/cards")).json())["cards"]
        numbers = {c["id"]: (c["status"], c["number"]) for c in cards}
        self.assertEqual(numbers[first["id"]], ("printed", 1))  # numbered in the order added
        self.assertEqual(numbers[second["id"]], ("printed", 2))

        pdf = await self.client.get(url)
        self.assertEqual(pdf.content_type, "application/pdf")
        self.assertTrue((await pdf.read()).startswith(b"%PDF"))

        # printing again keeps the numbers
        await self.client.post("/api/print", json={"ids": [first["id"]]})
        again = (await (await self.client.get("/api/cards")).json())["cards"]
        self.assertEqual({c["id"]: c["number"] for c in again}[first["id"]], 1)

    async def test_share_sheet_link(self):
        await self.connect()
        r = await self.client.get("/add?link=spotify:episode:" + EPISODE_ID,
                                  allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertTrue(r.headers["Location"].startswith("/#added-"))
        r = await self.client.get("/add?link=nonsense", allow_redirects=False)
        self.assertTrue(r.headers["Location"].startswith("/#error-"))

    async def test_delete(self):
        await self.connect()
        card = await self.add("spotify:album:" + ALBUM_ID)
        await self.client.delete("/api/cards/%d" % card["id"])
        self.assertEqual((await (await self.client.get("/api/cards")).json())["cards"], [])
        self.assertEqual((await self.client.get("/art/%d.jpg" % card["id"])).status, 404)

    # --- Spotify's data is only cached, never kept for good ---

    def stored_columns(self):
        return [r[1] for r in self.maker.store.db.execute("PRAGMA table_info(cards)")]

    async def test_only_the_link_and_status_are_kept_for_good(self):
        self.assertEqual(sorted(self.stored_columns()), sorted(
            ["id", "kind", "uri", "status", "number", "card_uid", "added", "printed", "written"]))

    async def test_cached_details_and_art_expire_and_are_fetched_again(self):
        await self.connect()
        card = await self.add("spotify:album:" + ALBUM_ID)
        art = self.maker.art_path(card["id"])
        self.assertTrue(os.path.exists(art))
        fetches = len([r for r in self.fake.requests if "/albums/" in r])

        self.now += 8 * 24 * 3600
        self.maker.expire()
        self.assertFalse(self.maker.store.get(card["id"])["has_details"])
        self.assertFalse(os.path.exists(art))

        # Needed again (the list, or printing): fetched fresh
        cards = (await (await self.client.get("/api/cards")).json())["cards"]
        self.assertEqual(cards[0]["subtitle"], "Songs for Rainy Days")
        self.assertTrue(os.path.exists(art))
        self.assertGreater(len([r for r in self.fake.requests if "/albums/" in r]), fetches)

    async def test_edits_are_kept_longer_but_not_for_good(self):
        await self.connect()
        card = await self.add("spotify:album:" + ALBUM_ID)
        await self.client.patch("/api/cards/%d" % card["id"], json={"subtitle": "Rain"})
        self.now += 8 * 24 * 3600
        self.maker.expire()
        self.assertEqual(self.maker.store.get(card["id"])["subtitle"], "Rain")
        self.now += 30 * 24 * 3600
        self.maker.expire()
        self.assertFalse(self.maker.store.get(card["id"])["has_details"])

    async def test_written_cards_keep_details_only_a_day(self):
        await self.connect()
        card = await self.add("spotify:album:" + ALBUM_ID)
        self.maker.store.mark_written(card["id"], "04AABBCC")
        self.now += 25 * 3600
        self.maker.expire()
        stored = self.maker.store.get(card["id"])
        self.assertFalse(stored["has_details"])
        self.assertEqual((stored["uri"], stored["card_uid"]),
                         ("spotify:album:" + ALBUM_ID, "04AABBCC"))

    async def test_stray_art_files_are_removed(self):
        stray = os.path.join(self.maker.art_dir, "99.jpg")
        with open(stray, "wb") as f:
            f.write(jpeg())
        self.maker.expire()
        self.assertFalse(os.path.exists(stray))

    async def test_index_page(self):
        r = await self.client.get("/")
        self.assertIn("Jukebox cards", await r.text())


class SheetTest(unittest.TestCase):
    def test_renders_without_art_and_with_odd_text(self):
        import print_sheet  # pylint: disable=import-outside-toplevel
        out = io.BytesIO()
        print_sheet.render([
            {"number": 1, "title": "A" * 80, "subtitle": "", "tracks": [], "art": None},
            {"number": None, "title": "X", "subtitle": "Y", "tracks": ["t"] * 200,
             "art": "/nonexistent.jpg"},
            {"number": 3, "title": "Ünïcödé 🎵", "subtitle": "Café", "tracks": ["Ça va"],
             "art": None},
            {"number": 4, "title": "Next page", "subtitle": "", "tracks": ["One"], "art": None},
        ], out)
        self.assertTrue(out.getvalue().startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
