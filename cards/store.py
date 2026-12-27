"""The list of cards, in SQLite.

Spotify's developer terms allow keeping Spotify's own data (names, track lists, cover art) only
as a temporary cache. So the two are kept apart:

- cards:   what is ours to keep: the Spotify link a card plays, its number, whether it has
           been printed or written, and which sticker it was written to
- details: Spotify's data for a card, fetched when needed and deleted after a while
           (see DETAILS_TTL); fetched again if it's needed after that
"""

import json
import os
import sqlite3
import time

DAY = 24 * 3600
# How long Spotify's data for a card is kept, by the card's status. A card whose text you
# edited is kept for EDITED_TTL after the last edit, whatever its status, so the edits are still
# there when you print (or print again).
DETAILS_TTL = {"new": 7 * DAY, "printed": 7 * DAY, "written": 1 * DAY}
EDITED_TTL = 30 * DAY

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    uri TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    number INTEGER,
    card_uid TEXT,
    added REAL NOT NULL,
    printed REAL,
    written REAL
);
CREATE TABLE IF NOT EXISTS details (
    card_id INTEGER PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    tracks TEXT NOT NULL DEFAULT '[]',
    art_url TEXT,
    album_uri TEXT,
    edited REAL NOT NULL DEFAULT 0,  -- when the text was last edited; 0 if never
    fetched REAL NOT NULL
);
"""

EDITABLE = ("title", "subtitle", "tracks")
STATUSES = ("new", "printed", "written")


class Store:
    def __init__(self, path, clock=time.time):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.clock = clock
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    # --- cards ---

    _SELECT = ("SELECT cards.*, details.title, details.subtitle, details.tracks, "
               "details.art_url, details.album_uri, details.edited, details.fetched "
               "FROM cards LEFT JOIN details ON details.card_id = cards.id")

    @staticmethod
    def _card(row):
        if row is None:
            return None
        card = dict(row)
        card["has_details"] = card["fetched"] is not None
        card["tracks"] = json.loads(card["tracks"]) if card["tracks"] else []
        for key in ("title", "subtitle"):
            card[key] = card[key] or ""
        card["edited"] = bool(card["edited"])
        return card

    def add(self, kind, uri):
        cursor = self.db.execute("INSERT INTO cards (kind, uri, added) VALUES (?, ?, ?)",
                                 (kind, uri, self.clock()))
        self.db.commit()
        return cursor.lastrowid

    def get(self, card_id):
        return self._card(self.db.execute(self._SELECT + " WHERE cards.id = ?",
                                          (card_id,)).fetchone())

    def find_uri(self, uri):
        rows = self.db.execute(self._SELECT + " WHERE cards.uri = ? ORDER BY cards.id", (uri,))
        return [self._card(r) for r in rows]

    def all(self):
        rows = self.db.execute(
            self._SELECT + " ORDER BY CASE cards.status WHEN 'new' THEN 0 WHEN 'printed' THEN 1 "
            "ELSE 2 END, COALESCE(cards.number, 0) DESC, cards.id DESC")
        return [self._card(r) for r in rows]

    def set_music(self, card_id, kind, uri):
        """E.g. a track card becomes its album."""
        self.db.execute("UPDATE cards SET kind = ?, uri = ? WHERE id = ?", (kind, uri, card_id))
        self.db.execute("DELETE FROM details WHERE card_id = ?", (card_id,))
        self.db.commit()

    def delete(self, card_id):
        self.db.execute("DELETE FROM details WHERE card_id = ?", (card_id,))
        self.db.execute("DELETE FROM cards WHERE id = ?", (card_id,))
        self.db.commit()

    def next_number(self):
        return (self.db.execute("SELECT MAX(number) FROM cards").fetchone()[0] or 0) + 1

    def mark_printed(self, card_ids):
        """Give cards that don't have one yet the next numbers, in the order given."""
        next_number = self.next_number()
        now = self.clock()
        for card_id in card_ids:
            card = self.get(card_id)
            if card is None:
                continue
            if card["number"] is None:
                self.db.execute("UPDATE cards SET number = ? WHERE id = ?",
                                (next_number, card_id))
                next_number += 1
            if card["status"] == "new":
                self.db.execute("UPDATE cards SET status = 'printed', printed = ? WHERE id = ?",
                                (now, card_id))
        self.db.commit()

    def mark_written(self, card_id, card_uid):
        self.db.execute(
            "UPDATE cards SET status = 'written', written = ?, card_uid = ? WHERE id = ?",
            (self.clock(), card_uid, card_id))
        self.db.commit()

    def set_status(self, card_id, status):
        if status in STATUSES:
            self.db.execute("UPDATE cards SET status = ? WHERE id = ?", (status, card_id))
            self.db.commit()

    # --- Spotify's details (a temporary cache) ---

    def save_details(self, card_id, details):
        self.db.execute(
            "INSERT OR REPLACE INTO details (card_id, title, subtitle, tracks, art_url, "
            "album_uri, edited, fetched) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
            (card_id, details.get("title", ""), details.get("subtitle", ""),
             json.dumps(details.get("tracks") or []), details.get("art_url"),
             details.get("album_uri"), self.clock()))
        self.db.commit()

    def edit_details(self, card_id, changes):
        fields = {k: v for k, v in changes.items() if k in EDITABLE}
        if "tracks" in fields:
            fields["tracks"] = json.dumps([str(t) for t in fields["tracks"]])
        if fields:
            self.db.execute(
                "UPDATE details SET %s, edited = ? WHERE card_id = ?"
                % ", ".join("%s = ?" % k for k in fields),
                (*fields.values(), self.clock(), card_id))
            self.db.commit()

    def expired_details(self):
        """Card IDs whose cached Spotify data is past its time."""
        now = self.clock()
        expired = []
        # (a download's details aren't Spotify's: they stay as long as the card)
        rows = self.db.execute("SELECT details.card_id, details.edited, details.fetched, "
                               "cards.status FROM details JOIN cards ON cards.id = details.card_id "
                               "WHERE cards.kind != 'local'")
        for row in rows:
            keep_until = row["fetched"] + DETAILS_TTL.get(row["status"], DAY)
            if row["edited"]:
                # (an edit from before edit times were kept is counted from the fetch)
                edited_at = row["edited"] if row["edited"] > 1 else row["fetched"]
                keep_until = max(keep_until, edited_at + EDITED_TTL)
            if now > keep_until:
                expired.append(row["card_id"])
        return expired

    def drop_details(self, card_ids):
        self.db.executemany("DELETE FROM details WHERE card_id = ?", [(i,) for i in card_ids])
        self.db.commit()
