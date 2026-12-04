"""Pretend Spotify for tests and preview deployments (ROADIE_SPOTIFY_DEMO=1).

Speaks the same HTTP shapes as the real API through an in-process transport, so the real client
code runs unchanged. Nothing leaves the server.
"""

from __future__ import annotations

import json
import secrets
from urllib.parse import parse_qs

import httpx

from . import spotify

USERS = {"demo-owner": "Demo DJ", "demo-friend": "Demo Friend", "demo-stranger": "Uninvited Person"}

_SONGS = [
    ("Glue", ["Bicep"]), ("Opus", ["Eric Prydz"]), ("Strobe - Radio Edit", ["deadmau5"]),
    ("Losing It", ["FISHER"]), ("Cola", ["CamelPhat", "Elderbrook"]), ("Innerbloom", ["RÜFÜS DU SOL"]),
    ("Inspector Norse", ["Todd Terje"]), ("Marea (We've Lost Dancing)", ["Fred again..", "The Blessed Madonna"]),
]


def _item(n: int) -> dict:
    title, artists = _SONGS[n]
    return {"is_local": False, "item": {"type": "track", "id": f"demoTrack{n:013d}", "name": title,
                                        "artists": [{"name": a} for a in artists]}}


class FakeSpotify:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.codes: dict[str, tuple[str, str, str]] = {}
        self.fetches: dict[str, int] = {}
        self.revoked: set[str] = set()
        self.status_override: tuple[int, dict] | None = None
        self.calls: list[str] = []
        local = {"is_local": True, "item": {"type": "track", "id": None, "name": "My file", "artists": []}}
        # (id, name, owner, collaborative, first version, version served on refresh)
        self.lists = [
            ("demoWarmup", "Friday warm-up", "demo-owner", False,
             [_item(0), _item(1), _item(2), _item(4), local], [_item(0), _item(2), _item(4), _item(5), _item(6)]),
            ("demoPeak", "Peak time", "demo-owner", False, [_item(3), _item(7)], [_item(3), _item(7)]),
            ("demoFollowed", "Someone else's playlist", "other", False, [_item(1)], [_item(1)]),
            ("demoFriendSet", "Friend's private set", "demo-friend", False, [_item(5), _item(6)],
             [_item(5), _item(6)]),
        ]

    def issue_code(self, user: str, challenge: str, redirect_uri: str) -> str:
        code = secrets.token_urlsafe(16)
        self.codes[code] = (user, challenge, redirect_uri)
        return code

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(f"{req.method} {req.url.path}")
        if str(req.url) == spotify.TOKEN:
            return self._token({k: v[0] for k, v in parse_qs(req.content.decode()).items()})
        if self.status_override:
            code, headers = self.status_override
            return httpx.Response(code, headers=headers, json={})
        user = req.headers.get("Authorization", "").removeprefix("Bearer ").split("|")[0]
        if user not in USERS or user in self.revoked:
            return httpx.Response(401, json={})
        path = req.url.path.removeprefix("/v1")
        offset, limit = int(req.url.params.get("offset", 0)), int(req.url.params.get("limit", 50))
        if path == "/me":
            return httpx.Response(200, json={"id": user, "display_name": USERS[user]})
        if path == "/me/playlists":
            mine = [p for p in self.lists if p[2] == user or (p[2] == "other" and user == "demo-owner")]
            items = [{"id": p[0], "name": p[1], "owner": {"id": p[2]}, "collaborative": p[3],
                      "items": {"total": len(p[4])}} for p in mine]
            return httpx.Response(200, json={"items": items[offset:offset + limit], "total": len(items)})
        parts = path.strip("/").split("/")
        found = next((p for p in self.lists if len(parts) > 1 and p[0] == parts[1]), None)
        if found is None:
            return httpx.Response(404, json={})
        if found[2] != user and not found[3]:
            return httpx.Response(403, json={})
        if len(parts) == 2:
            return httpx.Response(200, json={"name": found[1]})
        if offset == 0:
            self.fetches[found[0]] = self.fetches.get(found[0], 0) + 1
        items = found[4] if self.fetches.get(found[0], 1) == 1 else found[5]
        return httpx.Response(200, json={"items": items[offset:offset + limit], "total": len(items)})

    def _token(self, form: dict) -> httpx.Response:
        if form.get("grant_type") == "authorization_code":
            user, challenge, uri = self.codes.pop(form.get("code", ""), ("", "", ""))
            if user and uri == form.get("redirect_uri") \
                    and spotify.challenge(form.get("code_verifier", "")) == challenge:
                self.revoked.discard(user)
                return self._ok(user, refresh=f"{user}|refresh")
        elif form.get("grant_type") == "refresh_token":
            user = form.get("refresh_token", "").split("|")[0]
            if user in USERS and user not in self.revoked:
                return self._ok(user)
        return httpx.Response(400, content=json.dumps({"error": "invalid_grant"}))

    @staticmethod
    def _ok(user: str, refresh: str = "") -> httpx.Response:
        body = {"access_token": f"{user}|{secrets.token_hex(4)}", "expires_in": 3600}
        if refresh:
            body["refresh_token"] = refresh
        return httpx.Response(200, json=body)


FAKE = FakeSpotify()
