"""Tests for the card maker, against a fake Spotify Web API."""

import asyncio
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
import writer  # noqa: E402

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
        self.search_limit = 10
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
            if request.match_info["id"] != PLAYLIST_ID:  # e.g. one of Spotify's own
                return web.json_response({"error": {"status": 404}}, status=404)
            return web.json_response({
                "type": "playlist", "uri": "spotify:playlist:" + PLAYLIST_ID,
                "name": "Jukebox cards", "images": self.image("playlist"),
                "tracks": {"items": [{"track": self.track()}, {"track": self.episode()},
                                     {"track": None}], "next": None},
            })

        @routes.get("/v1/search")
        async def search(request):
            authorised(request)
            if int(request.query.get("limit", 20)) > self.search_limit:
                return web.json_response({"error": {"status": 400, "message": "Invalid limit"}},
                                         status=400)
            offset = int(request.query.get("offset", 0))
            more = "https://next.example/" if offset < 20 else None  # three pages
            items = {"album": [self.album()], "track": [self.track()],
                     "episode": [self.episode(), None],
                     "playlist": [{"type": "playlist", "uri": "spotify:playlist:" + PLAYLIST_ID,
                                   "name": "Rainy day songs", "images": self.image("playlist"),
                                   "owner": {"display_name": "Sam"}}, None]}
            return web.json_response({
                kind + "s": {"items": items[kind], "next": more}
                for kind in request.query["type"].split(",")})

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


class AppTestCase(unittest.IsolatedAsyncioTestCase):
    """The card maker web app, talking to a fake Spotify."""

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



