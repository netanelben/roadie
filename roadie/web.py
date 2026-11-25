"""roadie web app: upload screenshots from your phone, run the pipeline, get the song list.

Each set lives in its own folder under ROADIE_DATA (default ./data):

    data/sets/<set-id>/input/screenshots/…   uploaded images
    data/sets/<set-id>/output/…              tracks.csv, setlist, buylist.html, downloads, covers
    data/sets/<set-id>/job.json, job.log     status + log of the last job

Jobs run one at a time as `python roadie.py …` sub-processes with DJ_ROOT pointing at the set
folder, so every stage works exactly as it does on the command line.

Run locally:   ROADIE_PASSWORD=… uvicorn roadie.web:app --port 8000
Settings:      ROADIE_PASSWORD (required unless ROADIE_DEV=1), ROADIE_DATA, ROADIE_MAX_UPLOAD_MB
"""

from __future__ import annotations

import datetime as dt
import html
import io
import json
import logging
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import zipfile
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .config import ROOT, env

log = logging.getLogger("web")

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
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

_basic = HTTPBasic(auto_error=False, realm="roadie")


def require_login(creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    """Single-user HTTP Basic auth: any username, password = ROADIE_PASSWORD."""
    password = env("ROADIE_PASSWORD")
    if not password:
        if env("ROADIE_DEV") == "1":
            return
        raise HTTPException(503, "Set the ROADIE_PASSWORD environment variable to use roadie.")
    ok = creds is not None and secrets.compare_digest(
        creds.password.encode(), password.encode())
    if not ok:
        raise HTTPException(401, "Login required", headers={"WWW-Authenticate": 'Basic realm="roadie"'})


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


def set_path(set_id: str) -> Path:
    if not SET_ID_RE.match(set_id):
        raise HTTPException(404, "No such set")
    p = sets_dir() / set_id
    if not p.is_dir():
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


def new_set_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "set"
    return f"{dt.date.today():%Y%m%d}-{slug}-{secrets.token_hex(2)}"


def roadie_cmd(*args: str) -> list[str]:
    return [sys.executable, str(ROOT / "roadie.py"), *args]


def build_commands(kind: str, opts: dict) -> list[tuple[str, list[str]]]:
    """(label, argv) steps for a job. 'full' = all of stages 1-4, 'rerun' = 2-4 from tracks.csv."""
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
    if opts.get("download", True):
        steps.append(("Downloading + analysing key/BPM", roadie_cmd("download", "-j", "2", "--retry-failed")))
    steps.append(("Ordering the set", roadie_cmd("order", *order_args)))
    steps.append(("Building the song list", roadie_cmd("buylist", "--title", title)))
    return steps


class Runner:
    """One background worker: jobs run one at a time (librosa/spotDL are memory hungry)."""

    def __init__(self) -> None:
        self.q: queue.Queue[str] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.current: subprocess.Popen | None = None
        self.lock = threading.Lock()

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="roadie-jobs", daemon=True)
        self.thread.start()

    def submit(self, path: Path, kind: str, opts: dict) -> None:
        job = read_job(path)
        if job.status in ("queued", "running"):
            raise HTTPException(409, "This set already has a job queued or running")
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
                job.step = label
                write_job(path, job)
                logf.write(f"\n--- {label} ---\n")
                logf.flush()
                with self.lock:
                    self.current = subprocess.Popen(argv, cwd=ROOT, env=environ, stdout=logf,
                                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                rc = self.current.wait()
                with self.lock:
                    self.current = None
                if rc != 0:
                    logf.write(f"\n!!! {label} failed (exit code {rc})\n")
                    break
            logf.write(f"\n=== finished {_now()} (exit code {rc}) ===\n")
        job.status = "done" if rc == 0 else "failed"
        job.step = "" if rc == 0 else job.step
        job.returncode, job.finished = rc, _now()
        write_job(path, job)


RUNNER = Runner()


def recover_jobs() -> None:
    """After a restart/redeploy: running jobs died with the process; queued ones are re-queued."""
    if not sets_dir().is_dir():
        return
    for path in sorted(sets_dir().iterdir()):
        if not path.is_dir():
            continue
        job = read_job(path)
        if job.status == "running":
            job.status, job.finished = "interrupted", _now()
            write_job(path, job)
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


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def index() -> str:
    rows = []
    if sets_dir().is_dir():
        for path in sorted(sets_dir().iterdir(), reverse=True):
            if not path.is_dir() or not SET_ID_RE.match(path.name):
                continue
            meta, job = read_meta(path), read_job(path)
            n_tracks = _count_tracks(path)
            rows.append(
                f'<a class="set" href="/sets/{path.name}"><div><b>{_e(meta.get("name"))}</b>'
                f'<small>{_e(meta.get("created", "")[:16].replace("T", " "))} · {n_tracks} tracks</small>'
                f'</div>{_badge(job.status)}</a>')
    sets_html = "\n".join(rows) or '<p class="muted">No sets yet.</p>'
    claude = ('<label class="check"><input type="checkbox" name="claude"><span>Use Claude vision instead '
              'of tesseract <small>paid API, billed per screenshot</small></span></label>'
              if env("ANTHROPIC_API_KEY") else "")
    body = f"""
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
<div class="sets">{sets_html}</div>
<script>
document.getElementById('new').addEventListener('submit', () => {{
  document.getElementById('uploading').hidden = false;
  document.querySelector('#new button').disabled = true;
}});
</script>"""
    return page("roadie", body)


@app.post("/sets", dependencies=[Depends(require_login)])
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
    RUNNER.submit(path, "full", opts)
    return RedirectResponse(f"/sets/{set_id}", status_code=303)


@app.get("/sets/{set_id}", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def show_set(set_id: str) -> str:
    path = set_path(set_id)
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
    rerun = "" if busy or not (out / "tracks.csv").exists() else f"""
<form class="card" method="post" action="/sets/{set_id}/rerun" enctype="multipart/form-data">
  <h2>Fix &amp; re-run</h2>
  <p class="muted">Download <b>tracks.csv</b>, fix titles/keys/BPMs, upload it here. Downloading,
  ordering and the song list run again; your edits are kept.</p>
  <input type="file" name="tracks" accept=".csv,text/csv">
  <label class="check"><input type="checkbox" name="download" {"checked" if job.options.get("download", True) else ""}>
    Download missing tracks</label>
  <button type="submit">Re-run</button>
</form>"""
    body = f"""
<p><a href="/">← all sets</a></p>
<h1>{_e(meta.get("name"))}</h1>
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


@app.get("/sets/{set_id}/status", dependencies=[Depends(require_login)])
def set_status(set_id: str) -> JSONResponse:
    path = set_path(set_id)
    job = read_job(path)
    return JSONResponse({**asdict(job), "log": _tail(path / "job.log")})


@app.post("/sets/{set_id}/rerun", dependencies=[Depends(require_login)])
async def rerun(set_id: str, tracks: UploadFile | None = File(None),
                download: str | None = Form(None)) -> RedirectResponse:
    path = set_path(set_id)
    job = read_job(path)
    if job.status in ("queued", "running"):
        raise HTTPException(409, "A job is already running for this set")
    if tracks is not None and tracks.filename:
        data = await tracks.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "tracks.csv is too large")
        text = data.decode("utf-8-sig", errors="replace")
        first = text.splitlines()[0] if text.strip() else ""
        if "artist" not in first or "title" not in first:
            raise HTTPException(400, "That doesn't look like roadie's tracks.csv (no artist/title header)")
        (path / "output" / "tracks.csv").write_text(text, encoding="utf-8")
    opts = {**job.options, "download": bool(download)}
    RUNNER.submit(path, "rerun", opts)
    return RedirectResponse(f"/sets/{set_id}", status_code=303)


@app.get("/sets/{set_id}/out/{file_path:path}", dependencies=[Depends(require_login)])
def set_file(set_id: str, file_path: str) -> Response:
    out = (set_path(set_id) / "output").resolve()
    target = (out / file_path).resolve()
    if out not in target.parents or not target.is_file() or ".cache" in target.relative_to(out).parts:
        raise HTTPException(404, "Not found")
    media = {".md": "text/plain; charset=utf-8", ".csv": "text/csv; charset=utf-8"}.get(target.suffix)
    return FileResponse(target, media_type=media)


@app.get("/sets/{set_id}/zip", dependencies=[Depends(require_login)])
def set_zip(set_id: str) -> Response:
    """Everything in output/ (minus caches) laid out like the project, so it can be unzipped into a
    local roadie checkout and finished there with `roadie.py import` / `export`."""
    path = set_path(set_id)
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


# --- html helpers -------------------------------------------------------------------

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
input[type=text],input:not([type]),input[inputmode]{display:block;width:100%;margin-top:4px;padding:12px;
font:inherit;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--fg)}
input[type=file]{display:block;margin:8px 0 4px;max-width:100%}
.drop{border:2px dashed var(--line);border-radius:12px;padding:14px}
.check{display:flex;gap:10px;align-items:flex-start;font-weight:500}.check input{margin-top:4px}
.row{display:flex;gap:12px}.row label{flex:1}
details{margin:0 0 12px}summary{cursor:pointer;color:var(--muted);margin-bottom:8px}
button,.btn{display:inline-block;background:var(--accent);color:var(--accent-fg);border:0;border-radius:999px;
padding:12px 20px;font:600 16px/1 inherit;text-decoration:none;cursor:pointer;margin:4px 8px 4px 0}
button:disabled{opacity:.5}.btn.ghost{background:transparent;color:var(--fg);border:1px solid var(--line)}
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
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{_e(title)}</title>
<style>{CSS}</style></head><body>{body}</body></html>"""
