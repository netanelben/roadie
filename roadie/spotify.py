"""Spotify Web API: sign-in (Authorization Code + PKCE, no client secret) and playlist reading.

Only metadata of playlists the user owns or collaborates on is read. Nothing here downloads
or analyses audio.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import threading
import time
from urllib.parse import quote, urlencode

import httpx

from .accounts import Accounts, User
from .config import env
from .models import Track, make_id
from .normalize import split_title

AUTHORIZE = "https://accounts.spotify.com/authorize"
TOKEN = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = "playlist-read-private playlist-read-collaborative"
MAX_TRACKS = 300
ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")


class SpotifyError(Exception):
    """Message is safe to show to the user."""


class NeedsSignIn(SpotifyError):
    pass


def client_id() -> str:
    return env("ROADIE_SPOTIFY_CLIENT_ID")


def demo_mode() -> bool:
    """A pretend Spotify for previews. Ignored once a real Client ID is set."""
    return env("ROADIE_SPOTIFY_DEMO") == "1" and not client_id()


def enabled() -> bool:
    return bool(client_id()) or demo_mode()


def allowed_ids() -> set[str]:
    if demo_mode():
        return {"demo-owner", "demo-friend"}
    return {x.strip() for x in env("ROADIE_SPOTIFY_ALLOW").split(",") if x.strip()}


def new_verifier() -> str:
    return secrets.token_urlsafe(64)  # 86 chars (allowed: 43-128)


def challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorize_url(redirect_uri: str, state: str, verifier: str) -> str:
    base = "/demo-spotify/authorize" if demo_mode() else AUTHORIZE
    return base + "?" + urlencode({
        "client_id": client_id() or "demo", "response_type": "code", "redirect_uri": redirect_uri,
        "scope": SCOPES, "state": state, "code_challenge_method": "S256",
        "code_challenge": challenge(verifier)})


def _http() -> httpx.Client:
    if demo_mode():
        from .fake_spotify import FAKE
        return httpx.Client(transport=FAKE.transport())
    return httpx.Client(timeout=20)


def _request(method: str, url: str, **kw) -> httpx.Response:
    try:
        with _http() as http:
            return http.request(method, url, **kw)
    except httpx.HTTPError:
        raise SpotifyError("Couldn't reach Spotify. Try again in a minute.") from None


def _token(data: dict) -> dict:
    r = _request("POST", TOKEN, data={"client_id": client_id() or "demo", **data})
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code == 200 and body.get("access_token"):
        return body
    if body.get("error") == "invalid_grant":
        raise NeedsSignIn("Your Spotify connection has expired. Sign in with Spotify again.")
    raise SpotifyError(f"Spotify sign-in failed (HTTP {r.status_code}).")


def _get(path: str, access_token: str, **params) -> dict:
    r = _request("GET", API + path, params=params, headers={"Authorization": f"Bearer {access_token}"})
    if r.status_code == 200:
        return r.json()
    if r.status_code == 401:
        raise NeedsSignIn("Your Spotify connection has expired. Sign in with Spotify again.")
    if r.status_code == 429:
        wait = r.headers.get("Retry-After", "")
        raise SpotifyError("Spotify's request limit was reached. Try again "
                           + (f"in {wait} seconds." if wait.isdigit() else "later."))
    if r.status_code == 403:
        raise SpotifyError("Spotify refused access. The account must be added under User Management in "
                           "the Spotify app, and only playlists you own or collaborate on can be read.")
    if r.status_code == 404:
        raise SpotifyError("Spotify can't find that playlist any more.")
    raise SpotifyError(f"Spotify returned an error (HTTP {r.status_code}).")


def sign_in(code: str, verifier: str, redirect_uri: str) -> User:
    tok = _token({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                  "code_verifier": verifier})
    if not tok.get("refresh_token"):
        raise SpotifyError("Spotify didn't return a refresh token.")
    me = _get("/me", tok["access_token"])
    return User(str(me["id"]), str(me.get("display_name") or me["id"])[:80], tok["access_token"],
                time.time() + float(tok.get("expires_in", 3600)), tok["refresh_token"])


_refresh_lock = threading.Lock()


def access_token(acc: Accounts, user_id: str, force: bool = False, stale: str = "") -> str:
    with _refresh_lock:
        u = acc.get_user(user_id)
        if u is None:
            raise NeedsSignIn("Sign in with Spotify again.")
        if u.expires > time.time() + 60 and not (force and u.access_token == stale):
            return u.access_token
        tok = _token({"grant_type": "refresh_token", "refresh_token": u.refresh_token})
        u.access_token = tok["access_token"]
        u.expires = time.time() + float(tok.get("expires_in", 3600))
        u.refresh_token = tok.get("refresh_token") or u.refresh_token
        acc.update_tokens(u)
        return u.access_token


def _user_get(acc: Accounts, user_id: str, path: str, **params) -> dict:
    tok = access_token(acc, user_id)
    try:
        return _get(path, tok, **params)
    except NeedsSignIn:
        return _get(path, access_token(acc, user_id, force=True, stale=tok), **params)


def playlists(acc: Accounts, user_id: str) -> list[dict]:
    out, offset = [], 0
    while offset < 1000:
        data = _user_get(acc, user_id, "/me/playlists", limit=50, offset=offset)
        items = data.get("items") or []
        for p in items:
            if p and ID_RE.match(str(p.get("id", ""))) and (
                    (p.get("owner") or {}).get("id") == user_id or p.get("collaborative")):
                count = (p.get("items") or p.get("tracks") or {}).get("total")
                out.append({"id": p["id"], "name": str(p.get("name") or "Untitled")[:80], "count": count})
        offset += 50
        if not items or offset >= int(data.get("total") or 0):
            break
    return out


def playlist_tracks(acc: Accounts, user_id: str, playlist_id: str) -> tuple[str, list[Track], int]:
    """(name, tracks in playlist order, number of entries skipped: local files, episodes…)."""
    if not ID_RE.match(playlist_id):
        raise SpotifyError("That isn't a playlist ID.")
    path = f"/playlists/{quote(playlist_id, safe='')}"
    name = str(_user_get(acc, user_id, path, fields="name").get("name") or "Untitled")[:80]
    tracks: list[Track] = []
    seen: set[str] = set()
    skipped = offset = 0
    while True:
        data = _user_get(acc, user_id, path + "/items", limit=50, offset=offset)
        entries = data.get("items") or []
        total = int(data.get("total") or 0)
        if total > MAX_TRACKS:
            raise SpotifyError(f"This playlist has {total} tracks; roadie imports up to {MAX_TRACKS}.")
        for entry in entries:
            t = _track((entry or {}).get("item"), (entry or {}).get("is_local"), playlist_id)
            if t is None:
                skipped += 1
            elif t.spotify_url not in seen:
                seen.add(t.spotify_url)
                tracks.append(t)
        offset += 50
        if not entries or offset >= total:
            return name, tracks, skipped


def _track(item: dict | None, is_local, playlist_id: str) -> Track | None:
    if not item or is_local or item.get("is_local") or item.get("type", "track") != "track" \
            or not ID_RE.match(str(item.get("id") or "")):
        return None
    artists = ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))
    # split_title only: the artist clean-up is for OCR noise and would damage correct names
    title, mix, featuring = split_title(str(item.get("name") or ""))
    return Track(id=make_id(artists, title, mix), artist=artists, title=title, mix=mix,
                 featuring=featuring, sources=f"spotify:{playlist_id}",
                 spotify_url=f"https://open.spotify.com/track/{item['id']}")


def merge(existing: list[Track], fresh: list[Track], seen: set[str]) -> tuple[list[Track], int, int]:
    """Bring `existing` in line with the playlist without losing edits.

    Rows still in the playlist keep every edited field. Rows you added yourself stay. Rows you
    deleted (in `seen`, the previous sync, but no longer in the CSV) stay deleted.
    """
    fresh_urls = {t.spotify_url for t in fresh}
    kept = [t for t in existing
            if not t.sources.startswith("spotify:") or t.spotify_url in fresh_urls]
    have = {t.spotify_url for t in kept if t.spotify_url}
    added = [t for t in fresh if t.spotify_url not in have and t.spotify_url not in seen]
    ids = {t.id for t in kept}
    for t in added:
        base, n = t.id, 2
        while t.id in ids:
            t.id, n = f"{base}-{n}", n + 1
        ids.add(t.id)
    return kept + added, len(added), len(existing) - len(kept)
