"""Download BBC Sounds programmes to the Pi, for cards that play the local copy.

The downloading is yt-dlp's (as in endkb's SoundsDownloadScript): it's run as its own process,
from its own virtual environment (deploy/install.sh), so its memory goes when it's done and it
can be updated nightly without touching anything else. ffmpeg tidies up what it downloads.

A card for a download holds "local:<file>", e.g. local:m0012abc.m4a. The files are shared
read-only with Samba as "Jukebox" (deploy/install.sh), which is added to Sonos as a music
library, so Sonos reads the title and artwork saved in each file. The card reader turns the card
into x-file-cifs://<this Pi>/Jukebox/<file> and tells Sonos to play it.

A programme's episodes page (bbc.co.uk/programmes/<id>/episodes) makes an album: every episode,
in the order the page lists them, in a folder named for the show with the id in brackets, e.g.
"Story Time (p0pnv4mx)" holding "01 The Owl.m4a" and so on. Its card holds just local:p0pnv4mx/,
so the names can be long without filling the card.
Its card queues them all, so next and previous skip between episodes.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import unicodedata

LINK = re.compile(r"https?://(?:www\.)?bbc\.co\.uk/(?:sounds/play|programmes)/([a-z0-9]{8,15})\b",
                  re.IGNORECASE)
# A programme's episodes page, or a BBC Sounds series or brand page, which has the same id
SERIES = re.compile(r"https?://(?:www\.)?bbc\.co\.uk/(?:programmes/([a-z0-9]{8,15})/episodes\b"
                    r"|sounds/(?:series|brand)/([a-z0-9]{8,15})\b)", re.IGNORECASE)
PID = re.compile(r"^[a-z0-9]{8,15}$")
FILE = re.compile(r"^[a-z0-9]{8,15}\.(?:m4a|mp3|mp4|aac)$")
EPISODE_FILE = re.compile(r"^\d{3}-[a-z0-9]{8,15}\.(?:m4a|mp3|mp4|aac)$")  # while downloading
TIMEOUT_S = 30 * 60
# The BBC's image server makes a picture any size, cropped to the middle: ask for one the size of
# the jukebox's square screen (the HyperPixel 4.0 Square, 720x720)
ART_SIZE = "720x720"
BBC_IMAGE = re.compile(r"^(https://ichef\.bbci\.co\.uk/images/ic/)\d+x\d+(/[^?#]+)$")
MAX_EPISODES = 100
# The list of a series' episodes the BBC Sounds website uses
SOUNDS_LIST = "https://rms.api.bbc.co.uk/v2/programmes/playable"
LOG = logging.getLogger("jukebox-cards")


class DownloadError(Exception):
    pass


def find_series(text):
    """(episodes page link, programme id) for a programme's episodes page, or None."""
    found = SERIES.search(text or "")
    if not found:
        return None
    pid = (found.group(1) or found.group(2)).lower()
    return "https://www.bbc.co.uk/programmes/%s/episodes/player" % pid, pid


def find_link(text):
    """(link, programme id) from pasted or shared text, or None."""
    if find_series(text):
        return None
    found = LINK.search(text or "")
    if not found:
        return None
    pid = found.group(1).lower()
    # yt-dlp reads a /programmes/ link with the BBC's programme and media services, which keep
    # working when the BBC Sounds web page changes (a /sounds/play/ link is read from the page)
    return "https://www.bbc.co.uk/programmes/" + pid, pid


def card_details(info, file_name):
    """A card's details from what yt-dlp says about the programme: like a Spotify podcast
    episode's, the show on the top line, the episode on the second, and its description."""
    episode = info.get("episode") or info.get("title") or file_name
    show = info.get("series") or info.get("playlist_title") or info.get("uploader") or ""
    if show and episode.startswith(show + " - "):  # yt-dlp's titles are often "Show - Episode"
        episode = episode[len(show) + 3:]
    description = " ".join((info.get("description") or "").split())
    if len(description) > 300:
        description = description[:297].rsplit(" ", 1)[0] + "…"
    minutes = round((info.get("duration") or 0) / 60)
    if minutes:
        description = ("%s (%d minutes)" % (description, minutes)).strip()
    return {
        "kind": "local",
        "uri": "local:" + file_name,
        "title": (show or "BBC Sounds")[:200],
        "subtitle": episode.strip()[:200],
        "tracks": [description] if description else [],
        "art_url": info.get("thumbnail"),
        "album_uri": None,
    }


