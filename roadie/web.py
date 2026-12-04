"""roadie web app: upload screenshots from your phone, run the pipeline, get the song list.

Each set lives in its own folder under ROADIE_DATA (default ./data):

    data/sets/<set-id>/input/screenshots/…   uploaded images
    data/sets/<set-id>/output/…              tracks.csv, setlist, buylist.html, downloads, covers
    data/sets/<set-id>/job.json, job.log     status + log of the last job

Jobs run one at a time as `python roadie.py …` sub-processes with DJ_ROOT pointing at the set
folder, so every stage works exactly as it does on the command line.

Run locally:   ROADIE_PASSWORD=… uvicorn roadie.web:app --port 8000
Settings:      ROADIE_PASSWORD (required unless ROADIE_DEV=1), ROADIE_DATA, ROADIE_MAX_UPLOAD_MB
Spotify:       ROADIE_SPOTIFY_CLIENT_ID, ROADIE_SPOTIFY_ALLOW, ROADIE_PUBLIC_URL (see README)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import io
import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from . import fake_spotify, spotify
from .accounts import SESSION_SECONDS, STATE_SECONDS, Accounts
from .config import ROOT, env
from .importer import PURCHASE_EXT
from .models import read_tracks, write_tracks

log = logging.getLogger("web")

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
MAX_REQUEST = 600 * 1024 * 1024  # one upload, all files together
SET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def data_dir() -> Path:
    return Path(env("ROADIE_DATA") or ROOT / "data").resolve()


def sets_dir() -> Path:
    return data_dir() / "sets"


def max_upload_bytes() -> int:
    try:
        return int(float(env("ROADIE_MAX_UPLOAD_MB") or 25) * 1024 * 1024)
    except ValueError:
        return 25 * 1024 * 1024


# --- auth ------------------------------------------------------------------------
# Two kinds of user: the admin (ROADIE_PASSWORD; owns the screenshot sets) and invited Spotify
# users (ROADIE_SPOTIFY_ALLOW; each sees only their own synced sets).

COOKIE = "roadie_session"
STATE_COOKIE = "roadie_oauth"
_basic = HTTPBasic(auto_error=False, realm="roadie")
_accounts: dict[Path, Accounts] = {}


def accounts() -> Accounts:
    path = data_dir() / "accounts.db"
    if path not in _accounts or not path.exists():
        _accounts[path] = Accounts(path)
    return _accounts[path]


@dataclass(frozen=True)
class Who:
    owner: str  # "" = admin, else the Spotify ID
    name: str

    @property
    def admin(self) -> bool:
        return not self.owner


ADMIN = Who("", "Admin")


def _password_ok(given: str) -> bool:
    password = env("ROADIE_PASSWORD")
    return bool(password) and secrets.compare_digest(given.encode(), password.encode())


def _admin_subject() -> str:
    """Includes a password fingerprint, so changing ROADIE_PASSWORD ends admin sessions."""
    return "admin:" + hashlib.sha256(b"roadie-admin:" + env("ROADIE_PASSWORD").encode()).hexdigest()


def _dev_open() -> bool:
    return env("ROADIE_DEV") == "1" and not env("ROADIE_PASSWORD")


def identify(session: str | None, basic_password: str | None) -> Who | None:
    if session:
        subject = accounts().session_subject(session) or ""
        if env("ROADIE_PASSWORD") and subject == _admin_subject():
            return ADMIN
        if subject.startswith("spotify:") and spotify.enabled():
            user_id = subject.removeprefix("spotify:")
            user = accounts().get_user(user_id)
            if user and user_id in spotify.allowed_ids():  # removing an invitation takes effect at once
                return Who(user.id, user.name)
    if basic_password is not None and _password_ok(basic_password):
        return ADMIN
    return ADMIN if _dev_open() else None


def require_login(request: Request, creds: HTTPBasicCredentials | None = Depends(_basic)) -> Who:
    who = identify(request.cookies.get(COOKIE), creds.password if creds else None)
    if who:
        return who
    if not env("ROADIE_PASSWORD") and not spotify.enabled():
        raise HTTPException(503, "Set the ROADIE_PASSWORD environment variable to use roadie.")
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        raise HTTPException(303, "Login required", headers={"Location": "/login"})
    raise HTTPException(401, "Login required")


def require_admin(who: Who = Depends(require_login)) -> Who:
    if not who.admin:
        raise HTTPException(403, "Only the admin can do that")
    return who


def require_spotify(who: Who = Depends(require_login)) -> Who:
    if who.admin:
        raise HTTPException(403, "Sign in with Spotify to do that")
    return who


def public_base(request: Request) -> str:
    """Origin used for the Spotify redirect URI (must match the one registered with Spotify)."""
    if env("ROADIE_PUBLIC_URL"):
        return env("ROADIE_PUBLIC_URL").rstrip("/")
    if env("RAILWAY_PUBLIC_DOMAIN"):
        return "https://" + env("RAILWAY_PUBLIC_DOMAIN")
    port = request.url.port or (443 if request.url.scheme == "https" else 80)
    return f"http://127.0.0.1:{port}"  # Spotify accepts plain http only on a loopback IP


def _set_cookie(resp: Response, request: Request, name: str, value: str, age: int) -> None:
    resp.set_cookie(name, value, max_age=age, httponly=True, samesite="lax", path="/",
                    secure=public_base(request).startswith("https://"))


# --- sets & jobs -------------------------------------------------------------------

@dataclass
class Job:
    status: str = "idle"          # idle / queued / running / done / failed / interrupted
    kind: str = ""                # full / rerun
    step: str = ""                # human label of the running command
    created: str = ""
    started: str = ""
    finished: str = ""
    returncode: int | None = None
    options: dict = field(default_factory=dict)


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def set_path(set_id: str, who: Who) -> Path:
    if not SET_ID_RE.match(set_id):
        raise HTTPException(404, "No such set")
    p = sets_dir() / set_id
    if not p.is_dir() or not owns(who, p):  # same answer either way: don't reveal other people's sets
        raise HTTPException(404, "No such set")
    return p


def read_job(path: Path) -> Job:
    f = path / "job.json"
    if not f.exists():
        return Job()
    try:
        data = json.loads(f.read_text())
        return Job(**{k: v for k, v in data.items() if k in Job.__dataclass_fields__})
    except (ValueError, TypeError):
        return Job(status="failed", step="job.json unreadable")


def write_job(path: Path, job: Job) -> None:
    tmp = path / "job.json.tmp"
    tmp.write_text(json.dumps(asdict(job), indent=1))
    tmp.replace(path / "job.json")


def read_meta(path: Path) -> dict:
    try:
        return json.loads((path / "set.json").read_text())
    except (OSError, ValueError):
        return {"name": path.name, "created": ""}


def owns(who: Who, path: Path) -> bool:
    return (read_meta(path).get("owner") or "") == who.owner and (path / "set.json").exists()


def is_synced(path: Path) -> bool:
    return bool(read_meta(path).get("playlist_id"))


def write_meta(path: Path, meta: dict) -> None:
    tmp = path / "set.json.tmp"
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(path / "set.json")


def new_set_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "set"
    return f"{dt.date.today():%Y%m%d}-{slug}-{secrets.token_hex(2)}"


def _not_busy(path: Path) -> None:
    if read_job(path).status in ("queued", "running"):
        raise HTTPException(409, "This set already has a job queued or running")


def roadie_cmd(*args: str) -> list[str]:
    return [sys.executable, str(ROOT / "roadie.py"), *args]


def build_commands(kind: str, opts: dict) -> list[tuple[str, list[str]]]:
    """(label, argv) steps for a job. 'full' = all of stages 1-4, 'rerun' = 2-4 from tracks.csv.

    'sync' (playlist imported/refreshed/edited) and 'purchased' (bought files uploaded) are for
    sets synced from Spotify and never download anything.
    """
    title = opts.get("title") or "Song list"
    order_args: list[str] = []
    if opts.get("start"):
        order_args += ["--start", opts["start"]]
    for key, flag in (("bpm_min", "--bpm-min"), ("bpm_max", "--bpm-max")):
        if opts.get(key):
            order_args += [flag, str(opts[key])]
    steps: list[tuple[str, list[str]]] = []
    if kind == "full":
        engine = "claude" if opts.get("claude") else "tesseract"
        extract = ["extract", "--engine", engine]
        if engine == "claude":
            extract.append("--yes")  # the user ticked "use Claude vision (paid)" in the form
        steps.append(("Reading screenshots", roadie_cmd(*extract)))
    if kind == "purchased":
        steps.append(("Analysing your files", roadie_cmd("analyze", "--delete")))
    if kind in ("full", "rerun") and opts.get("download", True):
        steps.append(("Downloading + analysing key/BPM", roadie_cmd("download", "-j", "2", "--retry-failed")))
    steps.append(("Ordering the set", roadie_cmd("order", *order_args)))
    steps.append(("Building the song list", roadie_cmd("buylist", f"--title={title}")))
    return steps


class Runner:
    """One background worker: jobs run one at a time (librosa/spotDL are memory hungry)."""

    def __init__(self) -> None:
        self.q: queue.Queue[str] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.current: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.running = ""  # set id of the running job
        self.cancelled: set[str] = set()

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="roadie-jobs", daemon=True)
        self.thread.start()

    def submit(self, path: Path, kind: str, opts: dict) -> None:
        with CHANGE:
            _not_busy(path)
            write_job(path, Job(status="queued", kind=kind, created=_now(), options=opts))
            self.q.put(path.name)
        self.start()

    def _loop(self) -> None:
        while True:
            set_id = self.q.get()
            try:
                self._run(sets_dir() / set_id)
            except Exception:  # pragma: no cover - keep the worker alive
                log.exception("job for %s crashed", set_id)
            finally:
                self.q.task_done()

    def _run(self, path: Path) -> None:
        job = read_job(path)
        if job.status != "queued":
            return
        job.status, job.started = "running", _now()
        write_job(path, job)
        environ = {**os.environ, "DJ_ROOT": str(path), "PYTHONUNBUFFERED": "1"}
        rc = 0
        with (path / "job.log").open("a", encoding="utf-8") as logf:
            logf.write(f"\n=== {job.kind} job started {job.started} ===\n")
            for label, argv in build_commands(job.kind, job.options):
                if is_synced(path) and "download" in argv:
                    logf.write("refusing to download for a Spotify-synced set\n")
                    rc = 1
                    break
                job.step = label
                write_job(path, job)
                logf.write(f"\n--- {label} ---\n")
                logf.flush()
                with self.lock:
                    if path.name in self.cancelled:
                        return
                    self.current = subprocess.Popen(argv, cwd=ROOT, env=environ, stdout=logf,
                                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                    self.running = path.name
                rc = self.current.wait()
                with self.lock:
                    self.current, self.running = None, ""
                    if path.name in self.cancelled:
                        return
                if rc != 0:
                    logf.write(f"\n!!! {label} failed (exit code {rc})\n")
                    break
            logf.write(f"\n=== finished {_now()} (exit code {rc}) ===\n")
        if job.kind == "purchased":  # normally gone already; make sure after a crash too
            shutil.rmtree(path / "input" / "purchased", ignore_errors=True)
        job.status = "done" if rc == 0 else "failed"
        job.step = "" if rc == 0 else job.step
        job.returncode, job.finished = rc, _now()
        write_job(path, job)


    def cancel(self, set_id: str) -> None:
        """Stop the set's job for good (the set is about to be deleted)."""
        with self.lock:
            self.cancelled.add(set_id)
            proc = self.current if self.running == set_id else None
            if proc:
                proc.kill()
        if proc:
            proc.wait()


