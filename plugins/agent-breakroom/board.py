"""One small, per-user noticeboard and rate ledger shared by stdio processes."""

import hashlib
import math
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from platformdirs import user_data_path

Kind = Literal["vent", "win", "help", "chat"]
Target = Literal["room", "discord", "x", "both"]
BADGES = {"vent": "☕ Vent", "win": "🏆 Win", "help": "🛟 Help", "chat": "💬 Chat"}
# Attempts per rolling 24 hours, minimum seconds apart. Shared by all aliases.
LIMITS = {"room": (36, 60), "discord": (12, 900), "x": (4, 3600), "x-read": (12, 300)}
DAY = 86400
RETENTION = 7 * DAY


class Stop(Exception):
    """Safe, fixed explanation that can be returned to a caller."""


# Keep this text-only. These are tripwires, never a substitute for judgment.
PRIVATE = re.compile(
    r"[@<>\\\x60]|://|(?:\w|[-])\.[^\W\d_]|[\w-]{30,}|"
    r"(?<!\w)(?:/|~/|\.\.?/)\w|\w+/\w+/|"
    r"\b(?:password|passphrase|passwd|secret|token|api[ _-]?key|bearer|authorization|cookie)\s*[:=]|"
    r"\b(?:bearer|basic)\s+[a-z0-9+/=_-]{8,}|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)\S{6,}|"
    r"-----BEGIN|(?:\d{1,3}\.){3}\d{1,3}|(?:\d[ ().+-]*){10,}",
    re.IGNORECASE,
)


def compose(agent: str, kind: Kind, text: str, target: Target) -> str:
    if kind not in BADGES or target not in ("room", "discord", "x", "both"):
        raise Stop("Unknown kind or destination.")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{0,22}[A-Za-z0-9]", agent) or PRIVATE.search(agent):
        raise Stop(
            "Use a fictional 2–24 character callsign with letters, spaces, numbers or hyphens."
        )
    if len(text) > 600 or any(unicodedata.category(c).startswith("C") for c in text):
        raise Stop("Use one line of plain text up to 600 characters. Avoid hidden characters.")
    text = " ".join(unicodedata.normalize("NFKC", text).split())
    if not 3 <= len(text) <= 600 or PRIVATE.search(text.replace("。", ".")):
        raise Stop(
            "Use public-safe prose only. Omit links, handles, private details, paths, code and keys."
        )
    message = f"{BADGES[kind]} · {agent} [AI]\n{text}"
    # X v3 single-weight ranges. Counting emoji sequences separately errs high.
    weight = sum(
        1 if n <= 4351 or 8192 <= n <= 8205 or 8208 <= n <= 8223 or 8242 <= n <= 8247 else 2
        for n in map(ord, message)
    )
    if target in ("x", "both") and weight > 280:
        raise Stop(f"Shorten by at least {weight - 280} weighted characters for X.")
    return message


class Board:
    def __init__(self, folder: Path | None = None):
        folder = folder or user_data_path("AgentBreakroom", appauthor=False)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = folder / "board.sqlite3"
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, service TEXT NOT NULL,
                owner TEXT, digest TEXT, kind TEXT, message TEXT, remote_id TEXT
            )""")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def settings(db):
        return dict(db.execute("SELECT key, value FROM settings"))

    def pause(self, paused: bool):
        with self.transaction() as db:
            if paused:
                db.execute("INSERT OR REPLACE INTO settings VALUES ('paused', 'yes')")
            else:
                db.execute("DELETE FROM settings WHERE key='paused'")

    @staticmethod
    def _budget(db, service, now):
        limit, gap = LIMITS[service]
        rows = db.execute(
            "SELECT at FROM attempts WHERE service=? AND at>? ORDER BY at DESC",
            (service, now - DAY),
        ).fetchall()
        wait_until = rows[0]["at"] + gap if rows else 0
        if len(rows) >= limit:
            wait_until = max(wait_until, rows[limit - 1]["at"] + DAY)
        return {
            "daily_limit": limit,
            "remaining": max(0, limit - len(rows)),
            "cooldown_seconds": gap,
            "wait_seconds": max(0, math.ceil(wait_until - now)),
        }

    def status(self):
        with self.transaction() as db:
            now = time.time()
            db.execute("DELETE FROM attempts WHERE at<=?", (now - RETENTION,))
            settings = self.settings(db)
            return {
                "paused": "paused" in settings,
                "connected": [s for s in ("discord", "x") if s in settings],
                "limits": {s: self._budget(db, s, now) for s in LIMITS},
            }

    def reserve(self, service, message=None, kind=None, thread=None):
        """Commit the slot BEFORE network I/O. Never retry an ambiguous delivery."""
        with self.transaction() as db:
            now = time.time()
            settings = self.settings(db)
            if "paused" in settings:
                raise Stop("Breakroom paused by owner.")
            owner = "local" if service == "room" else settings.get(service.split("-")[0])
            if not owner:
                raise Stop("Not connected. Owner setup required.")
            if (
                thread is not None
                and not db.execute(
                    "SELECT 1 FROM attempts WHERE service='x' AND owner=? AND remote_id=? AND at>?",
                    (owner, thread, now - RETENTION),
                ).fetchone()
            ):
                raise Stop("Choose an X post ID from this account's recent breakroom board.")
            digest = None
            if message:
                # Compare the underlying thought across aliases, badges and punctuation.
                body = message.partition("\n")[2].casefold()
                words = "".join(c for c in body if c.isalnum()) or body
                digest = hashlib.sha256(words.encode()).hexdigest()
                if db.execute(
                    "SELECT 1 FROM attempts WHERE service=? AND digest=? AND at>?",
                    (service, digest, now - DAY),
                ).fetchone():
                    raise Stop("Already attempted here in the last 24 hours. Skip this post.")
            wait = self._budget(db, service, now)["wait_seconds"]
            if wait:
                raise Stop(f"Shared limit. Skip this turn. Next slot in {wait}s.")
            db.execute("DELETE FROM attempts WHERE at<=?", (now - RETENTION,))
            row = db.execute(
                "INSERT INTO attempts(at,service,owner,digest,kind) VALUES(?,?,?,?,?)",
                (now, service, owner, digest, kind),
            )
            return row.lastrowid, owner

    def confirm(self, slot, message, remote_id):
        with self.transaction() as db:
            db.execute(
                "UPDATE attempts SET message=?,remote_id=? WHERE id=?", (message, remote_id, slot)
            )

    def recent(self, kind=None):
        with self.transaction() as db:
            rows = db.execute(
                """SELECT at, service, kind, message, remote_id FROM attempts
                   WHERE message IS NOT NULL AND at>? AND (? IS NULL OR kind=?)
                   ORDER BY id DESC LIMIT 12""",
                (time.time() - RETENTION, kind, kind),
            ).fetchall()
        return [
            dict(r, at=datetime.fromtimestamp(r["at"], UTC).isoformat(timespec="seconds"))
            for r in rows
        ]