def square_art(info):
    """The programme's description with its picture swapped for a square one the size of the
    jukebox's screen, where the BBC can make one."""
    for url in [info.get("thumbnail")] + [t.get("url") for t in info.get("thumbnails") or []]:
        found = BBC_IMAGE.match(url or "")
        if found:
            square = found.group(1) + ART_SIZE + found.group(2)
            return {**info, "thumbnail": square, "thumbnails": [{"id": "0", "url": square}]}
    return info


def show_and_episode(info):
    episode = info.get("episode") or info.get("title") or ""
    show = info.get("series") or ""
    if show and episode.startswith(show + " - "):
        episode = episode[len(show) + 3:]
    return show, episode.strip()


def safe_name(text, limit=80):
    """Text as a file or folder name that Samba, Sonos and the card reader are all happy with:
    plain letters, digits, spaces and a little punctuation."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9 _,.'-]+|\.{2,}", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .-_,'")
    return text[:limit].rstrip(" .-_,'")


def album_folders(media_dir, pid):
    """The folders holding the album with this id: "Show (id)"."""
    try:
        names = os.listdir(media_dir)
    except OSError:
        return []
    return [os.path.join(media_dir, n) for n in names
            if n.endswith("(%s)" % pid)]


def page_show(page_title):
    """The show's name from an episodes page's title, like "Show - Available now - BBC Sounds"."""
    return (page_title or "").split(" - ")[0].strip()[:200]


SEPARATORS = (", ", " - ", ": ")


def split_titles(titles):
    """(show, [episode names]) from an album's episode titles, which the BBC gives as
    "Show, Episode" (or "Show - Episode"): the show is the start they all share."""
    titles = [" ".join((t or "").split()) for t in titles]
    shared = os.path.commonprefix(titles) if len(titles) > 1 else ""
    cut = max((shared.rfind(sep), sep) for sep in SEPARATORS) if shared else (-1, "")
    if cut[0] <= 0 and len(titles) == 1:  # one episode: split it at the first separator
        cut = min(((titles[0].find(sep), sep) for sep in SEPARATORS if sep in titles[0]),
                  default=(-1, ""))
    if cut[0] <= 0:
        return "", titles
    at, sep = cut
    return titles[0][:at].strip(), [t[at + len(sep):].strip() for t in titles]


def album_details(infos, pid, show, episodes):
    """An album card's details: the show on the top line, how many episodes on the second, and
    the episodes as its track list."""
    episodes = [e or "Episode %d" % n for n, e in enumerate(episodes, 1)]
    return {
        "kind": "local",
        "uri": "local:%s/" % pid,
        "title": (show or "BBC Sounds")[:200],
        "subtitle": "%d episode%s" % (len(infos), "" if len(infos) == 1 else "s"),
        "tracks": [e[:200] for e in episodes],
        "art_url": next((i.get("thumbnail") for i in infos if i.get("thumbnail")), None),
        "album_uri": None,
    }


class Downloader:
    def __init__(self, media_dir, ytdlp, ffmpeg_dir=None, run=None, http=None):
        self.media_dir = media_dir
        self.http = http  # aiohttp session, for BBC Sounds' list of a series' episodes
        self.ytdlp = ytdlp
        self.ffmpeg_dir = ffmpeg_dir
        self._run = run or self._run_process
        self._lock = asyncio.Lock()
        self.waiting = 0  # downloads queued behind the one running
        os.makedirs(media_dir, exist_ok=True)

    @property
    def available(self):
        return os.access(self.ytdlp, os.X_OK)

    def path(self, file_name):
        """The file on disk, or None if the name isn't one of ours."""
        if not FILE.match(file_name or ""):
            return None
        return os.path.join(self.media_dir, file_name)

    def remove(self, uri):
        name = (uri or "").partition("local:")[2]
        if name.endswith("/") and PID.match(name[:-1]):  # an album's folder
            for folder in album_folders(self.media_dir, name[:-1]):
                shutil.rmtree(folder, ignore_errors=True)
            return
        path = self.path(name)
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    @property
    def busy(self):
        return self._lock.locked()

    @contextlib.asynccontextmanager
    async def _turn(self, pid):
        """One download at a time: later ones wait their turn, in the order they came."""
        if self._lock.locked():
            self.waiting += 1
            LOG.info("Queued %s behind %d other download(s)", pid, self.waiting)
            try:
                await self._lock.acquire()
            finally:
                self.waiting -= 1
        else:
            await self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    def command(self, link, pid, out=None, track=None, album=None, source=None):
        cmd = [self.ytdlp, "--no-playlist", "--quiet", "--no-warnings", "--no-progress",
               "--no-simulate", "--no-part", "--no-mtime", "--restrict-filenames",
               "-f", "ba[ext=m4a]/ba",
               "-o", out or os.path.join(self.media_dir, pid + ".%(ext)s"),
               # title, show and artwork in the file, which Sonos's music library reads
               "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg",
               "--print", "after_move:%()j"]
        if track == 1 and out:  # and keep the first episode's picture as the album's cover,
            # folder.jpg, which Sonos shows for the album itself
            cmd += ["--write-thumbnail", "-o", "thumbnail:" + os.path.join(
                os.path.dirname(out), "folder.%(ext)s")]
        if track:  # an album's episode: its album and place in it, for Sonos's music library
            # (the BBC gives yt-dlp no show name, so the album's name is set as it is, from the
            # episodes page: set from the id, then replaced, as a name can hold a colon)
            cmd += ["--parse-metadata", "%(id)s:%(meta_album)s",
                    "--replace-in-metadata", "meta_album", "^.*$",
                    (album or pid).replace("\\", "\\\\"),
                    "--parse-metadata", "%d:%%(meta_track)s" % track]
        if self.ffmpeg_dir:
            cmd += ["--ffmpeg-location", self.ffmpeg_dir]
        if source:  # from the description looked up first, with its picture made square
            return cmd + ["--load-info-json", source]
        return cmd + [link]

    def info_command(self, link):
        return [self.ytdlp, "--no-playlist", "--skip-download", "--quiet", "--no-warnings",
                "--print", "%()j", link]

    def list_command(self, link):
        return [self.ytdlp, "--flat-playlist", "--dump-single-json", "--quiet", "--no-warnings",
                link]

    @staticmethod
    async def _run_process(cmd):
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(), TIMEOUT_S)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise DownloadError("The download took too long") from None
        return process.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def download(self, text):
        """Download the programme a link points to. Returns its card details."""
        found = find_link(text)
        if not found:
            raise DownloadError("That doesn't look like a BBC Sounds link")
        if not self.available:
            raise DownloadError("Downloading isn't set up: run sudo deploy/install.sh")
        link, pid = found
        async with self._turn(pid):
            source = await self._look_up(link, os.path.join(self.media_dir, ".%s.json" % pid))
            try:
                info = await self._fetch(self.command(link, pid, source=source))
            finally:
                os.remove(source)
        file_name = os.path.basename(info.get("filepath") or "")
        if not self.path(file_name) or not os.path.exists(self.path(file_name)):
            raise DownloadError("Downloaded, but the file is missing or oddly named (%s)"
                                % (file_name or "no name"))
        return card_details(info, file_name)

    async def _look_up(self, link, path, info=None):
        """The programme's description (looked up, unless given), with a square picture, saved
        for yt-dlp to download from. Returns where it's saved."""
        info = square_art(info or await self._fetch(self.info_command(link)))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(info, f)
        return path

    async def _fetch(self, cmd):
        """Run yt-dlp; what it printed last, as JSON."""
        code, out, err = await self._run(cmd)
        if code != 0:
            lines = [line for line in err.splitlines() if line.strip()]
            for line in lines[-20:]:
                LOG.warning("yt-dlp: %s", line)
            last = lines[-1:] or ["no details"]
            raise DownloadError("Couldn't download it (%s)" % last[0].replace("ERROR: ", "")[:300])
        try:
            return json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise DownloadError("Downloaded, but couldn't read what it was") from error

    async def sounds_episodes(self, pid, limit=MAX_EPISODES):
        """[(episode id, show, episode)] for a series or show, from the list the BBC Sounds
        website uses (in the series' own order), or None if it can't be had."""
        if self.http is None:
            return None
        try:
            items = []
            while len(items) < limit:  # a page at a time
                async with self.http.get(SOUNDS_LIST, params={
                        "container": pid, "sort": "sequential", "type": "episode",
                        "offset": str(len(items)),
                        "limit": str(min(limit - len(items), 100))}) as response:
                    if response.status != 200:
                        raise OSError("HTTP %d" % response.status)
                    data = await response.json(content_type=None)
                page = data.get("data") or []
                items += page
                if not page or len(items) >= int(data.get("total") or 0):
                    break
            episodes = []
            for item in items[:limit]:
                # the episode's own id is in its urn ("urn:bbc:radio:episode:p0pnztq8"); its id
                # is the audio version's, which yt-dlp can't download from
                eid = str(item.get("urn") or "").rsplit(":", 1)[-1].lower()
                titles = item.get("titles") or {}
                if PID.match(eid) and eid not in [e for e, _, _ in episodes]:
                    episodes.append((eid, " ".join(str(titles.get("primary") or "").split()),
                                     " ".join(str(titles.get("secondary") or "").split())))
            return episodes or None
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("Couldn't get BBC Sounds' list of %s (%s): reading its page instead",
                        pid, err)
            return None

    async def page_episodes(self, link):
        """([episode ids], page title) read from a programme's episodes page by yt-dlp."""
        listing = await self._fetch(self.list_command(link))
        ids = []
        for entry in listing.get("entries") or []:
            entry = entry or {}
            eid = str(entry.get("id") or "").lower()
            if not PID.match(eid):  # in a list, yt-dlp may only have the episode's address
                found = LINK.search(str(entry.get("url") or ""))
                eid = found.group(1).lower() if found else ""
            if PID.match(eid) and eid not in ids:
                ids.append(eid)
        if not ids:
            LOG.warning("No episodes in yt-dlp's list of %s: %s", link,
                        json.dumps(listing.get("entries"))[:500])
            raise DownloadError("There are no episodes to download on that page")
        return ids, listing.get("title") or ""

    async def download_series(self, text, max_episodes=MAX_EPISODES, keep_going=True):
        """Download a series' or show's episodes (the first max_episodes) as an album, from BBC
        Sounds' list of them, or else its episodes page. Returns its card details. An episode
        that won't download is left out (logged) rather than stopping it all, unless not
        keep_going."""
        found = find_series(text)
        if not found:
            raise DownloadError("That doesn't look like a BBC programme's episodes page")
        if not self.available:
            raise DownloadError("Downloading isn't set up: run sudo deploy/install.sh")
        link, pid = found
        async with self._turn(pid):
            sounds = await self.sounds_episodes(pid, max_episodes)
            page_title = ""
            if sounds:
                ids = [eid for eid, _, _ in sounds]
            else:  # read the episodes page instead, with yt-dlp
                ids, page_title = await self.page_episodes(link)
            ids = ids[:max_episodes]
            names = {eid: episode for eid, _, episode in sounds or []}
            # each episode's description, to download it from (with a square picture)
            looked_up = []
            for track, eid in enumerate(ids, 1):
                LOG.info("Looking up episode %d of %d (%s)", track, len(ids), eid)
                try:
                    looked_up.append(await self._fetch(self.info_command(
                        "https://www.bbc.co.uk/programmes/" + eid)))
                except DownloadError as err:
                    if not keep_going:
                        raise
                    LOG.warning("Leaving out episode %s: %s", eid, err)
                    looked_up.append(None)
            found = [(e, i) for e, i in zip(ids, looked_up) if i]
            ids, looked_up = [e for e, _ in found], [i for _, i in found]
            if not ids:
                raise DownloadError("None of the episodes could be looked up")
            if sounds:  # BBC Sounds names the show and each episode
                album = next((show for _, show, _ in sounds if show), "")
                episodes = [names[eid] for eid in ids]
            else:  # the show is the start the episode titles share (the page's own title is
                # the channel's, like "CBeebies Radio", the same for many shows)
                album, episodes = split_titles(
                    [i.get("episode") or i.get("title") or "" for i in looked_up])
            # (with nothing to go on, the page's name plus the id, so Sonos keeps albums apart)
            album = album or "%s %s" % (page_show(page_title) or "BBC Sounds", pid)
            LOG.info("Downloading %d episodes of %s", len(ids), pid)
            # into a hidden folder first (Samba doesn't show it), so a card for an earlier
            # download keeps working until this one is complete
            work = os.path.join(self.media_dir, "." + pid)
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work)
            try:
                infos, kept = [], []
                for track, eid in enumerate(ids, 1):
                    LOG.info("Downloading episode %d of %d (%s)", track, len(ids), eid)
                    out = os.path.join(work, "%03d-%s.%%(ext)s" % (track, eid))
                    link = "https://www.bbc.co.uk/programmes/" + eid
                    source = await self._look_up(link, os.path.join(work, ".%03d.json" % track),
                                                 looked_up[track - 1])
                    try:
                        info = await self._fetch(
                            self.command(link, eid, out, track, album, source))
                    except DownloadError as err:
                        if not keep_going:
                            raise
                        LOG.warning("Leaving out episode %d (%s): %s", track, eid, err)
                        continue
                    finally:
                        os.remove(source)
                    name = os.path.basename(info.get("filepath") or "")
                    if not EPISODE_FILE.match(name) or not os.path.exists(
                            os.path.join(work, name)):
                        raise DownloadError("Downloaded, but an episode's file is missing or "
                                            "oddly named (%s)" % (name or "no name"))
                    infos.append(info)
                    kept.append(episodes[track - 1])
                    LOG.info("Downloaded episode %d of %d: %s", track, len(ids),
                             episodes[track - 1] or eid)
                if not infos:
                    raise DownloadError("None of the episodes downloaded")
                episodes = kept
                # name the files and folder for the episodes and the show
                width = max(2, len(str(len(infos))))
                for track, info in enumerate(infos, 1):
                    old = os.path.join(work, os.path.basename(info["filepath"]))
                    title = safe_name(episodes[track - 1]) or "Episode %d" % track
                    new = "%0*d %s%s" % (width, track, title, os.path.splitext(old)[1])
                    os.rename(old, os.path.join(work, new))
                for folder in album_folders(self.media_dir, pid):
                    shutil.rmtree(folder, ignore_errors=True)
                os.rename(work, os.path.join(
                    self.media_dir, "%s (%s)" % (safe_name(album) or "BBC Sounds", pid)))
            except BaseException:
                shutil.rmtree(work, ignore_errors=True)
                raise
        return album_details(infos, pid, album, episodes)


