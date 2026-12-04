import csv
import io
import math
import struct
import sys
import time
import wave
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from roadie import spotify, web
from roadie.accounts import Accounts, User
from roadie.fake_spotify import FAKE
from roadie.models import Track, read_tracks

HTML = {"accept": "text/html"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    FAKE.reset()
    monkeypatch.setenv("ROADIE_DATA", str(tmp_path))
    monkeypatch.setenv("ROADIE_PASSWORD", "s3cret")
    monkeypatch.setenv("ROADIE_SPOTIFY_DEMO", "1")
    monkeypatch.setenv("ROADIE_PUBLIC_URL", "http://testserver")
    for k in ("ROADIE_DEV", "ROADIE_SPOTIFY_CLIENT_ID", "RAILWAY_PUBLIC_DOMAIN"):
        monkeypatch.delenv(k, raising=False)
    with TestClient(web.app) as c:
        yield c


def browser():
    return TestClient(web.app)


def sign_in(c, user="demo-owner", password="s3cret"):
    r = c.get("/spotify/login", follow_redirects=False)
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    assert q["code_challenge_method"] == "S256"
    return c.post("/demo-spotify/authorize", data={"user": user, "state": q["state"], "password": password,
                  "code_challenge": q["code_challenge"]}, follow_redirects=False)


def finish(c, r):
    return c.get(r.headers["location"], follow_redirects=False)


def login(user="demo-owner"):
    c = browser()
    assert finish(c, sign_in(c, user)).status_code == 303
    return c


def wait(c, sid):
    end = time.time() + 60
    while time.time() < end:
        s = c.get(f"/sets/{sid}/status").json()
        if s["status"] not in ("queued", "running"):
            return s
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def do_import(c, pid="demoWarmup"):
    r = c.post(f"/playlists/{pid}/import", follow_redirects=False)
    assert r.status_code == 303, r.text
    sid = r.headers["location"].rsplit("/", 1)[1]
    s = wait(c, sid)
    assert s["status"] == "done", s["log"]
    return sid


def rows(sid):
    return read_tracks(web.sets_dir() / sid / "output" / "tracks.csv")


# --- sign-in

def test_login_page_and_redirects(app):
    assert app.get("/", headers=HTML, follow_redirects=False).headers["location"] == "/login"
    assert "Continue with Spotify" in app.get("/login").text
    assert app.get("/privacy").status_code == app.get("/terms").status_code == 200


def test_only_invited(app):
    c = browser()
    r = finish(c, sign_in(c, "demo-stranger"))
    assert r.status_code == 403 and "demo-stranger" in r.text
    assert web.accounts().get_user("demo-stranger") is None
    assert c.get("/").status_code == 401


def test_real_mode_allowlist_is_empty_by_default(monkeypatch):
    monkeypatch.setenv("ROADIE_SPOTIFY_CLIENT_ID", "abc")
    monkeypatch.setenv("ROADIE_SPOTIFY_DEMO", "1")
    monkeypatch.delenv("ROADIE_SPOTIFY_ALLOW", raising=False)
    assert spotify.allowed_ids() == set() and not spotify.demo_mode()
    assert spotify.authorize_url("u", "s", "v" * 50).startswith("https://accounts.spotify.com/authorize?")


def test_removing_invitation_ends_access(app, monkeypatch):
    c = login()
    assert c.get("/").status_code == 200
    monkeypatch.setattr(spotify, "allowed_ids", lambda: set())
    assert c.get("/").status_code == 401


def test_demo_needs_password_and_is_off_by_default(app, monkeypatch):
    c = browser()
    assert "wrong=1" in sign_in(c, password="nope").headers["location"]
    monkeypatch.delenv("ROADIE_SPOTIFY_DEMO")
    assert c.get("/demo-spotify/authorize").status_code == 404
    assert c.get("/spotify/login").status_code == 404


def test_state_is_single_use_and_browser_bound(app):
    c = browser()
    r = sign_in(c)
    assert finish(browser(), r).status_code == 400  # link opened in someone else's browser
    assert finish(c, r).status_code == 303
    assert finish(c, r).status_code == 400


def test_admin_session_ends_when_password_changes(app, monkeypatch):
    c = browser()
    c.post("/login", data={"password": "s3cret"})
    assert c.get("/").status_code == 200
    monkeypatch.setenv("ROADIE_PASSWORD", "other")
    assert c.get("/").status_code == 401


def test_cross_site_and_big_anonymous_posts_refused(app):
    c = login()
    assert c.post("/playlists/demoWarmup/import", headers={"origin": "https://evil.example"}).status_code == 403
    assert c.post("/logout", headers={"origin": "null"}).status_code == 403
    assert browser().post("/sets", content=b"x" * 70_000).status_code == 401


# --- isolation

def test_users_are_isolated(app):
    a, b = login(), login("demo-friend")
    sid = do_import(a)
    admin = browser()
    admin.post("/login", data={"password": "s3cret"})
    for other in (b, admin):
        for url in ("", "/status", "/zip", "/out/tracks.csv"):
            assert other.get(f"/sets/{sid}{url}").status_code == 404
        assert other.post(f"/sets/{sid}/rerun").status_code == 404
        assert sid not in other.get("/").text
    assert b.post(f"/sets/{sid}/refresh").status_code == 404
    assert b.post("/playlists/demoWarmup/import").status_code == 502
    assert b.post("/sets", data={"name": "x"}, files={"files": ("a.png", b"x")}).status_code == 403
    assert sid in a.get("/").text


# --- playlists

def test_import_lists_tracks_and_never_downloads(app):
    c = login()
    page = c.get("/playlists").text
    assert "Friday warm-up" in page and "Someone else" not in page
    sid = do_import(c)
    ts = rows(sid)
    assert [t.title for t in ts] == ["Glue", "Opus", "Strobe", "Cola"]
    assert ts[2].mix == "Radio Edit" and ts[3].artist == "CamelPhat, Elderbrook"
    assert "1 skipped" in c.get(f"/sets/{sid}").text
    assert c.post("/playlists/demoWarmup/import", follow_redirects=False).headers["location"].endswith(sid)
    buy = c.get(f"/sets/{sid}/out/buylist.html").text
    assert "Open in Spotify" in buy and "spotDL" not in buy
    c.post(f"/sets/{sid}/rerun", data={"download": "on"})
    s = wait(c, sid)
    assert s["kind"] == "sync" and s["options"]["download"] is False and "Downloading" not in s["log"]


def test_download_stage_skips_synced_tracks(tmp_path, monkeypatch):
    from roadie import download
    from roadie.config import Paths
    from roadie.models import write_tracks
    monkeypatch.setattr(download, "PATHS", Paths(tmp_path))
    monkeypatch.setattr(download, "download_one", lambda t: pytest.fail("tried to download"))
    monkeypatch.setattr(download.shutil, "which", lambda x: x)
    write_tracks(tmp_path / "output" / "tracks.csv", [Track("a", "A", "B", sources="spotify:x")])
    download.run()


def test_runner_refuses_download_for_synced_set(app, monkeypatch):
    c = login()
    monkeypatch.setattr(web, "build_commands", lambda k, o: [("x", [sys.executable, "-c", "1", "download"])])
    r = c.post("/playlists/demoPeak/import", follow_redirects=False)
    s = wait(c, r.headers["location"].rsplit("/", 1)[1])
    assert s["status"] == "failed" and "refusing" in s["log"]


def test_refresh_keeps_edits(app):
    c = login()
    sid = do_import(c)
    f = web.sets_dir() / sid / "output" / "tracks.csv"
    data = list(csv.DictReader(io.StringIO(f.read_text())))
    data[0].update(key="Am", bpm="124")                 # edit
    data = [d for d in data if d["title"] != "Strobe"]  # delete a row
    data.append({**dict.fromkeys(data[0], ""), "id": "mine", "artist": "Me", "title": "Own track"})
    out = io.StringIO()
    w = csv.DictWriter(out, data[0].keys())
    w.writeheader()
    w.writerows(data)
    c.post(f"/sets/{sid}/rerun", files={"tracks": ("t.csv", out.getvalue().encode())})
    wait(c, sid)
    assert c.post(f"/sets/{sid}/refresh", follow_redirects=False).status_code == 303
    wait(c, sid)
    ts = {t.title: t for t in rows(sid)}
    assert list(ts) == ["Glue", "Cola", "Own track", "Innerbloom", "Inspector Norse"]
    assert ts["Glue"].key and ts["Glue"].bpm == "124" and ts["Glue"].key_source == "manual"


def test_merge_gives_clashing_ids_a_suffix():
    a = Track("x", "A", "B", spotify_url="u1", sources="spotify:p")
    b = Track("x", "A", "B", spotify_url="u2", sources="spotify:p")
    assert [t.id for t in spotify.merge([], [a, b], set())[0]] == ["x", "x-2"]


# --- API behaviour

def test_expired_token_is_refreshed_and_kept(app):
    c = login()
    u = web.accounts().get_user("demo-owner")
    u.expires = 0
    web.accounts().update_tokens(u)
    assert c.get("/playlists").status_code == 200
    v = web.accounts().get_user("demo-owner")
    assert v.access_token != u.access_token and v.refresh_token == u.refresh_token


def test_revoked_asks_to_sign_in_again(app):
    c = login()
    FAKE.revoked.add("demo-owner")
    r = c.get("/playlists")
    assert r.status_code == 502 and "/spotify/login" in r.text


@pytest.mark.parametrize("status,headers,text", [
    (429, {"Retry-After": "7"}, "in 7 seconds"), (403, {}, "User Management"), (500, {}, "HTTP 500")])
def test_api_errors_are_explained(app, status, headers, text):
    c = login()
    FAKE.status_override = (status, headers)
    assert text in c.get("/playlists").text


def test_paging_and_size_limit(app):
    c = login()
    many = [{"item": {"type": "track", "id": f"t{i}", "name": f"Song {i}", "artists": [{"name": "A"}]}}
            for i in range(120)]
    FAKE.lists.append(("big", "Big", "demo-owner", False, many, many))
    FAKE.lists.append(("huge", "Huge", "demo-owner", False, many * 3, many))
    name, ts, _ = spotify.playlist_tracks(web.accounts(), "demo-owner", "big")
    assert name == "Big" and len(ts) == 120
    assert "up to 300" in c.post("/playlists/huge/import").text


# --- purchased files

def tone(freqs, seconds=12, rate=22050):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        frames = bytearray()
        for i in range(seconds * rate):
            t = i / rate
            click = math.exp(-((t % 0.5) * 60)) * 0.5
            v = sum(math.sin(2 * math.pi * f * t) for f in freqs) / len(freqs) * 0.3 + click * math.sin(900 * t)
            frames += struct.pack("<h", int(max(-1, min(1, v)) * 32000))
        w.writeframes(bytes(frames))
    return buf.getvalue()


def test_purchased_file_gives_key_and_is_deleted(app):
    c = login()
    sid = do_import(c)
    r = c.post(f"/sets/{sid}/purchased", follow_redirects=False, files=[
        ("files", ("Bicep - Glue.wav", tone([220, 261.63, 329.63]), "audio/wav")),
        ("files", ("../../zzz unrelated.wav", tone([220], 1), "audio/wav"))])
    assert r.status_code == 303
    s = wait(c, sid)
    assert s["status"] == "done", s["log"]
    glue = next(t for t in rows(sid) if t.title == "Glue")
    assert glue.key and glue.bpm and glue.download_status == "purchased" and glue.key_source == "analysis"
    assert "unrelated" in s["log"]
    assert not list(web.data_dir().rglob("*.wav"))
    assert "bought · " in c.get(f"/sets/{sid}/out/buylist.html").text


def test_purchased_rejects_non_audio(app):
    c = login()
    sid = do_import(c)
    assert c.post(f"/sets/{sid}/purchased", files={"files": ("a.exe", b"x")}).status_code == 400


# --- disconnect

def test_disconnect_deletes_only_that_person(app):
    a, b = login(), login("demo-friend")
    a2 = login()
    sa, sb = do_import(a), do_import(b, "demoFriendSet")
    assert a.post("/account/disconnect").status_code == 400
    assert a.post("/account/disconnect", data={"confirm": "yes"}).status_code == 200
    assert not (web.sets_dir() / sa).exists() and (web.sets_dir() / sb).exists()
    assert web.accounts().get_user("demo-owner") is None
    assert a.get("/").status_code == a2.get("/").status_code == 401
    assert b.get("/").status_code == 200
    for f in web.data_dir().glob("accounts.db*"):
        assert b"demo-owner" not in f.read_bytes()
        assert f.stat().st_mode & 0o077 == 0


def test_disconnect_stops_running_job(app, monkeypatch):
    monkeypatch.setattr(web, "build_commands", lambda k, o: [
        ("slow", [sys.executable, "-c", "import time; time.sleep(30)"])] * 2)
    c = login()
    sid = c.post("/playlists/demoPeak/import", follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    while c.get(f"/sets/{sid}/status").json()["status"] != "running" or not web.RUNNER.running:
        time.sleep(0.05)
    t = time.time()
    c.post("/account/disconnect", data={"confirm": "yes"})
    time.sleep(0.3)
    assert time.time() - t < 5 and not (web.sets_dir() / sid).exists() and not web.RUNNER.running


def test_token_update_does_not_resurrect_user(tmp_path):
    acc = Accounts(tmp_path / "a.db")
    acc.update_tokens(User("gone", "x", "a", 0, "r"))
    assert acc.get_user("gone") is None