class CardMakerTest(AppTestCase):
    async def test_needs_credentials_first(self):
        r = await self.client.post("/api/cards", json={"link": "spotify:album:" + ALBUM_ID})
        self.assertEqual(r.status, 400)
        self.assertIn("Settings", (await r.json())["error"])

    async def test_wrong_credentials_are_refused_and_not_saved(self):
        r = await self.client.post("/api/settings",
                                   json={"client_id": "id", "client_secret": "nope"})
        self.assertEqual(r.status, 400)
        self.assertFalse(os.path.exists(self.maker.credentials_file))

    async def test_credentials_can_be_written_to_the_file_by_hand(self):
        self.assertFalse((await (await self.client.get("/status")).json())["spotify"])
        with open(self.maker.credentials_file, "w", encoding="utf-8") as f:
            json.dump({"client_id": "id", "client_secret": "secret"}, f)
        self.assertTrue((await (await self.client.get("/status")).json())["spotify"])
        card = await self.add("spotify:album:" + ALBUM_ID)
        self.assertEqual(card["subtitle"], "Songs for Rainy Days")
        # changed by hand again: the new ones are used
        with open(self.maker.credentials_file, "w", encoding="utf-8") as f:
            json.dump({"client_id": "id", "client_secret": "nope"}, f)
        r = await self.client.post("/api/cards", json={"link": "spotify:track:" + TRACK_ID})
        self.assertEqual(r.status, 400)
        # a half-finished file is ignored rather than crashing
        with open(self.maker.credentials_file, "w", encoding="utf-8") as f:
            f.write('{"client_id": "id"')
        self.assertFalse((await (await self.client.get("/status")).json())["spotify"])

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

    async def search(self, query):
        body = await (await self.client.get("/api/search?" + query)).json()
        return [r["kind"] for r in body["results"]], body["next"]

    async def test_search(self):
        await self.connect()
        results = (await (await self.client.get("/api/search?q=rain")).json())["results"]
        self.assertEqual([r["kind"] for r in results], ["album", "track", "episode"])
        self.assertTrue(results[0]["thumb"].endswith("-small.jpg"))
        self.assertIn("type=album,track,episode", self.fake.requests[-1])
        self.assertIn("limit=10", self.fake.requests[-1])

    async def test_search_by_kind_and_more_results(self):
        await self.connect()
        self.assertEqual(await self.search("q=rain&type=album"), (["album"], 10))
        self.assertEqual(await self.search("q=rain&type=episode&offset=10"), (["episode"], 20))
        self.assertEqual(await self.search("q=rain&offset=20"),
                         (["album", "track", "episode"], None))  # the last page
        self.assertIn("offset=20", self.fake.requests[-1])
        body = await (await self.client.get("/api/search?q=rain&type=playlist")).json()
        self.assertEqual(body["results"][0]["subtitle"], "Playlist by Sam")
        r = await self.client.get("/api/search?q=rain&type=artist")
        self.assertEqual(r.status, 400)

    async def test_playlists_spotify_will_not_share_say_why(self):
        await self.connect()
        r = await self.client.post("/api/cards", json={"link": "spotify:playlist:" + "9" * 22})
        self.assertEqual(r.status, 400)
        self.assertIn("Playlists made by Spotify", (await r.json())["error"])

    async def test_search_copes_if_spotify_lowers_its_limit(self):
        await self.connect()
        self.fake.search_limit = 5
        self.assertEqual(await self.search("q=rain&type=track"), (["track"], 5))

    async def test_preview_changes_nothing_and_shows_the_numbers_print_would_give(self):
        await self.connect()
        old = await self.add("spotify:track:" + TRACK_ID)
        await self.client.post("/api/print", json={"ids": [old["id"]]})  # becomes #1
        first = await self.add("spotify:album:" + ALBUM_ID)
        second = await self.add("spotify:episode:" + EPISODE_ID)
        sheet = await self.maker.sheet_cards([first["id"], second["id"]])
        self.assertEqual([c["number"] for c in sheet], [2, 3])
        pdf = await self.client.get("/sheet.pdf?ids=%d,%d" % (second["id"], first["id"]))
        self.assertTrue((await pdf.read()).startswith(b"%PDF"))
        for card in (first, second):
            stored = self.maker.store.get(card["id"])
            self.assertEqual((stored["status"], stored["number"]), ("new", None))
        await self.client.post("/api/print", json={"ids": [second["id"], first["id"]]})
        self.assertEqual(self.maker.store.get(first["id"])["number"], 2)  # as previewed
        self.assertEqual(self.maker.store.get(second["id"])["number"], 3)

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

    async def test_edits_count_from_the_last_edit_on_any_card(self):
        """Edit an old card, even a written one, and reprint it weeks later."""
        await self.connect()
        card = await self.add("spotify:album:" + ALBUM_ID)
        await self.client.post("/api/print", json={"ids": [card["id"]]})
        self.maker.store.mark_written(card["id"], "04AABBCC")
        self.now += 20 * 3600  # details nearly a day old
        await self.client.patch("/api/cards/%d" % card["id"], json={"subtitle": "Rain"})
        self.now += 25 * 24 * 3600
        self.maker.expire()
        stored = self.maker.store.get(card["id"])
        self.assertEqual((stored["subtitle"], stored["number"]), ("Rain", 1))
        r = await self.client.post("/api/print", json={"ids": [card["id"]]})  # print again
        self.assertEqual(r.status, 200)
        stored = self.maker.store.get(card["id"])
        self.assertEqual((stored["status"], stored["number"]), ("written", 1))
        self.now += 6 * 24 * 3600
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


class FakeReader:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def start(self, ttl_s=60):
        self.calls.append("start")
        if self.fail:
            raise OSError("connection refused")

    async def stop(self):
        self.calls.append("stop")


class FakeScreen:
    def __init__(self):
        self.shown = []
        self.cleared = 0

    async def show(self, jpeg, seconds=90):
        self.shown.append(jpeg)

    async def clear(self):
        self.cleared += 1


ALBUM_URI = "spotify:album:" + ALBUM_ID
TRACK_URI = "spotify:track:" + TRACK_ID


