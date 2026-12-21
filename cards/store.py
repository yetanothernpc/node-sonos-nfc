"""The list of cards, in SQLite. A card moves new -> printed (given a number) -> written."""

import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    uri TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    tracks TEXT NOT NULL DEFAULT '[]',
    art_url TEXT,
    album_uri TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    number INTEGER,
    card_uid TEXT,
    added REAL NOT NULL,
    printed REAL,
    written REAL
);
"""

EDITABLE = ("title", "subtitle", "tracks")


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    @staticmethod
    def _card(row):
        if row is None:
            return None
        card = dict(row)
        card["tracks"] = json.loads(card["tracks"])
        return card

    def add(self, card):
        cursor = self.db.execute(
            "INSERT INTO cards (kind, uri, title, subtitle, tracks, art_url, album_uri, added) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (card["kind"], card["uri"], card.get("title", ""), card.get("subtitle", ""),
             json.dumps(card.get("tracks") or []), card.get("art_url"), card.get("album_uri"),
             time.time()),
        )
        self.db.commit()
        return self.get(cursor.lastrowid)

    def get(self, card_id):
        return self._card(self.db.execute("SELECT * FROM cards WHERE id = ?",
                                          (card_id,)).fetchone())

    def find_uri(self, uri):
        """Cards already made for this music."""
        rows = self.db.execute("SELECT * FROM cards WHERE uri = ? ORDER BY id", (uri,))
        return [self._card(r) for r in rows]

    def all(self):
        rows = self.db.execute(
            "SELECT * FROM cards ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'printed' THEN 1 "
            "ELSE 2 END, COALESCE(number, 0) DESC, id DESC")
        return [self._card(r) for r in rows]

    def update(self, card_id, changes):
        fields = {k: v for k, v in changes.items() if k in EDITABLE}
        if "tracks" in fields:
            fields["tracks"] = json.dumps([str(t) for t in fields["tracks"]])
        if fields:
            self.db.execute(
                "UPDATE cards SET %s WHERE id = ?" % ", ".join("%s = ?" % k for k in fields),
                (*fields.values(), card_id))
            self.db.commit()
        return self.get(card_id)

    def replace_music(self, card_id, card):
        """E.g. a track card becomes its album."""
        self.db.execute(
            "UPDATE cards SET kind = ?, uri = ?, title = ?, subtitle = ?, tracks = ?, "
            "art_url = ?, album_uri = ? WHERE id = ?",
            (card["kind"], card["uri"], card.get("title", ""), card.get("subtitle", ""),
             json.dumps(card.get("tracks") or []), card.get("art_url"), card.get("album_uri"),
             card_id))
        self.db.commit()
        return self.get(card_id)

    def delete(self, card_id):
        self.db.execute("DELETE FROM cards WHERE id = ?", (card_id,))
        self.db.commit()

    def mark_printed(self, card_ids):
        """Give cards that don't have one yet the next numbers, in the order given."""
        next_number = (self.db.execute("SELECT MAX(number) FROM cards").fetchone()[0] or 0) + 1
        now = time.time()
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
        return [self.get(i) for i in card_ids]

    def mark_written(self, card_id, card_uid):
        self.db.execute(
            "UPDATE cards SET status = 'written', written = ?, card_uid = ? WHERE id = ?",
            (time.time(), card_uid, card_id))
        self.db.commit()
        return self.get(card_id)

    def set_status(self, card_id, status):
        if status in ("new", "printed", "written"):
            self.db.execute("UPDATE cards SET status = ? WHERE id = ?", (status, card_id))
            self.db.commit()
        return self.get(card_id)