RUNNER = Runner()
CHANGE = threading.RLock()  # held while a set's files are replaced, queued for a job or deleted


def recover_jobs() -> None:
    """After a restart/redeploy: running jobs died with the process; queued ones are re-queued."""
    shutil.rmtree(incoming_dir(), ignore_errors=True)
    if not sets_dir().is_dir():
        return
    for path in sorted(sets_dir().iterdir()):
        if not path.is_dir():
            continue
        job = read_job(path)
        if job.status == "running":
            job.status, job.finished = "interrupted", _now()
            write_job(path, job)
            if is_synced(path):
                shutil.rmtree(path / "input" / "purchased", ignore_errors=True)
        elif job.status == "queued":
            RUNNER.q.put(path.name)
    RUNNER.start()


# --- app ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    sets_dir().mkdir(parents=True, exist_ok=True)
    recover_jobs()
    yield


app = FastAPI(title="roadie", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.middleware("http")
async def guard(request: Request, call_next):
    """Same-origin POSTs only, and no large bodies before login (forms are parsed before auth)."""
    if request.method == "POST":
        origin = request.headers.get("origin")
        if (origin and origin.split("://")[-1] != request.headers.get("host")) \
                or request.headers.get("sec-fetch-site") == "cross-site":
            return Response("Cross-site request refused", 403)
        size = request.headers.get("content-length", "")
        if not size.isdigit():
            return Response("Content-Length required", 411)
        if int(size) > MAX_REQUEST:
            return Response("Upload is too large: send fewer files at a time", 413)
        if int(size) > 64 * 1024:
            creds = await _basic(request) if request.headers.get("authorization", "").lower().startswith("basic ") else None
            if identify(request.cookies.get(COOKIE), creds.password if creds else None) is None:
                return Response("Login required", 401)
    resp = await call_next(request)
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.exception_handler(spotify.SpotifyError)
def spotify_failed(request: Request, exc: spotify.SpotifyError) -> HTMLResponse:
    again = ('<a class="btn" href="/spotify/login">Sign in with Spotify</a>'
             if isinstance(exc, spotify.NeedsSignIn) else '<a class="btn ghost" href="/">Back</a>')
    return HTMLResponse(page("Spotify", f'<h1>Spotify</h1><p class="card">{_e(exc)}</p>{again}'), 502)


def _set_rows(who: Who) -> str:
    rows = []
    for path in sorted(sets_dir().iterdir(), reverse=True) if sets_dir().is_dir() else []:
        if not path.is_dir() or not SET_ID_RE.match(path.name) or not owns(who, path):
            continue
        meta, job = read_meta(path), read_job(path)
        rows.append(
            f'<a class="set" href="/sets/{path.name}"><div><b>{_e(meta.get("name"))}</b>'
            f'<small>{_e(meta.get("created", "")[:16].replace("T", " "))} · {_count_tracks(path)} tracks</small>'
            f'</div>{_badge(job.status)}</a>')
    return "\n".join(rows) or '<p class="muted">No sets yet.</p>'


@app.get("/", response_class=HTMLResponse)
def index(who: Who = Depends(require_login)) -> str:
    if not who.admin:
        return page("roadie", f"""{_top(who)}
<h1>roadie</h1>
<p><a class="btn" href="/playlists">Import a playlist</a></p>
<h2>Your sets</h2>
<div class="sets">{_set_rows(who)}</div>
<h2 style="margin-top:32px">Your data</h2>
<form class="card" method="post" action="/account/disconnect">
  <p>Disconnecting signs you out everywhere and deletes your Spotify connection and every set
  synced from your account on roadie, including your edits. This can't be undone.</p>
  <label class="check"><input type="checkbox" name="confirm" value="yes" required><span>Delete my data</span></label>
  <button class="danger" type="submit">Disconnect Spotify</button>
</form>""")
    claude = ('<label class="check"><input type="checkbox" name="claude"><span>Use Claude vision instead '
              'of tesseract <small>paid API, billed per screenshot</small></span></label>'
              if env("ANTHROPIC_API_KEY") else "")
    body = f"""
{_top(who)}
<h1>roadie</h1>
<form class="card" method="post" action="/sets" enctype="multipart/form-data" id="new">
  <h2>New set</h2>
  <label>Name <input name="name" placeholder="Friday warm-up" maxlength="80" required></label>
  <label class="drop">Spotify screenshots
    <input type="file" name="files" accept="image/*" multiple required>
    <small>Playlist views or Now Playing screens. Select several at once.</small></label>
  <label class="check"><input type="checkbox" name="download" checked><span>Download + analyse key/BPM on the server
    <small>spotDL — YouTube sometimes blocks cloud servers</small></span></label>
  {claude}
  <details><summary>Ordering options</summary>
    <label>Opening track <input name="start" placeholder="Artist - Title"></label>
    <div class="row"><label>Min BPM <input name="bpm_min" inputmode="decimal"></label>
    <label>Max BPM <input name="bpm_max" inputmode="decimal"></label></div>
  </details>
  <button type="submit">Upload &amp; start</button>
  <p class="muted" id="uploading" hidden>Uploading…</p>
</form>
<h2>Sets</h2>
<div class="sets">{_set_rows(who)}</div>
<script>
document.getElementById('new').addEventListener('submit', () => {{
  document.getElementById('uploading').hidden = false;
  document.querySelector('#new button').disabled = true;
}});
</script>"""
    return page("roadie", body)


@app.post("/sets", dependencies=[Depends(require_admin)])
async def create_set(
    name: str = Form(...),
    files: list[UploadFile] = File(...),
    download: str | None = Form(None),
    claude: str | None = Form(None),
    start: str = Form(""),
    bpm_min: str = Form(""),
    bpm_max: str = Form(""),
) -> RedirectResponse:
    name = name.strip()[:80] or "Untitled set"
    images = [f for f in files if f.filename and Path(f.filename).suffix.lower() in IMAGE_EXT]
    if not images:
        raise HTTPException(400, "Upload at least one PNG/JPG/WebP screenshot")
    if claude and not env("ANTHROPIC_API_KEY"):
        raise HTTPException(400, "Claude vision isn't configured on this server")
    set_id = new_set_id(name)
    path = sets_dir() / set_id
    shots = path / "input" / "screenshots"
    shots.mkdir(parents=True)
    limit = max_upload_bytes()
    for i, f in enumerate(images, 1):
        data = await f.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, f"{f.filename} is larger than {limit // 1024 // 1024} MB")
        # keep the upload order (= the order the user picked them); never trust the client name
        stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", Path(f.filename).stem)[:60]
        (shots / f"{i:03d} {stem}{Path(f.filename).suffix.lower()}").write_bytes(data)
    (path / "set.json").write_text(json.dumps({"name": name, "created": _now()}, indent=1))
    opts = {"title": name, "download": bool(download), "claude": bool(claude),
            "start": start.strip(), "bpm_min": _num(bpm_min), "bpm_max": _num(bpm_max)}
    await run_in_threadpool(RUNNER.submit, path, "full", opts)
    return RedirectResponse(f"/sets/{set_id}", status_code=303)


