"""Spotify Web API: look up tracks, albums, episodes and playlists for cards.

Uses the "client credentials" flow: an app ID and secret from developer.spotify.com, no user
login. That can read anything public, which is all a card needs.
"""

import asyncio
import base64
import re
import time
import urllib.parse

import aiohttp

API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
KINDS = ("track", "album", "episode", "playlist")
TIMEOUT = aiohttp.ClientTimeout(total=15)

# open.spotify.com/album/ID, open.spotify.com/intl-de/track/ID?si=..., spotify:album:ID
_LINK = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?"
    r"(?P<kind>track|album|episode|playlist|show|artist)/(?P<id>[A-Za-z0-9]{22}))"
    r"|(?:spotify:(?P<kind2>track|album|episode|playlist|show|artist):(?P<id2>[A-Za-z0-9]{22}))"
)
_SHORT_LINK = re.compile(r"https?://(?:spotify\.link|spotify\.app\.link)/\S+")


class SpotifyError(Exception):
    """Something the user should be told, e.g. a bad link or missing credentials."""


def parse_link(text):
    """(kind, id) from a Spotify link or URI anywhere in text, else None."""
    match = _LINK.search(text or "")
    if not match:
        return None
    kind = match.group("kind") or match.group("kind2")
    return kind, match.group("id") or match.group("id2")


def find_short_link(text):
    match = _SHORT_LINK.search(text or "")
    return match.group(0) if match else None


def _artists(item):
    return ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))


def _art(item):
    """The biggest image of an item (or of its album)."""
    images = item.get("images") or (item.get("album") or {}).get("images") or []
    images = sorted(images, key=lambda i: (i.get("width") or 0), reverse=True)
    return images[0]["url"] if images else None


def card_from_track(track):
    album = track.get("album") or {}
    return {
        "kind": "track",
        "uri": track["uri"],
        "title": _artists(track),
        "subtitle": album.get("name") or "",
        "tracks": [track.get("name") or ""],
        "art_url": _art(track),
        "album_uri": album.get("uri"),
    }


def card_from_album(album, tracks):
    return {
        "kind": "album",
        "uri": album["uri"],
        "title": _artists(album),
        "subtitle": album.get("name") or "",
        "tracks": [t.get("name") or "" for t in tracks],
        "art_url": _art(album),
    }


def card_from_episode(episode):
    show = episode.get("show") or {}
    return {
        "kind": "episode",
        "uri": episode["uri"],
        "title": show.get("name") or "",
        "subtitle": episode.get("name") or "",
        "tracks": [(episode.get("description") or "").strip()],
        "art_url": _art(episode) or _art(show),
    }


def card_from_playlist(playlist, items):
    names = []
    for item in items:
        entry = (item or {}).get("track") or (item or {}).get("item") or {}
        if entry.get("name"):
            names.append(entry["name"])
    return {
        "kind": "playlist",
        "uri": playlist["uri"],
        "title": playlist.get("name") or "",
        "subtitle": "Playlist",
        "tracks": names,
        "art_url": _art(playlist),
    }


def search_result(item):
    kind = item.get("type")
    if kind == "track":
        subtitle = "%s · %s" % (_artists(item), (item.get("album") or {}).get("name") or "")
    elif kind == "album":
        subtitle = _artists(item)
    elif kind == "episode":
        subtitle = (item.get("show") or {}).get("name") or "Podcast episode"
    else:
        subtitle = ""
    images = sorted(item.get("images") or (item.get("album") or {}).get("images") or [],
                    key=lambda i: i.get("width") or 0)
    thumb = next((i["url"] for i in images if (i.get("width") or 0) >= 64), None)
    return {"kind": kind, "uri": item.get("uri"), "name": item.get("name") or "",
            "subtitle": subtitle, "thumb": thumb or (images[-1]["url"] if images else None)}


