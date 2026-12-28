"""Tests for BBC Sounds downloads: the downloader, with a fake yt-dlp, and the card maker's use of
it. Nothing is fetched from the BBC."""

import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import downloads  # noqa: E402  pylint: disable=wrong-import-position
from test_cards import AppTestCase  # noqa: E402  pylint: disable=wrong-import-position

LINK = "https://www.bbc.co.uk/sounds/play/m0012abc"
INFO = {"title": "Story Time - The Owl Who Was Afraid", "series": "Story Time",
        "episode": "The Owl Who Was Afraid", "duration": 1500, "release_date": "20261201",
        "description": "An owl  learns to love\nthe dark.",
        "thumbnail": None}


class FakeYtdlp:
    """Stands in for running yt-dlp: writes the file where it was told to, and prints the info."""

    def __init__(self, info=None, code=0, err="", ext="m4a"):
        self.info, self.code, self.err, self.ext = info or INFO, code, err, ext
        self.commands = []

    async def __call__(self, cmd):
        self.commands.append(cmd)
        if self.code:
            return self.code, "", self.err
        if "--skip-download" in cmd:  # looking it up
            return 0, json.dumps({**self.info, "webpage_url": cmd[-1]}) + "\n", ""
        with open(cmd[cmd.index("--load-info-json") + 1], encoding="utf-8") as f:
            self.loaded = json.load(f)
        path = cmd[cmd.index("-o") + 1].replace("%(ext)s", self.ext)
        with open(path, "wb") as f:
            f.write(b"audio")
        return 0, json.dumps({**self.loaded, "filepath": path}) + "\n", ""


class FakeSeries(FakeYtdlp):
    """yt-dlp for an episodes page: lists the episodes, then downloads each one."""

    def __init__(self, ids, **kw):
        super().__init__(**kw)
        self.ids = ids

    async def __call__(self, cmd):
        if "--flat-playlist" in cmd:
            self.commands.append(cmd)
            return 0, json.dumps({"title": "Story Time - Available now",
                                  "entries": [{"id": i} for i in self.ids]}) + "\n", ""
        if "--skip-download" in cmd:
            eid = cmd[-1].rsplit("/", 1)[1]
            self.info = {"title": "Story Time, Episode " + eid, "thumbnail": None}
        return await super().__call__(cmd)


class FakeSoundsHttp:
    """Stands in for the BBC Sounds list of a series' episodes."""

    def __init__(self, items=None, status=200, page=100):
        self.items, self.status, self.asked, self.page = items, status, [], page

    def get(self, url, params=None):
        self.asked.append((url, params))
        outer = self

        class Response:
            status = outer.status

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def json(self, content_type=None):  # pylint: disable=unused-argument
                items = outer.items or []
                start = int((params or {}).get("offset", 0))
                size = min(int((params or {}).get("limit", 100)), outer.page)
                return {"total": len(items), "data": items[start:start + size]}
        return Response()


def sounds_item(eid, episode):
    return {"id": "v" + eid[1:], "urn": "urn:bbc:radio:episode:" + eid, "titles": {"primary": "CBeebies Bedtime Stories", "secondary": episode},
            "image_url": "https://ichef.bbci.co.uk/images/ic/{recipe}/p0aaaaaa.jpg"}