async def _main(argv=None):
    """Download every episode of a show into the jukebox's music library, with no card: for a
    show too long for one (the card maker stops an album at MAX_EPISODES)."""
    import argparse  # pylint: disable=import-outside-toplevel
    import aiohttp  # pylint: disable=import-outside-toplevel
    parser = argparse.ArgumentParser(description=_main.__doc__)
    parser.add_argument("link", help="a BBC Sounds series or brand link, or a programme's "
                        "episodes page")
    parser.add_argument("--max", type=int, default=1000, help="most episodes (default 1000)")
    here = os.path.dirname(os.path.abspath(__file__))
    parser.add_argument("--media", default=os.path.join(
        os.environ.get("JUKEBOX_STATE_DIR", "/var/lib/jukebox"), "media"))
    parser.add_argument("--ytdlp", default=os.path.join(
        os.path.dirname(here), ".venv-downloads", "bin", "yt-dlp"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M")
    async with aiohttp.ClientSession() as http:
        loader = Downloader(args.media, args.ytdlp, http=http)
        details = await loader.download_series(args.link, args.max, keep_going=True)
        LOG.info("Done: %s, %s, in %s", details["title"], details["subtitle"], args.media)
        try:  # so Sonos finds them
            async with http.get("http://127.0.0.1:5005/reindex") as response:
                LOG.info("Asked Sonos to update its music library (HTTP %d)", response.status)
        except Exception as err:  # pylint: disable=broad-except
            LOG.warning("Couldn't ask Sonos to update its music library: %s", err)


if __name__ == "__main__":
    asyncio.run(_main())
