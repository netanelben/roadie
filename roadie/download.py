"""Stage 2 — download each track with spotDL, then analyse key + BPM locally.

Quality: spotDL is asked for `--format m4a --bitrate disable`, which copies the
original YouTube Music AAC stream without re-encoding (≈128 kbps, or 256 kbps
with a YouTube Music Premium cookie file). That is the best spotDL can give;
converting to WAV would only make the file bigger, not better. Buy the WAV for
anything you'll play loud.
"""

from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from rapidfuzz import fuzz

from . import audio
from .config import PATHS, env
from .models import Track, read_tracks, write_tracks

log = logging.getLogger("download")

AUDIO_EXT = {".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav"}


def _spotdl_cmd() -> list[str]:
    exe = shutil.which("spotdl")
    venv_exe = Path(sys.executable).parent / "spotdl"
    if venv_exe.exists():
        return [str(venv_exe)]
    if exe:
        return [exe]
    return [sys.executable, "-m", "spotdl"]


def find_download(track_id: str) -> Path | None:
    for p in sorted(PATHS.downloads.glob(f"{track_id}.*")):
        if p.suffix.lower() in AUDIO_EXT:
            return p
    return None


def build_command(t: Track) -> list[str]:
    fmt = env("DJ_SPOTDL_FORMAT", "m4a")
    cmd = _spotdl_cmd() + [
        "download", t.spotify_url or t.query,
        "--output", str(PATHS.downloads / f"{t.id}.{{output-ext}}"),
        "--format", fmt,
        "--bitrate", env("DJ_SPOTDL_BITRATE", "disable"),
        "--overwrite", "skip",
        "--threads", "1",
        "--print-errors",
    ]
    if env("DJ_SPOTDL_AUDIO"):
        cmd += ["--audio", *env("DJ_SPOTDL_AUDIO").split()]
    if env("DJ_SPOTDL_COOKIE_FILE"):
        cmd += ["--cookie-file", env("DJ_SPOTDL_COOKIE_FILE")]
    if env("SPOTIFY_CLIENT_ID") and env("SPOTIFY_CLIENT_SECRET"):
        cmd += ["--client-id", env("SPOTIFY_CLIENT_ID"),
                "--client-secret", env("SPOTIFY_CLIENT_SECRET")]
    if env("DJ_SPOTDL_EXTRA"):
        cmd += shlex.split(env("DJ_SPOTDL_EXTRA"))
    return cmd


