"""Download BBC Sounds programmes to the Pi, for cards that play the local copy.

The downloading is yt-dlp's (as in endkb's SoundsDownloadScript): it's run as its own process,
from its own virtual environment (deploy/install.sh), so its memory goes when it's done and it
can be updated nightly without touching anything else. ffmpeg tidies up what it downloads.

A card for a download holds "local:<file>", e.g. local:m0012abc.m4a. The files are shared
read-only with Samba as "Jukebox" (deploy/install.sh), which is added to Sonos as a music
library, so Sonos reads the title and artwork saved in each file. The card reader turns the card
into x-file-cifs://<this Pi>/Jukebox/<file> and tells Sonos to play it.
"""

import asyncio
import json
import logging
import os
import re

LINK = re.compile(r"https?://(?:www\.)?bbc\.co\.uk/(?:sounds/play|programmes)/([a-z0-9]{8,15})\b",
                  re.IGNORECASE)
FILE = re.compile(r"^[a-z0-9]{8,15}\.(?:m4a|mp3|mp4|aac)$")
TIMEOUT_S = 30 * 60
LOG = logging.getLogger("jukebox-cards")


class DownloadError(Exception):
    pass


def find_link(text):
    """(link, programme id) from pasted or shared text, or None."""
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


class Downloader:
    def __init__(self, media_dir, ytdlp, ffmpeg_dir=None, run=None):
        self.media_dir = media_dir
        self.ytdlp = ytdlp
        self.ffmpeg_dir = ffmpeg_dir
        self._run = run or self._run_process
        self._lock = asyncio.Lock()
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
        path = self.path((uri or "").partition("local:")[2])
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    def command(self, link, pid):
        cmd = [self.ytdlp, "--no-playlist", "--quiet", "--no-warnings", "--no-progress",
               "--no-simulate", "--no-part", "--no-mtime", "--restrict-filenames",
               "-f", "ba[ext=m4a]/ba", "-o", os.path.join(self.media_dir, pid + ".%(ext)s"),
               # title, show and artwork in the file, which Sonos's music library reads
               "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg",
               "--print", "after_move:%()j"]
        if self.ffmpeg_dir:
            cmd += ["--ffmpeg-location", self.ffmpeg_dir]
        return cmd + [link]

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
        if self._lock.locked():
            raise DownloadError("Another programme is downloading: try again when it's done")
        async with self._lock:
            code, out, err = await self._run(self.command(link, pid))
        if code != 0:
            lines = [line for line in err.splitlines() if line.strip()]
            for line in lines[-20:]:
                LOG.warning("yt-dlp: %s", line)
            last = lines[-1:] or ["no details"]
            raise DownloadError("Couldn't download it (%s)" % last[0].replace("ERROR: ", "")[:300])
        try:
            info = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise DownloadError("Downloaded, but couldn't read what it was") from error
        file_name = os.path.basename(info.get("filepath") or "")
        if not self.path(file_name) or not os.path.exists(self.path(file_name)):
            raise DownloadError("Downloaded, but the file is missing or oddly named (%s)"
                                % (file_name or "no name"))
        return card_details(info, file_name)