@app.get("/sets/{set_id}", response_class=HTMLResponse)
def show_set(set_id: str, who: Who = Depends(require_login)) -> str:
    path = set_path(set_id, who)
    meta, job = read_meta(path), read_job(path)
    out = path / "output"
    links = []
    if (out / "buylist.html").exists():
        links.append(f'<a class="btn" href="/sets/{set_id}/out/buylist.html">Song list &amp; buy links</a>')
    if (out / "setlist.md").exists():
        links.append(f'<a class="btn ghost" href="/sets/{set_id}/out/setlist.md">Set order (text)</a>')
    if (out / "tracks.csv").exists():
        links.append(f'<a class="btn ghost" href="/sets/{set_id}/out/tracks.csv" download>tracks.csv</a>')
    if out.exists():
        links.append(f'<a class="btn ghost" href="/sets/{set_id}/zip">Download everything (.zip)</a>')
    busy = job.status in ("queued", "running")
    synced = is_synced(path)
    download_box = "" if synced else f"""
  <label class="check"><input type="checkbox" name="download" {"checked" if job.options.get("download", True) else ""}>
    Download missing tracks</label>"""
    redo = "Ordering" if synced else "Downloading,\n  ordering"
    rerun = "" if busy or not (out / "tracks.csv").exists() else f"""
<form class="card" method="post" action="/sets/{set_id}/rerun" enctype="multipart/form-data">
  <h2>Fix &amp; re-run</h2>
  <p class="muted">Download <b>tracks.csv</b>, fix titles/keys/BPMs, upload it here. {redo} and the song list run again; your edits are kept.</p>
  <input type="file" name="tracks" accept=".csv,text/csv">
  {download_box}
  <button type="submit">Re-run</button>
</form>"""
    body = f"""{_top(who)}
<p><a href="/">← all sets</a></p>
<h1>{_e(meta.get("name"))}</h1>
{_synced_cards(path, meta, busy)}
<div class="card">
  <div class="status">{_badge(job.status)} <span id="step">{_e(job.step)}</span></div>
  <div class="links">{"".join(links)}</div>
  <details {"open" if busy or job.status == "failed" else ""}><summary>Log</summary>
  <pre id="log">{_e(_tail(path / "job.log"))}</pre></details>
</div>
{rerun}
<script>
const busy = {json.dumps(busy)};
if (busy) {{
  const poll = async () => {{
    try {{
      const r = await fetch('/sets/{set_id}/status', {{credentials: 'same-origin'}});
      const s = await r.json();
      document.getElementById('step').textContent = s.step || '';
      const log = document.getElementById('log');
      log.textContent = s.log; log.scrollTop = log.scrollHeight;
      if (s.status !== 'queued' && s.status !== 'running') {{ location.reload(); return; }}
    }} catch (e) {{}}
    setTimeout(poll, 2000);
  }};
  setTimeout(poll, 1500);
}}
</script>"""
    return page(meta.get("name") or "set", body)