def _last_error(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if any(w in ln.lower() for w in ("error", "lookuperror", "no results", "rate", "failed")):
            return ln[:200]
    return lines[-1][:200] if lines else "unknown error"


def download_one(t: Track, timeout: int = 600) -> tuple[str, str]:
    """Returns (status, note)."""
    existing = find_download(t.id)
    if existing:
        return "downloaded", ""
    cmd = build_command(t)
    log.debug("running: %s", " ".join(shlex.quote(c) for c in cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "failed", "spotDL timed out"
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if find_download(t.id):
        return "downloaded", ""
    return "failed", _last_error(out)


def match_problem(t: Track, got_artist: str, got_title: str) -> str:
    """Why spotDL's pick looks wrong, or '' if it looks right.

    Title and artist are checked separately: a combined score lets e.g. 'The Irresistible
    Force - Bliss' match 'Bassnectar - Irresistible Force'. partial_ratio tolerates titles
    that were cut off in the screenshot.
    """
    want_title = f"{t.title} {t.mix}".strip().lower()
    got_t, got_a = got_title.lower(), got_artist.lower()
    if fuzz.partial_ratio(t.title.lower(), got_t) < 75:
        return "different title"
    if t.artist and fuzz.token_set_ratio(t.artist.lower(), got_a) < 60 \
            and fuzz.partial_ratio(t.artist.lower(), got_a) < 75:
        return "different artist"
    if t.mix and fuzz.partial_ratio(t.mix.lower(), got_t) < 70:
        return f"wanted '{t.mix}', may be a different version"
    # 'Song - Late Night Mix' vs 'Song - Original': same song, different version
    if " - " in t.title and " - " in got_title:
        want_v = t.title.rsplit(" - ", 1)[1].lower().rstrip("…. ")
        got_v = got_t.rsplit(" - ", 1)[1]
        if len(want_v) >= 3 and not got_v.startswith(want_v[:3]) and fuzz.partial_ratio(want_v, got_v) < 70:
            return f"wanted '{t.title.rsplit(' - ', 1)[1]}', may be a different version"
    if fuzz.token_set_ratio(want_title, got_t) < 60:
        return "title differs"
    return ""


def post_process(t: Track, path: Path, analyzer: str) -> None:
    """Record quality, what spotDL matched, cover art and (unless manual) key/BPM."""
    try:
        info = audio.probe(path)
        t.download_quality = info.summary
    except Exception as exc:
        t.download_quality = "?"
        log.warning("%s: ffprobe failed: %s", path.name, exc)
    artist, title = audio.read_tags(path)
    if artist or title:
        t.matched_as = f"{artist} - {title}"
        problem = match_problem(t, artist, title)
        if problem and "check match" not in t.notes:
            t.notes = "; ".join(filter(None, [t.notes, f"check match: {problem} (spotDL got '{t.matched_as}')"]))
    audio.extract_cover(path, PATHS.covers / f"{t.id}.jpg")
    if t.key_source == "manual" and t.key and t.bpm_value:
        return
    try:
        a = audio.analyze(path, analyzer)
    except Exception as exc:
        log.warning("%s: analysis failed: %s", t.display, exc)
        return
    manual = t.key_source == "manual"
    if not (manual and t.key):
        t.key = a.key.musical if a.key else ""
        t.key_source = "analysis"
    if not (manual and t.bpm_value):
        t.bpm = f"{a.bpm:.1f}" if a.bpm else ""


def run(jobs: int = 2, retry_failed: bool = False, analyzer: str = "auto",
        only: str | None = None) -> list[Track]:
    PATHS.ensure()
    tracks = read_tracks(PATHS.tracks_csv)
    if not tracks:
        raise SystemExit(f"no tracks in {PATHS.tracks_csv} — run `extract` first")
    if not shutil.which("ffmpeg"):
        raise SystemExit("spotDL needs ffmpeg — `brew install ffmpeg`")

    todo = []
    for t in tracks:
        if t.sources.startswith("spotify:"):
            continue  # synced from Spotify: buy these, never download them
        if only and only.lower() not in t.display.lower():
            continue
        path = find_download(t.id)
        if path:
            if t.download_status != "downloaded" or not t.key or not t.bpm_value:
                todo.append(t)  # downloaded earlier but not analysed yet
            continue
        if t.download_status == "failed" and not retry_failed:
            continue
        if t.download_status == "skipped":
            continue
        todo.append(t)

    skipped_failed = sum(1 for t in tracks if t.download_status == "failed" and not find_download(t.id))
    log.info("%d track(s) to download/analyse (%d already done%s)", len(todo),
             len(tracks) - len(todo) - (0 if retry_failed else skipped_failed),
             f", {skipped_failed} failed earlier — use --retry-failed" if skipped_failed and not retry_failed else "")

    def work(t: Track) -> Track:
        status, note = download_one(t)
        t.download_status = status
        if status == "downloaded":
            path = find_download(t.id)
            t.download_path = str(path.relative_to(PATHS.root)) if path else ""
            post_process(t, path, analyzer)
            log.info("✔ %-50s %-4s %6s  %s", t.display[:50], t.key or "?", t.bpm or "?", t.download_quality)
        else:
            t.notes = "; ".join(filter(None, [n for n in t.notes.split("; ") if not n.startswith("download:")]
                                       + [f"download: {note}"]))
            log.warning("✘ %-50s -> buy it (%s)", t.display[:50], note)
        write_tracks(PATHS.tracks_csv, tracks)  # save after every track (resumable)
        return t

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = [pool.submit(work, t) for t in todo]
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as exc:  # pragma: no cover
                log.error("download worker crashed: %s", exc)

    write_tracks(PATHS.tracks_csv, tracks)
    ok = sum(1 for t in tracks if t.download_status == "downloaded")
    failed = [t for t in tracks if t.download_status == "failed"]
    log.info("downloads: %d ok, %d failed (failed ones are flagged 'buy' in the song list)", ok, len(failed))
    no_key = [t for t in tracks if not t.camelot or not t.bpm_value]
    if no_key:
        log.info("%d track(s) still without key/BPM — fill them in %s if you know them",
                 len(no_key), PATHS.tracks_csv.name)
    return tracks