class Spotify:
    def __init__(self, client_id, client_secret, market="GB", session=None,
                 api=API, token_url=TOKEN_URL):
        self.client_id = client_id
        self.client_secret = client_secret
        self.market = market
        self.api = api
        self.token_url = token_url
        self._session = session
        self._token = None
        self._token_expires = 0
        self._lock = asyncio.Lock()

    @property
    def session(self):
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=TIMEOUT)
        return self._session

    async def close(self):
        if self._session is not None:
            await self._session.close()

    async def _get_token(self):
        async with self._lock:
            if self._token and time.monotonic() < self._token_expires - 60:
                return self._token
            basic = base64.b64encode(
                ("%s:%s" % (self.client_id, self.client_secret)).encode()).decode()
            async with self.session.post(
                self.token_url, data={"grant_type": "client_credentials"},
                headers={"Authorization": "Basic " + basic},
            ) as response:
                if response.status in (400, 401):
                    raise SpotifyError("Spotify didn't accept the client ID and secret")
                if response.status != 200:
                    raise SpotifyError("Spotify login failed (HTTP %d)" % response.status)
                body = await response.json()
            self._token = body["access_token"]
            self._token_expires = time.monotonic() + int(body.get("expires_in", 3600))
            return self._token

    async def get(self, path, params=None, _retried=False):
        token = await self._get_token()
        url = path if path.startswith("http") else self.api + path
        async with self.session.get(
            url, params=params, headers={"Authorization": "Bearer " + token}
        ) as response:
            if response.status == 401 and not _retried:
                self._token = None
                return await self.get(path, params, _retried=True)
            if response.status == 429 and not _retried:
                await asyncio.sleep(min(int(response.headers.get("Retry-After", "2")), 10))
                return await self.get(path, params, _retried=True)
            if response.status == 404:
                raise SpotifyError("Spotify doesn't know that one (it may not be available "
                                   "in your country)")
            if response.status == 403:
                raise SpotifyError("Spotify refused: this app may not be allowed to read that")
            if response.status != 200:
                raise SpotifyError("Spotify request failed (HTTP %d)" % response.status)
            return await response.json()

    async def _all_pages(self, page, limit=200):
        items = list(page.get("items") or [])
        while page.get("next") and len(items) < limit:
            page = await self.get(page["next"])
            items.extend(page.get("items") or [])
        return items[:limit]

    async def card(self, kind, spotify_id):
        """Everything a card needs, for a Spotify item."""
        market = {"market": self.market} if self.market else None
        if kind == "track":
            return card_from_track(await self.get("/tracks/" + spotify_id, market))
        if kind == "album":
            album = await self.get("/albums/" + spotify_id, market)
            tracks = await self._all_pages(album.get("tracks") or {})
            return card_from_album(album, tracks)
        if kind == "episode":
            return card_from_episode(await self.get("/episodes/" + spotify_id, market))
        if kind == "playlist":
            playlist = await self.get("/playlists/" + spotify_id, market)
            items = await self._all_pages(playlist.get("tracks") or playlist.get("items") or {})
            return card_from_playlist(playlist, items)
        if kind == "show":
            raise SpotifyError("That's a whole podcast: share a single episode instead")
        raise SpotifyError("Cards can be a track, album, podcast episode or playlist, "
                           "not a%s %s" % ("n" if kind[0] in "aeiou" else "", kind))

    async def playlist_items(self, spotify_id):
        """URIs of the tracks and episodes in a playlist, in order."""
        playlist = await self.get("/playlists/" + spotify_id,
                                  {"market": self.market} if self.market else None)
        items = await self._all_pages(playlist.get("tracks") or playlist.get("items") or {},
                                      limit=500)
        uris = []
        for item in items:
            entry = (item or {}).get("track") or (item or {}).get("item") or {}
            if entry.get("uri") and parse_link(entry["uri"]):
                uris.append(entry["uri"])
        return playlist.get("name") or "", uris

    async def search(self, query, limit=6):
        params = {"q": query, "type": "album,track,episode", "limit": limit}
        if self.market:
            params["market"] = self.market
        body = await self.get("/search", params)
        results = []
        for kind in ("albums", "tracks", "episodes"):
            for item in (body.get(kind) or {}).get("items") or []:
                if item and item.get("uri"):
                    results.append(search_result(item))
        return results


async def resolve_short_link(url, session):
    """spotify.link/... -> the open.spotify.com link it redirects to."""
    async with session.get(url, allow_redirects=True) as response:
        final = str(response.url)
        if parse_link(final):
            return final
        text = await response.text()
    found = _LINK.search(urllib.parse.unquote(text))
    return found.group(0) if found else None