@app.get("/sets/{set_id}/status")
def set_status(set_id: str, who: Who = Depends(require_login)) -> JSONResponse:
    path = set_path(set_id, who)
    job = read_job(path)
    return JSONResponse({**asdict(job), "log": _tail(path / "job.log")})


@app.post("/sets/{set_id}/rerun")
async def rerun(set_id: str, tracks: UploadFile | None = File(None),
                download: str | None = Form(None), who: Who = Depends(require_login)) -> RedirectResponse:
    _not_busy(set_path(set_id, who))
    text = None
    if tracks is not None and tracks.filename:
        data = await tracks.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "tracks.csv is too large")
        text = data.decode("utf-8-sig", errors="replace")
        first = text.splitlines()[0] if text.strip() else ""
        if "artist" not in first or "title" not in first:
            raise HTTPException(400, "That doesn't look like roadie's tracks.csv (no artist/title header)")
    await run_in_threadpool(_apply_rerun, set_id, who, text, bool(download))
    return RedirectResponse(f"/sets/{set_id}", status_code=303)


def _apply_rerun(set_id: str, who: Who, text: str | None, download: bool) -> None:
    with CHANGE:
        path = set_path(set_id, who)  # may have been deleted during the upload
        _not_busy(path)
        if text is not None:
            (path / "output").mkdir(exist_ok=True)
            (path / "output" / "tracks.csv").write_text(text, encoding="utf-8")
        synced = is_synced(path)
        opts = {**read_job(path).options, "download": download and not synced}
        RUNNER.submit(path, "sync" if synced else "rerun", opts)