def downloader(tmp, fake):
    ytdlp = os.path.join(tmp, "yt-dlp")
    with open(ytdlp, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\n")
    os.chmod(ytdlp, stat.S_IRWXU)
    return downloads.Downloader(os.path.join(tmp, "media"), ytdlp, run=fake)


class DownloaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_finds_bbc_sounds_links(self):
        programme = "https://www.bbc.co.uk/programmes/m0012abc"
        self.assertEqual(downloads.find_link("Listen: " + LINK + "?partner=x"),
                         (programme, "m0012abc"))
        self.assertEqual(downloads.find_link("https://www.bbc.co.uk/programmes/M0012ABC"),
                         (programme, "m0012abc"))
        self.assertIsNone(downloads.find_link("https://open.spotify.com/album/abc"))
        self.assertIsNone(downloads.find_link("https://www.bbc.co.uk/sounds/play/../x"))

    async def test_downloads_and_describes_the_programme(self):
        fake = FakeYtdlp()
        details = await downloader(self.tmp.name, fake).download(LINK)
        self.assertEqual(details["uri"], "local:m0012abc.m4a")
        self.assertEqual(details["title"], "Story Time")
        self.assertEqual(details["subtitle"], "The Owl Who Was Afraid")
        self.assertEqual(details["tracks"], ["An owl learns to love the dark. (25 minutes)"])
        look_up, cmd = fake.commands
        self.assertIn("--skip-download", look_up)
        self.assertEqual(look_up[-1], "https://www.bbc.co.uk/programmes/m0012abc")
        self.assertIn("--embed-thumbnail", cmd)
        self.assertEqual(cmd[-2], "--load-info-json")
        self.assertFalse(os.path.exists(cmd[-1]))  # tidied away
        self.assertIn("ba[ext=m4a]/ba", cmd)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "media", "m0012abc.m4a")))

    def test_finds_episodes_pages(self):
        page = "https://www.bbc.co.uk/programmes/p0pnv4mx/episodes/player"
        self.assertEqual(downloads.find_series(page + "?page=2"), (page, "p0pnv4mx"))
        self.assertIsNone(downloads.find_link(page))  # not one programme
        self.assertIsNone(downloads.find_series(LINK))
        for sounds in ("https://www.bbc.co.uk/sounds/series/p06vvqwl",
                       "https://www.bbc.co.uk/sounds/brand/P06VVQWL?partner=x"):
            self.assertEqual(downloads.find_series(sounds), (
                "https://www.bbc.co.uk/programmes/p06vvqwl/episodes/player", "p06vvqwl"))
            self.assertIsNone(downloads.find_link(sounds))

    async def test_downloads_an_album_in_the_pages_order(self):
        fake = FakeSeries(["p0aaaaaa", "p0bbbbbb", "p0cccccc", "p0bbbbbb"])
        loader = downloader(self.tmp.name, fake)
        details = await loader.download_series(
            "https://www.bbc.co.uk/programmes/p0pnv4mx/episodes/player")
        self.assertEqual(details["uri"], "local:p0pnv4mx/")
        self.assertEqual(details["title"], "Story Time")
        self.assertEqual(details["subtitle"], "3 episodes")
        self.assertEqual(details["tracks"],
                         ["Episode p0aaaaaa", "Episode p0bbbbbb", "Episode p0cccccc"])
        album = os.path.join(self.tmp.name, "media", "Story Time (p0pnv4mx)")
        self.assertEqual(sorted(os.listdir(album)), [
            "01 Episode p0aaaaaa.m4a", "02 Episode p0bbbbbb.m4a", "03 Episode p0cccccc.m4a"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "media", ".p0pnv4mx")))
        downloads_run = [c for c in fake.commands if "--load-info-json" in c]
        self.assertIn("--write-thumbnail", downloads_run[0])  # the album's cover, folder.jpg
        self.assertTrue(downloads_run[0][downloads_run[0].index("--write-thumbnail") + 2]
                        .endswith("/folder.%(ext)s"))
        self.assertNotIn("--write-thumbnail", downloads_run[1])
        third = fake.commands[-1]
        self.assertIn("3:%(meta_track)s", third)
        self.assertEqual(sum("--skip-download" in c for c in fake.commands), 3)
        at = third.index("--replace-in-metadata")
        self.assertEqual(third[at + 1:at + 4], ["meta_album", "^.*$", "Story Time"])
        loader.remove(details["uri"])
        self.assertFalse(os.path.exists(album))

    async def test_episodes_listed_only_by_address(self):
        async def listing(cmd):
            return 0, json.dumps({"entries": [
                {"_type": "url", "url": "http://www.bbc.co.uk/programmes/p0aaaaaa",
                 "ie_key": "BBCCoUk"}, {"url": "https://example.com/x"}]}), ""
        loader = downloader(self.tmp.name, FakeSeries([]))
        fake = loader._run  # pylint: disable=protected-access

        async def run(cmd):
            return await (listing(cmd) if "--flat-playlist" in cmd else fake(cmd))
        loader._run = run  # pylint: disable=protected-access
        details = await loader.download_series(
            "https://www.bbc.co.uk/programmes/p0pnv4mx/episodes/player")
        self.assertEqual(details["subtitle"], "1 episode")
        self.assertEqual(fake.commands[-2][-1], "https://www.bbc.co.uk/programmes/p0aaaaaa")

    async def test_an_album_from_the_bbc_sounds_list(self):
        fake = FakeSeries([])
        loader = downloader(self.tmp.name, fake)
        loader.http = FakeSoundsHttp([
            sounds_item("p0pv075m", "Paapa Essiedu - The Beginner's Guide to Being a Wizard"),
            sounds_item("p0pvj4g1", "Karen Gillan – There's a Tiger on the Train")])
        details = await loader.download_series("https://www.bbc.co.uk/sounds/series/p06vvqwl")
        url, params = loader.http.asked[0]
        self.assertEqual(url, downloads.SOUNDS_LIST)
        self.assertEqual(params["container"], "p06vvqwl")
        self.assertFalse(any("--flat-playlist" in c for c in fake.commands))  # no page reading
        self.assertEqual([c[-1] for c in fake.commands if "--skip-download" in c], [
            "https://www.bbc.co.uk/programmes/p0pv075m",  # the episodes' ids, from their urns
            "https://www.bbc.co.uk/programmes/p0pvj4g1"])
        self.assertEqual(details["title"], "CBeebies Bedtime Stories")
        self.assertEqual(details["tracks"], [
            "Paapa Essiedu - The Beginner's Guide to Being a Wizard",
            "Karen Gillan – There's a Tiger on the Train"])
        self.assertEqual(sorted(os.listdir(os.path.join(
            self.tmp.name, "media", "CBeebies Bedtime Stories (p06vvqwl)"))), [
            "01 Paapa Essiedu - The Beginner's Guide to Being a Wizard.m4a",
            "02 Karen Gillan There's a Tiger on the Train.m4a"])
        album = [c for c in fake.commands if "--load-info-json" in c][0]
        at = album.index("--replace-in-metadata")
        self.assertEqual(album[at + 3], "CBeebies Bedtime Stories")

    async def test_the_whole_show_by_hand_pages_through_and_skips_failures(self):
        items = [sounds_item("p0a%05d" % n, "Story %d" % n) for n in range(1, 8)]
        fake = FakeSeries([])

        async def run(cmd):
            if "--skip-download" not in cmd and "p0a00003" in cmd[cmd.index("-o") + 1]:
                return 1, "", "ERROR: [bbc] gone"
            if cmd[-1].endswith("p0a00005"):
                return 1, "", "ERROR: [bbc] not available"
            return await fake(cmd)
        loader = downloader(self.tmp.name, run)
        loader.http = FakeSoundsHttp(items, page=3)  # the BBC hands it over 3 at a time
        details = await loader.download_series(
            "https://www.bbc.co.uk/sounds/series/p06vvqwl", 1000, keep_going=True)
        self.assertEqual([p["offset"] for _, p in loader.http.asked], ["0", "3", "6"])
        self.assertEqual(details["tracks"], ["Story 1", "Story 2", "Story 4", "Story 6",
                                             "Story 7"])
        self.assertEqual(sorted(os.listdir(os.path.join(
            self.tmp.name, "media", "CBeebies Bedtime Stories (p06vvqwl)"))),
            ["01 Story 1.m4a", "02 Story 2.m4a", "03 Story 4.m4a", "04 Story 6.m4a",
             "05 Story 7.m4a"])
        with self.assertRaisesRegex(downloads.DownloadError, "not available"):
            await loader.download_series("https://www.bbc.co.uk/sounds/series/p06vvqwl",
                                         keep_going=False)

    async def test_reads_the_page_when_bbc_sounds_has_no_list(self):
        for http in (FakeSoundsHttp([]), FakeSoundsHttp(status=500)):
            fake = FakeSeries(["p0aaaaaa"])
            loader = downloader(self.tmp.name, fake)
            loader.http = http
            details = await loader.download_series(
                "https://www.bbc.co.uk/programmes/p0pnv4mx/episodes/player")
            self.assertTrue(any("--flat-playlist" in c for c in fake.commands))
            self.assertEqual(details["title"], "Story Time")

    async def test_a_failed_episode_keeps_the_old_album(self):
        loader = downloader(self.tmp.name, FakeSeries(["p0aaaaaa"]))
        page = "https://www.bbc.co.uk/programmes/p0pnv4mx/episodes"
        await loader.download_series(page)
        loader._run = FakeSeries(["p0aaaaaa"], code=1, err="ERROR: [bbc] gone")  # pylint: disable=protected-access

        async def listing_then_fail(cmd, fake=loader._run):  # pylint: disable=protected-access
            if "--flat-playlist" in cmd:
                return 0, json.dumps({"entries": [{"id": "p0aaaaaa"}]}), ""
            return await fake(cmd)
        loader._run = listing_then_fail  # pylint: disable=protected-access
        with self.assertRaisesRegex(downloads.DownloadError, "None of the episodes"):
            await loader.download_series(page)
        media = os.path.join(self.tmp.name, "media")
        self.assertEqual(os.listdir(os.path.join(media, "Story Time (p0pnv4mx)")),
                         ["01 Episode p0aaaaaa.m4a"])
        self.assertFalse(os.path.exists(os.path.join(media, ".p0pnv4mx")))

    async def test_a_second_download_waits_its_turn(self):
        gate = asyncio.Event()
        order = []
        fake = FakeYtdlp()

        async def slow(cmd):
            if "--skip-download" in cmd:  # each download starts by looking it up
                order.append(cmd[-1])
            if len(order) == 1:
                await gate.wait()
            return await fake(cmd)
        loader = downloader(self.tmp.name, slow)
        first = asyncio.create_task(loader.download(LINK))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(
            loader.download("https://www.bbc.co.uk/sounds/play/m0012abd"))
        await asyncio.sleep(0.01)
        self.assertTrue(loader.busy)
        self.assertEqual(loader.waiting, 1)
        self.assertEqual(len(order), 1)  # the second hasn't started
        gate.set()
        await asyncio.gather(first, second)
        self.assertEqual(order, ["https://www.bbc.co.uk/programmes/m0012abc",
                                 "https://www.bbc.co.uk/programmes/m0012abd"])
        self.assertEqual((loader.busy, loader.waiting), (False, 0))

    def test_splits_the_show_from_the_episodes(self):
        self.assertEqual(downloads.split_titles([
            "CBeebies Panto: Treasure Island, Treasure Island Pantomime",
            "CBeebies Panto: Treasure Island, Adventure Awaits Song"]),
            ("CBeebies Panto: Treasure Island",
             ["Treasure Island Pantomime", "Adventure Awaits Song"]))
        self.assertEqual(downloads.split_titles(["Show - One", "Show - Two"]),
                         ("Show", ["One", "Two"]))
        self.assertEqual(downloads.split_titles(["Bedtime, The Owl"]), ("Bedtime", ["The Owl"]))
        self.assertEqual(downloads.split_titles(["Alpha", "Beta"]), ("", ["Alpha", "Beta"]))

    def test_safe_names(self):
        self.assertEqual(downloads.safe_name("CBeebies Panto: Treasure Island!"),
                         "CBeebies Panto Treasure Island")
        self.assertEqual(downloads.safe_name("Café / Ünder ../the sea"), "Cafe Under the sea")
        self.assertEqual(downloads.safe_name("…"), "")

    async def test_downloading_again_replaces_the_album(self):
        media = os.path.join(self.tmp.name, "media")
        os.makedirs(os.path.join(media, "Old Name (p0pnv4mx)"))
        os.makedirs(os.path.join(media, "Another (p0zzzzzz)"))
        loader = downloader(self.tmp.name, FakeSeries(["p0aaaaaa"]))
        await loader.download_series("https://www.bbc.co.uk/programmes/p0pnv4mx/episodes")
        self.assertEqual(sorted(os.listdir(media)),
                         ["Another (p0zzzzzz)", "Story Time (p0pnv4mx)"])

    async def test_asks_the_bbc_for_square_art_the_size_of_the_screen(self):
        wide = "https://ichef.bbci.co.uk/images/ic/1200x675/p0ppzx0n.jpg"
        fake = FakeYtdlp(info={**INFO, "thumbnail": wide, "thumbnails": [{"url": wide}]})
        details = await downloader(self.tmp.name, fake).download(LINK)
        square = "https://ichef.bbci.co.uk/images/ic/720x720/p0ppzx0n.jpg"
        self.assertEqual(fake.loaded["thumbnails"], [{"id": "0", "url": square}])
        self.assertEqual(details["art_url"], square)
        other = {"thumbnail": "https://example.com/a.jpg"}
        self.assertEqual(downloads.square_art(other), other)

    async def test_title_without_the_show_name(self):
        details = downloads.card_details({"title": "Desert Island Discs - Jane", "series":
                                          "Desert Island Discs"}, "p0abcdef.m4a")
        self.assertEqual((details["title"], details["subtitle"]), ("Desert Island Discs", "Jane"))
        long = downloads.card_details({"title": "x", "description": "word " * 100}, "p0abcdef.m4a")
        self.assertLessEqual(len(long["tracks"][0]), 300)
        self.assertTrue(long["tracks"][0].endswith("…"))

    async def test_failures_say_why(self):
        fake = FakeYtdlp(code=1, err="ERROR: [bbc] m0012abc: This programme is not available\n")
        with self.assertRaisesRegex(downloads.DownloadError, "This programme is not available"):
            await downloader(self.tmp.name, fake).download(LINK)
        with self.assertRaisesRegex(downloads.DownloadError, "doesn't look like"):
            await downloader(self.tmp.name, fake).download("https://example.com/x")
        with self.assertRaisesRegex(downloads.DownloadError, "oddly named"):
            await downloader(self.tmp.name, FakeYtdlp(ext="webm")).download(LINK)
        missing = downloads.Downloader(os.path.join(self.tmp.name, "m"), "/nonexistent/yt-dlp")
        with self.assertRaisesRegex(downloads.DownloadError, "install.sh"):
            await missing.download(LINK)

    def test_only_serves_its_own_files(self):
        d = downloader(self.tmp.name, FakeYtdlp())
        self.assertTrue(d.path("m0012abc.m4a").endswith("/media/m0012abc.m4a"))
        for bad in ("../cards.db", "m0012abc.m4a/../../x", "x.m4a", "m0012abc.sh", ""):
            self.assertIsNone(d.path(bad), bad)


