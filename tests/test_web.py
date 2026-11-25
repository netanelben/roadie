import sys
import time

import pytest
from fastapi.testclient import TestClient

from roadie import web

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f"
       b"\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND"
       b"\xaeB`\x82")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ROADIE_DATA", str(tmp_path))
    monkeypatch.setenv("ROADIE_PASSWORD", "s3cret")
    monkeypatch.delenv("ROADIE_DEV", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # don't run the real pipeline: one quick step that writes the files a real run would
    script = ("import os, pathlib; o = pathlib.Path(os.environ['DJ_ROOT'], 'output'); "
              "o.mkdir(exist_ok=True); (o / 'tracks.csv').write_text('id,artist,title\\nx,A,B\\n'); "
              "(o / 'buylist.html').write_text('<h1>list</h1>'); print('fake stage ran')")
    monkeypatch.setattr(web, "build_commands", lambda kind, opts: [("Fake stage", [sys.executable, "-c", script])])
    with TestClient(web.app) as c:
        yield c


AUTH = ("anyone", "s3cret")


def _wait_done(client, set_id, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        s = client.get(f"/sets/{set_id}/status", auth=AUTH).json()
        if s["status"] not in ("queued", "running"):
            return s
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_health_needs_no_login(client):
    assert client.get("/health").json() == {"ok": True}


def test_login_required(client):
    assert client.get("/").status_code == 401
    assert client.get("/", auth=("x", "wrong")).status_code == 401
    assert client.get("/", auth=AUTH).status_code == 200


def test_no_password_configured_is_refused(client, monkeypatch):
    monkeypatch.delenv("ROADIE_PASSWORD")
    assert client.get("/", auth=AUTH).status_code == 503


def test_upload_runs_job_and_serves_results(client):
    r = client.post("/sets", auth=AUTH, data={"name": "Friday warm-up", "download": "on"},
                    files=[("files", ("a.png", PNG, "image/png")), ("files", ("b.png", PNG, "image/png"))],
                    follow_redirects=False)
    assert r.status_code == 303
    set_id = r.headers["location"].rsplit("/", 1)[1]
    s = _wait_done(client, set_id)
    assert s["status"] == "done" and "fake stage ran" in s["log"]
    shots = sorted(p.name for p in (web.sets_dir() / set_id / "input" / "screenshots").iterdir())
    assert shots == ["001 a.png", "002 b.png"]
    assert client.get(f"/sets/{set_id}/out/buylist.html", auth=AUTH).text == "<h1>list</h1>"
    assert client.get(f"/sets/{set_id}/zip", auth=AUTH).headers["content-type"] == "application/zip"
    assert "Friday warm-up" in client.get("/", auth=AUTH).text


def test_upload_rejects_non_images(client):
    r = client.post("/sets", auth=AUTH, data={"name": "x"},
                    files=[("files", ("notes.txt", b"hello", "text/plain"))])
    assert r.status_code == 400


def test_no_path_traversal(client):
    r = client.post("/sets", auth=AUTH, data={"name": "t"},
                    files=[("files", ("a.png", PNG, "image/png"))], follow_redirects=False)
    set_id = r.headers["location"].rsplit("/", 1)[1]
    _wait_done(client, set_id)
    assert client.get(f"/sets/{set_id}/out/../set.json", auth=AUTH).status_code == 404
    assert client.get(f"/sets/{set_id}/out/%2e%2e/set.json", auth=AUTH).status_code == 404
    assert client.get("/sets/..%2f..%2fetc/status", auth=AUTH).status_code == 404


def test_rerun_validates_csv(client):
    r = client.post("/sets", auth=AUTH, data={"name": "t"},
                    files=[("files", ("a.png", PNG, "image/png"))], follow_redirects=False)
    set_id = r.headers["location"].rsplit("/", 1)[1]
    _wait_done(client, set_id)
    bad = client.post(f"/sets/{set_id}/rerun", auth=AUTH, files={"tracks": ("t.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert bad.status_code == 400
    ok = client.post(f"/sets/{set_id}/rerun", auth=AUTH, follow_redirects=False,
                     files={"tracks": ("t.csv", b"id,artist,title\nx,A,Fixed\n", "text/csv")})
    assert ok.status_code == 303
    _wait_done(client, set_id)


def test_build_commands_full_and_rerun():
    full = web.build_commands("full", {"title": "T", "download": False, "start": "A - B", "bpm_min": "100.0"})
    labels = [label for label, _ in full]
    assert labels == ["Reading screenshots", "Ordering the set", "Building the song list"]
    assert full[0][1][-2:] == ["--engine", "tesseract"]  # never the paid engine unless ticked
    assert full[1][1][-4:] == ["--start", "A - B", "--bpm-min", "100.0"]
    rerun = web.build_commands("rerun", {"download": True})
    assert [label for label, _ in rerun][0] == "Downloading + analysing key/BPM"