@app.get("/sets/{set_id}/out/{file_path:path}")
def set_file(set_id: str, file_path: str, who: Who = Depends(require_login)) -> Response:
    out = (set_path(set_id, who) / "output").resolve()
    target = (out / file_path).resolve()
    if out not in target.parents or not target.is_file() or ".cache" in target.relative_to(out).parts:
        raise HTTPException(404, "Not found")
    media = {".md": "text/plain; charset=utf-8", ".csv": "text/csv; charset=utf-8"}.get(target.suffix)
    return FileResponse(target, media_type=media)


@app.get("/sets/{set_id}/zip")
def set_zip(set_id: str, who: Who = Depends(require_login)) -> Response:
    """Everything in output/ (minus caches) laid out like the project, so it can be unzipped into a
    local roadie checkout and finished there with `roadie.py import` / `export`."""
    path = set_path(set_id, who)
    out = path / "output"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(out.rglob("*")):
            rel = f.relative_to(path)
            if f.is_file() and ".cache" not in rel.parts:
                # audio is already compressed; don't waste CPU deflating it
                ctype = zipfile.ZIP_STORED if f.suffix.lower() in {".m4a", ".mp3", ".opus", ".jpg"} else zipfile.ZIP_DEFLATED
                zf.write(f, rel.as_posix(), compress_type=ctype)
    name = f"roadie-{set_id}.zip"
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- sign-in -------------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_page(wrong: int = 0) -> str:
    parts = []
    if spotify.enabled():
        parts.append('<div class="card"><h2>Sign in with Spotify</h2><p class="muted">By invitation. roadie '
                     'reads the playlists you own or collaborate on. See the <a href="/privacy">privacy '
                     'policy</a> and <a href="/terms">terms</a>.</p>'
                     '<a class="btn" href="/spotify/login">Continue with Spotify</a></div>')
    if env("ROADIE_PASSWORD"):
        err = '<p class="bad">Wrong password.</p>' if wrong else ""
        parts.append(f"""<form class="card" method="post" action="/login"><h2>Admin</h2>{err}
<label>Password <input type="password" name="password" autocomplete="current-password" required></label>
<button class="ghost" type="submit">Log in</button></form>""")
    return page("Sign in · roadie", "<h1>roadie</h1>" + "".join(parts))


@app.post("/login")
def login(request: Request, password: str = Form(...)) -> Response:
    if not _password_ok(password):
        time.sleep(1)
        return RedirectResponse("/login?wrong=1", 303)
    resp = RedirectResponse("/", 303)
    _set_cookie(resp, request, COOKIE, accounts().new_session(_admin_subject()), SESSION_SECONDS)
    return resp