class DownloadCardsTest(AppTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fake = FakeYtdlp()
        self.maker.downloads = downloader(self.tmp.name, self.fake)

    async def test_a_bbc_link_makes_a_card_for_the_download(self):
        card = await self.add(LINK)  # no Spotify credentials needed
        self.assertEqual((card["kind"], card["uri"]), ("local", "local:m0012abc.m4a"))
        self.assertEqual(card["subtitle"], "The Owl Who Was Afraid")
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "media", "m0012abc.m4a")))
        # the files are only shared with Sonos (Samba), not over the web
        self.assertEqual((await self.client.get("/media/m0012abc.m4a")).status, 404)

    async def test_downloading_again_updates_the_same_card(self):
        first = await self.add(LINK)
        r = await self.client.post("/api/cards", json={"link": LINK})
        body = await r.json()
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["card"]["id"], first["id"])

    async def test_its_details_are_kept_and_deleting_removes_the_file(self):
        card = await self.add(LINK)
        self.now += 400 * 86400  # long past when Spotify's data would have gone
        self.maker.expire()
        r = await self.client.get("/api/cards")
        (listed,) = (await r.json())["cards"]
        self.assertEqual(listed["subtitle"], "The Owl Who Was Afraid")
        await self.client.delete("/api/cards/%d" % card["id"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "media", "m0012abc.m4a")))

    async def test_asks_sonos_to_update_its_library(self):
        asked = []

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Http:
            def get(self, url):
                asked.append(url)
                return Response()

        self.maker.settings["sonos_http_api"] = "http://sonos:5005/"
        real, self.maker.http = self.maker.http, Http()
        try:
            await self.maker.reindex()
        finally:
            self.maker.http = real
        self.assertEqual(asked, ["http://sonos:5005/reindex"])

    async def test_a_failed_download_is_reported(self):
        self.fake.code, self.fake.err = 1, "ERROR: geo-restricted"
        r = await self.client.post("/api/cards", json={"link": LINK})
        self.assertEqual(r.status, 400)
        self.assertIn("geo-restricted", (await r.json())["error"])


if __name__ == "__main__":
    sys.exit(unittest.main())