class WriterTest(AppTestCase):
    """Writing printed cards with the jukebox's reader, through the web app's routes."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        for name, value in (("INTRO_S", 0.01), ("TESTED_S", 0.1), ("DONE_S", 0.6)):
            old = getattr(writer, name)
            setattr(writer, name, value)
            self.addCleanup(setattr, writer, name, old)
        self.reader, self.screen = FakeReader(), FakeScreen()
        self.session = writer.WriterSession(self.maker, self.reader, self.screen)
        self.maker.writer = self.session
        self.addAsyncCleanup(self.session.stop)
        await self.connect()

    async def printed(self, *links):
        cards = [await self.add(link) for link in links]
        r = await self.client.post("/api/print", json={"ids": [c["id"] for c in cards]})
        self.assertEqual(r.status, 200)
        return [self.maker.store.get(c["id"]) for c in cards]

    async def act(self, action, status=200):
        r = await self.client.post("/api/writer", json={"action": action})
        body = await r.json()
        self.assertEqual(r.status, status, body)
        return body

    async def tap(self, uid, texts=(), **extra):
        r = await self.client.post("/api/writer/event",
                                   json={"event": "tap", "uid": uid, "texts": list(texts),
                                         "formatted": True, "writable": True, **extra})
        return await r.json()

    async def send(self, **event):
        r = await self.client.post("/api/writer/event", json=event)
        return await r.json()

    async def state(self):
        return await (await self.client.get("/api/writer")).json()

    async def settle(self, seconds=0.2):
        await asyncio.sleep(seconds)

    async def write_and_test(self, uid, uri):
        self.assertEqual(await self.tap(uid), {"write": uri})
        await self.send(event="written", uid=uid, ok=True, texts=[uri])
        self.assertEqual((await self.state())["step"], "written")
        await self.send(event="off", uid=uid)
        self.assertEqual((await self.state())["step"], "test")
        await self.tap(uid, [uri])
        self.assertEqual((await self.state())["step"], "tested")
        await self.settle()

    async def test_needs_printed_cards(self):
        await self.add(ALBUM_URI)  # added, not printed
        body = await self.act("start", 400)
        self.assertIn("Print some", body["error"])
        self.assertFalse((await self.state())["active"])

    async def test_says_so_when_the_reader_is_not_answering(self):
        await self.printed(ALBUM_URI)
        self.reader.fail = True
        body = await self.act("start", 400)
        self.assertIn("card reader isn't answering", body["error"])

    async def test_writes_and_tests_each_printed_card_in_number_order(self):
        album, track = await self.printed(ALBUM_URI, TRACK_URI)
        done = await self.printed("spotify:episode:" + EPISODE_ID)
        self.maker.store.mark_written(done[0]["id"], "old")  # already written: left out
        self.assertEqual((await self.state())["waiting"], 2)

        state = await self.act("start")
        self.assertEqual((state["step"], state["heading"]), ("intro", "Let's make some cards!"))
        self.assertEqual(state["lines"], ["2 cards to write"])
        await self.settle()
        state = await self.state()
        self.assertEqual((state["step"], state["heading"]), ("write", "Hold card to write"))
        self.assertEqual(state["card"]["number"], album["number"])
        self.assertEqual(state["lines"], ["Card 1 of 2"])

        await self.write_and_test("uid-1", ALBUM_URI)
        self.assertEqual(self.maker.store.get(album["id"])["status"], "written")
        self.assertEqual(self.maker.store.get(album["id"])["card_uid"], "uid-1")
        self.assertEqual((await self.state())["card"]["number"], track["number"])

        await self.write_and_test("uid-2", TRACK_URI)
        state = await self.state()
        self.assertEqual((state["step"], state["heading"]), ("done", "All done!"))
        self.assertEqual(state["lines"], ["2 cards made"])
        await self.settle(0.7)
        self.assertFalse((await self.state())["active"])
        self.assertEqual(self.reader.calls[-1], "stop")
        self.assertEqual(self.screen.cleared, 1)
        self.assertTrue(self.screen.shown)
        for picture in self.screen.shown:
            self.assertEqual(Image.open(io.BytesIO(picture)).size, (720, 720))

    async def test_a_tap_during_the_welcome_goes_straight_to_the_first_card(self):
        await self.printed(ALBUM_URI)
        await self.act("start")
        self.assertEqual(await self.tap("uid-1"), {"write": ALBUM_URI})

    async def test_cards_with_music_on_are_only_written_over_when_asked(self):
        other, = await self.printed(TRACK_URI)
        self.maker.store.mark_written(other["id"], "uid-old")
        await self.printed(ALBUM_URI)
        await self.act("start")
        await self.settle()
        self.assertEqual(await self.tap("uid-old", [TRACK_URI]), {})
        state = await self.state()
        self.assertEqual(state["step"], "overwrite")
        self.assertIn("It plays Songs for Rainy Days", state["lines"][0])
        self.assertTrue(state["can_overwrite"])
        self.assertEqual(await self.tap("uid-old", [TRACK_URI]), {})  # still not
        await self.act("overwrite")
        self.assertEqual(await self.tap("uid-other", ["spotify:track:x"]), {})  # another card
        await self.act("overwrite")
        self.assertEqual(await self.tap("uid-other", ["spotify:track:x"]),
                         {"write": ALBUM_URI})

    async def test_a_card_that_already_has_this_music_counts_as_written(self):
        card, = await self.printed(ALBUM_URI)
        await self.act("start")
        await self.settle()
        self.assertEqual(await self.tap("uid-1", [ALBUM_URI]), {})
        self.assertEqual((await self.state())["step"], "written")
        self.assertEqual(self.maker.store.get(card["id"])["status"], "written")

    async def test_a_failed_test_writes_the_card_again(self):
        card, = await self.printed(ALBUM_URI)
        await self.act("start")
        await self.settle()
        await self.tap("uid-1")
        await self.send(event="written", uid="uid-1", ok=True, texts=[ALBUM_URI])
        await self.send(event="off", uid="uid-1")
        await self.tap("uid-1", [])  # reads back empty
        state = await self.state()
        self.assertEqual((state["step"], state["heading"]), ("write", "That didn't work"))
        self.assertEqual(self.maker.store.get(card["id"])["status"], "printed")
        self.assertEqual(await self.tap("uid-1"), {"write": ALBUM_URI})

    async def test_testing_with_a_different_card_or_a_bad_read_changes_nothing(self):
        card, = await self.printed(ALBUM_URI)
        await self.act("start")
        await self.settle()
        await self.tap("uid-1")
        await self.send(event="written", uid="uid-1", ok=True, texts=[ALBUM_URI])
        await self.send(event="off", uid="uid-1")
        await self.tap("uid-2", ["spotify:track:x"])
        self.assertEqual((await self.state())["heading"], "That's a different card")
        await self.tap("uid-1", error="lost the card")
        self.assertEqual((await self.state())["heading"], "Couldn't read that card")
        self.assertEqual(self.maker.store.get(card["id"])["status"], "written")
        await self.tap("uid-1", [ALBUM_URI])
        self.assertEqual((await self.state())["step"], "tested")

    async def test_problems_say_what_to_do(self):
        await self.printed(ALBUM_URI)
        await self.act("start")
        await self.settle()
        await self.tap("uid-1", writable=False)
        self.assertEqual((await self.state())["heading"], "This card is locked")
        await self.tap("uid-1", formatted=False)
        self.assertEqual((await self.state())["heading"], "This card can't hold music")
        await self.tap("uid-1")
        await self.send(event="written", uid="uid-1", ok=False, code="too_long")
        self.assertEqual((await self.state())["heading"], "This card is too small")
        await self.tap("uid-2")
        await self.send(event="written", uid="uid-2", ok=False, code="failed")
        state = await self.state()
        self.assertEqual((state["heading"], state["step"]), ("That didn't work", "problem"))
        self.assertEqual(await self.tap("uid-2"), {"write": ALBUM_URI})  # try again

    async def test_skipping(self):
        first, second = await self.printed(ALBUM_URI, TRACK_URI)
        await self.act("start")
        await self.settle()
        await self.act("skip_test", 400)  # nothing to test yet
        await self.act("skip_card")
        state = await self.state()
        self.assertEqual(state["card"]["id"], second["id"])
        await self.tap("uid-2")
        await self.send(event="written", uid="uid-2", ok=True, texts=[TRACK_URI])
        await self.act("skip_test")
        self.assertEqual((await self.state())["step"], "done")
        self.assertEqual(self.maker.store.get(first["id"])["status"], "printed")
        self.assertEqual(self.maker.store.get(second["id"])["status"], "written")

    async def test_stop_hands_the_reader_and_screen_back(self):
        await self.printed(ALBUM_URI)
        await self.act("start")
        state = await self.act("stop")
        self.assertFalse(state["active"])
        self.assertEqual(self.reader.calls, ["start", "stop"])
        self.assertEqual(self.screen.cleared, 1)
        self.assertEqual(await self.tap("uid-1"), {})  # a late card does nothing
        await self.act("skip_card", 400)

    async def test_keeps_write_mode_alive_and_stops_when_left_alone(self):
        self.addCleanup(setattr, writer, "HEARTBEAT_S", writer.HEARTBEAT_S)
        writer.HEARTBEAT_S = 0.02
        clock = [0.0]
        self.session.clock = lambda: clock[0]
        await self.printed(ALBUM_URI)
        await self.act("start")
        await asyncio.sleep(0.07)
        self.assertGreaterEqual(self.reader.calls.count("start"), 3)
        self.reader.fail = True
        await asyncio.sleep(0.05)
        self.assertEqual((await self.state())["problem"], "The card reader isn't answering")
        clock[0] += writer.IDLE_STOP_S + 1
        await asyncio.sleep(0.05)
        self.assertFalse((await self.state())["active"])


class ButtonsTest(WriterTest):
    """The jukebox's own buttons while writing: next/back change card, the knob does what the
    screen offers."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.runtime = tempfile.TemporaryDirectory()
        self.addCleanup(self.runtime.cleanup)
        self.session.buttons = writer.ButtonsFile(self.runtime.name, "http://127.0.0.1:1/b")
        self.claim = os.path.join(self.runtime.name, "card-writer.json")

    async def press(self, button):
        r = await self.client.post("/api/writer/button", json={"button": button})
        self.assertEqual(r.status, 200)
        return await r.json()

    async def test_the_buttons_are_claimed_only_while_writing(self):
        await self.printed(ALBUM_URI)
        await self.act("start")
        with open(self.claim, encoding="utf-8") as f:
            claim = json.load(f)
        self.assertEqual(claim["url"], "http://127.0.0.1:1/b")
        self.assertGreater(claim["until"], __import__("time").time() + 30)
        await self.act("stop")
        self.assertFalse(os.path.exists(self.claim))

    async def test_next_and_back_move_between_cards(self):
        first, second, third = await self.printed(
            ALBUM_URI, TRACK_URI, "spotify:episode:" + EPISODE_ID)
        await self.act("start")
        await self.press("next")  # during the welcome: straight to the first card
        self.assertEqual((await self.state())["card"]["id"], first["id"])
        await self.press("next")
        await self.press("next")
        self.assertEqual((await self.state())["card"]["id"], third["id"])
        await self.press("previous")
        state = await self.state()
        self.assertEqual(state["card"]["id"], second["id"])
        self.assertEqual(state["lines"], ["Card 2 of 3"])
        await self.press("previous")
        await self.press("previous")  # nothing before the first
        self.assertEqual((await self.state())["card"]["id"], first["id"])
        await self.press("playpause")  # nothing to do yet: no change
        self.assertEqual((await self.state())["step"], "write")

    async def test_back_skips_cards_already_written(self):
        first, second = await self.printed(ALBUM_URI, TRACK_URI)
        await self.act("start")
        await self.settle()
        await self.write_and_test("uid-1", ALBUM_URI)
        self.assertEqual((await self.state())["card"]["id"], second["id"])
        await self.press("previous")
        self.assertEqual((await self.state())["card"]["id"], second["id"])

    async def test_the_knob_writes_over_and_next_skips_the_test(self):
        second, = await self.printed(TRACK_URI)
        await self.act("start")
        await self.settle()
        await self.tap("uid-1", ["spotify:track:old"])
        self.assertEqual((await self.state())["step"], "overwrite")
        await self.press("playpause")
        self.assertEqual(await self.tap("uid-1", ["spotify:track:old"]), {"write": TRACK_URI})
        await self.send(event="written", uid="uid-1", ok=True, texts=[TRACK_URI])
        await self.press("next")
        self.assertEqual((await self.state())["step"], "done")
        await self.press("playpause")  # done: back to the music now
        self.assertFalse((await self.state())["active"])
        self.assertEqual(self.maker.store.get(second["id"])["status"], "written")

    async def test_buttons_do_nothing_when_not_writing(self):
        state = await self.press("next")
        self.assertFalse(state["active"])


class ScreensTest(unittest.TestCase):
    def test_every_screen_draws(self):
        import screens  # pylint: disable=import-outside-toplevel
        card = {"number": 12, "title": "A very long artist name " * 3, "subtitle": "Album",
                "tracks": ["Track %d" % i for i in range(40)]}
        pictures = [
            screens.title_screen("Let's make some cards!", ["5 cards to write"]),
            screens.title_screen("It works!", ["Card #12 is ready"], screens.GOOD, tick=True),
            screens.card_screen(card, "/nonexistent.jpg", "Hold card to write", ["Card 1 of 5"],
                                footer="Back / next button: change card"),
            screens.card_screen({"title": "", "tracks": []}, None, "Written!", ["then test"],
                                accent=screens.GOOD),
        ]
        for picture in pictures:
            self.assertEqual(Image.open(io.BytesIO(picture)).size, (720, 720))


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