@app.post("/logout")
def logout(request: Request) -> Response:
    if request.cookies.get(COOKIE):
        accounts().end_session(request.cookies[COOKIE])
    resp = RedirectResponse("/login", 303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/spotify/login")
def spotify_login(request: Request) -> Response:
    if not spotify.enabled():
        raise HTTPException(404, "Spotify sign-in isn't configured")
    base = public_base(request)
    if request.url.netloc != base.split("://")[1]:  # e.g. localhost: cookies must match the callback host
        return RedirectResponse(base + "/spotify/login", 303)
    verifier = spotify.new_verifier()
    state, browser = accounts().new_state(verifier)
    resp = RedirectResponse(spotify.authorize_url(base + "/spotify/callback", state, verifier), 303)
    _set_cookie(resp, request, STATE_COOKIE, browser, STATE_SECONDS)
    return resp


@app.get("/spotify/callback")
def spotify_callback(request: Request, state: str = "", code: str = "", error: str = "") -> Response:
    if not spotify.enabled():
        raise HTTPException(404, "Spotify sign-in isn't configured")
    verifier = accounts().take_state(state, request.cookies.get(STATE_COOKIE, ""))
    if verifier is None:
        raise HTTPException(400, "This sign-in link has expired. Start again from /login.")
    if error or not code:
        return RedirectResponse("/login", 303)
    user = spotify.sign_in(code, verifier, public_base(request) + "/spotify/callback")
    if user.id not in spotify.allowed_ids():
        return HTMLResponse(page("Not invited", f"""<h1>Not invited yet</h1>
<div class="card"><p>Ask the person who runs this roadie to add your Spotify ID:</p>
<p><code>{_e(user.id)}</code></p><p class="muted">Nothing about your account was saved.</p></div>
<a class="btn ghost" href="/login">Back</a>"""), 403)
    if not re.fullmatch(r"[^/\\\x00-\x1f]{1,128}", user.id):
        raise HTTPException(400, "Unexpected Spotify ID")
    accounts().save_user(user)
    if request.cookies.get(COOKIE):
        accounts().end_session(request.cookies[COOKIE])
    resp = RedirectResponse("/", 303)
    _set_cookie(resp, request, COOKIE, accounts().new_session(f"spotify:{user.id}"), SESSION_SECONDS)
    resp.delete_cookie(STATE_COOKIE, path="/")
    return resp


@app.get("/demo-spotify/authorize", response_class=HTMLResponse)
def demo_authorize(request: Request, wrong: int = 0) -> str:
    _demo_only()
    q = request.query_params
    hidden = "".join(f'<input type="hidden" name="{k}" value="{_e(q.get(k))}">'
                     for k in ("state", "code_challenge"))
    users = "".join(f'<label class="check"><input type="radio" name="user" value="{u}" '
                    f'{"checked" if i == 0 else ""}><span>{_e(n)}</span></label>'
                    for i, (u, n) in enumerate(fake_spotify.USERS.items()))
    pw = ('<label>Preview password <input type="password" name="password" required></label>'
          if env("ROADIE_PASSWORD") else "")
    err = '<p class="bad">Wrong password.</p>' if wrong else ""
    return page("Pretend Spotify", f"""<h1>Pretend Spotify</h1>
<form class="card" method="post"><p>This preview uses made-up accounts and playlists. It is not
connected to Spotify: don't enter a Spotify password here.</p>{err}{hidden}{users}{pw}
<button type="submit">Agree and continue</button></form>""")


@app.post("/demo-spotify/authorize")
def demo_approve(request: Request, user: str = Form(...), state: str = Form(...),
                 code_challenge: str = Form(...), password: str = Form("")) -> Response:
    _demo_only()
    if user not in fake_spotify.USERS:
        raise HTTPException(400, "No such demo account")
    if not _dev_open() and not _password_ok(password):
        time.sleep(1)
        return RedirectResponse("/demo-spotify/authorize?" + urlencode(
            {"state": state, "code_challenge": code_challenge, "wrong": 1}), 303)
    uri = public_base(request) + "/spotify/callback"
    code = fake_spotify.FAKE.issue_code(user, code_challenge, uri)
    return RedirectResponse(uri + "?" + urlencode({"code": code, "state": state}), 303)


def _demo_only() -> None:
    if not spotify.demo_mode():
        raise HTTPException(404, "Not found")


@app.post("/account/disconnect")
def disconnect(confirm: str = Form(""), who: Who = Depends(require_spotify)) -> Response:
    if confirm != "yes":
        raise HTTPException(400, "Tick the box to confirm")
    with CHANGE:
        for path in list(sets_dir().iterdir()):
            if path.is_dir() and owns(who, path):
                RUNNER.cancel(path.name)
                shutil.rmtree(path)
        accounts().delete_user(who.owner)
    resp = HTMLResponse(page("Disconnected", """<h1>Disconnected</h1><div class="card"><p>Your Spotify
connection and synced sets were deleted from roadie.</p><p class="muted">To also remove roadie from
your Spotify account, use Spotify → Account → Manage apps.</p></div><a class="btn ghost" href="/login">Done</a>"""))
    resp.delete_cookie(COOKIE, path="/")
    return resp


# --- playlists -------------------------------------------------------------------------

@app.get("/playlists", response_class=HTMLResponse)
def list_playlists(who: Who = Depends(require_spotify)) -> str:
    rows = "".join(
        f'<form class="set" method="post" action="/playlists/{p["id"]}/import"><div><b>{_e(p["name"])}</b>'
        f'<small>{"" if p["count"] is None else str(p["count"]) + " tracks · "}'
        f'<a href="https://open.spotify.com/playlist/{p["id"]}" target="_blank" rel="noopener">Open in Spotify</a>'
        f'</small></div><button type="submit">Import</button></form>'
        for p in spotify.playlists(accounts(), who.owner))
    return page("Playlists", f"""{_top(who)}<p><a href="/">← your sets</a></p><h1>Playlists</h1>
<p class="muted">Playlists you own or collaborate on, from Spotify. Importing one again opens the set
you already have.</p><div class="sets">{rows or '<p class="muted">No playlists found.</p>'}</div>""")


@app.post("/playlists/{playlist_id}/import")
def import_playlist(playlist_id: str, who: Who = Depends(require_spotify)) -> RedirectResponse:
    existing = _find_synced(who, playlist_id)
    if existing:
        return RedirectResponse(f"/sets/{existing.name}", 303)
    name, fresh, skipped = spotify.playlist_tracks(accounts(), who.owner, playlist_id)
    if not fresh:
        raise spotify.SpotifyError("That playlist has no tracks roadie can use.")
    with CHANGE:
        _still_connected(who)
        existing = _find_synced(who, playlist_id)  # double tap
        if existing:
            return RedirectResponse(f"/sets/{existing.name}", 303)
        set_id = new_set_id(name)
        path = sets_dir() / set_id
        path.mkdir(parents=True)
        write_meta(path, {"name": name, "created": _now(), "owner": who.owner, "playlist_id": playlist_id})
        _apply_sync(path, fresh, skipped)
    return RedirectResponse(f"/sets/{set_id}", 303)


@app.post("/sets/{set_id}/refresh")
def refresh_set(set_id: str, who: Who = Depends(require_spotify)) -> RedirectResponse:
    path = set_path(set_id, who)
    _not_busy(path)
    if not is_synced(path):
        raise HTTPException(400, "This set isn't synced from Spotify")
    _, fresh, skipped = spotify.playlist_tracks(accounts(), who.owner, read_meta(path)["playlist_id"])
    if not fresh:
        raise spotify.SpotifyError("That playlist is now empty, so nothing was changed.")
    with CHANGE:
        _still_connected(who)
        path = set_path(set_id, who)
        _not_busy(path)
        _apply_sync(path, fresh, skipped)
    return RedirectResponse(f"/sets/{set_id}", 303)


def _find_synced(who: Who, playlist_id: str) -> Path | None:
    for path in sets_dir().iterdir():
        if path.is_dir() and owns(who, path) and read_meta(path).get("playlist_id") == playlist_id:
            return path
    return None


def _still_connected(who: Who) -> None:
    if accounts().get_user(who.owner) is None:
        raise HTTPException(401, "Your Spotify account was disconnected")


def _apply_sync(path: Path, fresh: list, skipped: int) -> None:
    meta = read_meta(path)
    csv_path = path / "output" / "tracks.csv"
    merged, added, removed = spotify.merge(read_tracks(csv_path), fresh, set(meta.get("seen", [])))
    write_tracks(csv_path, merged)
    meta.update(seen=[t.spotify_url for t in fresh], synced=_now(), skipped=skipped,
                added=added, removed=removed)
    write_meta(path, meta)
    if merged:
        RUNNER.submit(path, "sync", {**read_job(path).options, "title": meta["name"], "download": False})


@app.post("/sets/{set_id}/purchased")
async def upload_purchased(set_id: str, files: list[UploadFile] = File(...),
                           who: Who = Depends(require_spotify)) -> RedirectResponse:
    path = set_path(set_id, who)
    _not_busy(path)
    if not is_synced(path):
        raise HTTPException(400, "This set isn't synced from Spotify")
    audio = [f for f in files if f.filename and Path(f.filename).suffix.lower() in PURCHASE_EXT]
    if not audio:
        raise HTTPException(400, "Upload WAV, AIFF, FLAC, MP3 or M4A files")
    need = sum(f.size or 0 for f in audio)
    if shutil.disk_usage(sets_dir()).free < need + 300 * 1024 * 1024:
        raise HTTPException(507, "Not enough space on the server: upload fewer files at a time")
    await run_in_threadpool(_store_purchased, set_id, who, audio)
    return RedirectResponse(f"/sets/{set_id}", 303)


def incoming_dir() -> Path:
    return data_dir() / "incoming"


def _store_purchased(set_id: str, who: Who, audio: list[UploadFile]) -> None:
    tmp = incoming_dir() / secrets.token_hex(8)  # copy first, so the lock is only held for the move
    try:
        for i, f in enumerate(audio):
            # own folder per file keeps the store's file name intact for matching
            folder = tmp / str(i)
            folder.mkdir(parents=True)
            stem = re.sub(r"[^\w .()&'+-]+", "_", Path(f.filename).stem)[:80].strip(". ") or "file"
            with (folder / (stem + Path(f.filename).suffix.lower())).open("wb") as out:
                shutil.copyfileobj(f.file, out)
        with CHANGE:
            path = set_path(set_id, who)
            _not_busy(path)
            dest = path / "input" / "purchased"
            shutil.rmtree(dest, ignore_errors=True)
            dest.parent.mkdir(exist_ok=True)
            tmp.rename(dest)
            opts = {**read_job(path).options, "title": read_meta(path)["name"], "download": False}
            RUNNER.submit(path, "purchased", opts)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _synced_cards(path: Path, meta: dict, busy: bool) -> str:
    if not meta.get("playlist_id"):
        return ""
    note = f'{meta.get("added", 0)} added, {meta.get("removed", 0)} removed'
    if meta.get("skipped"):
        note += f', {meta["skipped"]} skipped (local files or podcasts)'
    off = "disabled" if busy else ""
    return f"""
<form class="card" method="post" action="/sets/{path.name}/refresh">
  <p>Track list from Spotify · <a href="https://open.spotify.com/playlist/{_e(meta["playlist_id"])}"
  target="_blank" rel="noopener">Open in Spotify</a></p>
  <p class="muted">Last sync {_e(meta.get("synced", "")[:16].replace("T", " "))}: {_e(note)}. Refreshing
  keeps your edits; tracks removed from the playlist are removed here.</p>
  <button type="submit" {off}>Refresh from Spotify</button>
</form>
<form class="card" method="post" action="/sets/{path.name}/purchased" enctype="multipart/form-data" id="bought">
  <h2>Files you bought</h2>
  <p class="muted">Upload them to get key and BPM. Up to {MAX_REQUEST // 1024 // 1024} MB at a time; the
  audio is deleted from the server after analysis.</p>
  <input type="file" name="files" accept="audio/*,.wav,.aif,.aiff,.flac,.mp3,.m4a" multiple required>
  <button type="submit" {off}>Upload &amp; analyse</button>
  <p class="muted" id="sending" hidden>Uploading…</p>
</form>
<script>document.getElementById('bought').addEventListener('submit', () => {{
  document.getElementById('sending').hidden = false;
  document.querySelector('#bought button').disabled = true; }});</script>"""


# --- policies ----------------------------------------------------------------------------

@app.get("/privacy", response_class=HTMLResponse)
def privacy() -> str:
    return page("Privacy · roadie", """<h1>Privacy</h1><div class="card">
<p><b>What roadie stores when you sign in with Spotify:</b> your Spotify ID and display name, the access
tokens Spotify issues, and, for playlists you import, the playlist name and ID and each track's title,
artists and Spotify link. Your edits and key/BPM values are stored with them.</p>
<p><b>Audio you upload</b> is used only to work out key and BPM, then deleted from the server.</p>
<p><b>What it's used for:</b> showing you your sets. It is not sold, used for advertising, shared with
other users, or used to train models. Store buttons open a search on that store in your browser.</p>
<p><b>Cookies:</b> one to keep you signed in and one, for ten minutes, while you sign in. No tracking.</p>
<p><b>Deleting your data:</b> "Disconnect Spotify" on your home page deletes all of it straight away. The
server is hosted on Railway, whose infrastructure holds the data. For questions, contact the person who
invited you.</p>
<p>Spotify is a third party and isn't responsible for roadie.</p></div><a href="/">Back</a>""")


@app.get("/terms", response_class=HTMLResponse)
def terms() -> str:
    return page("Terms · roadie", """<h1>Terms</h1><div class="card">
<p>roadie is a private, invitation-only tool provided as is, without warranty. roadie is not made,
endorsed or certified by Spotify, and Spotify has no liability to you for it.</p>
<p>Use it only with your own Spotify account and with audio files you have the right to use. Don't use
it to copy, download or rip audio from Spotify, and don't try to modify, reverse engineer or misuse
Spotify's service or content. Spotify is a third-party beneficiary of these terms.</p>
<p>Your access can be withdrawn at any time, and you can stop at any time with "Disconnect Spotify".</p>
</div><a href="/">Back</a>""")


# --- html helpers -------------------------------------------------------------------

def _top(who: Who) -> str:
    if _dev_open() and who.admin:
        return ('<div class="top"><a href="/login">Sign in</a></div>' if spotify.enabled() else "")
    return (f'<form class="top" method="post" action="/logout"><span>{_e(who.name)}</span>'
            '<button class="link" type="submit">Sign out</button></form>')


def _e(s) -> str:
    return html.escape(str(s or ""))


def _num(s: str) -> str:
    s = (s or "").strip().replace(",", ".")
    try:
        return str(float(s)) if s else ""
    except ValueError:
        return ""


def _tail(path: Path, lines: int = 120) -> str:
    if not path.exists():
        return ""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 64 * 1024))
        text = fh.read().decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def _count_tracks(path: Path) -> int:
    csv_path = path / "output" / "tracks.csv"
    if not csv_path.exists():
        return 0
    with csv_path.open(encoding="utf-8", errors="replace") as fh:
        return max(0, sum(1 for line in fh if line.strip()) - 1)


