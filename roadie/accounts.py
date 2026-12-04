"""Accounts and sign-in sessions for the web app (SQLite file in ROADIE_DATA, mode 0600).

Stored per Spotify user: Spotify ID, display name and OAuth tokens — nothing else. Session
cookies are random; only their SHA-256 is kept.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SESSION_SECONDS = 30 * 24 * 3600
STATE_SECONDS = 600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY, name TEXT, access_token TEXT, expires REAL, refresh_token TEXT);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, subject TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS states(state TEXT PRIMARY KEY, verifier TEXT, browser TEXT, expires REAL);
"""


@dataclass
class User:
    id: str
    name: str
    access_token: str
    expires: float
    refresh_token: str


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class Accounts:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.path = path
        with self._db() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA secure_delete=ON")
            with db:
                yield db
        finally:
            db.close()

    # --- users
    def save_user(self, u: User) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO users VALUES(?,?,?,?,?)",
                       (u.id, u.name, u.access_token, u.expires, u.refresh_token))

    def update_tokens(self, u: User) -> None:
        """Unlike save_user, never re-creates a user who disconnected in the meantime."""
        with self._db() as db:
            db.execute("UPDATE users SET access_token=?, expires=?, refresh_token=? WHERE id=?",
                       (u.access_token, u.expires, u.refresh_token, u.id))

    def get_user(self, user_id: str) -> User | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return User(*row) if row else None

    def delete_user(self, user_id: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM users WHERE id=?", (user_id,))
            db.execute("DELETE FROM sessions WHERE subject=?", (f"spotify:{user_id}",))

    # --- sessions
    def new_session(self, subject: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES(?,?,?)",
                       (_hash(token), subject, time.time() + SESSION_SECONDS))
        return token

    def session_subject(self, token: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT subject FROM sessions WHERE token=? AND expires>?",
                             (_hash(token), time.time())).fetchone()
        return row[0] if row else None

    def end_session(self, token: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE token=?", (_hash(token),))

    # --- OAuth state: single use, tied to the browser that started the sign-in
    def new_state(self, verifier: str) -> tuple[str, str]:
        state, browser = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        with self._db() as db:
            db.execute("DELETE FROM states WHERE expires<?", (time.time(),))
            db.execute("INSERT INTO states VALUES(?,?,?,?)",
                       (state, verifier, _hash(browser), time.time() + STATE_SECONDS))
        return state, browser

    def take_state(self, state: str, browser: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT verifier FROM states WHERE state=? AND browser=? AND expires>?",
                             (state, _hash(browser), time.time())).fetchone()
            if row:
                db.execute("DELETE FROM states WHERE state=?", (state,))
        return row[0] if row else None