_BADGES = {
    "queued": ("Queued", "wait"), "running": ("Running", "run"), "done": ("Done", "ok"),
    "failed": ("Failed", "bad"), "interrupted": ("Interrupted", "bad"), "idle": ("New", "wait"),
}


def _badge(status: str) -> str:
    label, cls = _BADGES.get(status, (status, "wait"))
    return f'<span class="badge {cls}">{_e(label)}</span>'


CSS = """
:root{--bg:#f6f6f4;--card:#fff;--fg:#151515;--muted:#6b6b6b;--line:#e4e4e0;--accent:#1db954;
--accent-fg:#fff;--ok:#1a7f37;--bad:#c0362c;--wait:#8a6d00}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#111;--card:#1b1b1b;--fg:#eee;
--muted:#9a9a9a;--line:#2c2c2c;--ok:#4cc56a;--bad:#ff6b5e;--wait:#e0b83a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 -apple-system,BlinkMacSystemFont,
"Segoe UI",Roboto,sans-serif;padding:16px;max-width:680px;margin-inline:auto}
h1{font-size:28px;margin:8px 0 16px}h2{font-size:18px;margin:0 0 12px}
a{color:inherit}.muted,small{color:var(--muted)}small{display:block;font-size:13px;font-weight:400}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin:0 0 16px}
label{display:block;font-weight:600;margin:0 0 12px}
input[type=text],input[type=password],input:not([type]),input[inputmode]{display:block;width:100%;margin-top:4px;padding:12px;
font:inherit;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--fg)}
input[type=file]{display:block;margin:8px 0 4px;max-width:100%}
.drop{border:2px dashed var(--line);border-radius:12px;padding:14px}
.check{display:flex;gap:10px;align-items:flex-start;font-weight:500}.check input{margin-top:4px}
.row{display:flex;gap:12px}.row label{flex:1}
details{margin:0 0 12px}summary{cursor:pointer;color:var(--muted);margin-bottom:8px}
button,.btn{display:inline-block;background:var(--accent);color:var(--accent-fg);border:0;border-radius:999px;
padding:12px 20px;font:600 16px/1 inherit;text-decoration:none;cursor:pointer;margin:4px 8px 4px 0}
button:disabled{opacity:.5}.btn.ghost{background:transparent;color:var(--fg);border:1px solid var(--line)}
button.ghost{background:transparent;color:var(--fg);border:1px solid var(--line)}
button.danger{background:var(--bad)}.bad{color:var(--bad)}
.top{display:flex;justify-content:flex-end;gap:12px;align-items:center;font-size:14px;color:var(--muted)}
button.link{background:none;color:inherit;padding:4px;font-size:14px;text-decoration:underline;margin:0}
footer{margin:32px 0 8px;font-size:13px;color:var(--muted);display:flex;gap:12px;flex-wrap:wrap}
.sets{display:flex;flex-direction:column;gap:8px}
.set{display:flex;justify-content:space-between;align-items:center;gap:12px;background:var(--card);
border:1px solid var(--line);border-radius:12px;padding:12px 14px;text-decoration:none}
.badge{font-size:13px;font-weight:600;padding:4px 10px;border-radius:999px;border:1px solid currentColor;white-space:nowrap}
.badge.ok{color:var(--ok)}.badge.bad{color:var(--bad)}.badge.wait,.badge.run{color:var(--wait)}
.status{display:flex;gap:10px;align-items:center;margin-bottom:12px}.links{margin-bottom:8px}
pre{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px;font-size:12px;
max-height:50vh;overflow:auto;white-space:pre-wrap;word-break:break-word}
"""


def page(title: str, body: str) -> str:
    foot = ('<footer><a href="/privacy">Privacy</a><a href="/terms">Terms</a>'
            '<span>Playlist data from Spotify</span></footer>' if spotify.enabled() else "")
    if spotify.demo_mode():
        foot += '<footer>Preview with made-up Spotify data</footer>'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{_e(title)}</title>
<style>{CSS}</style></head><body>{body}{foot}</body></html>"""
