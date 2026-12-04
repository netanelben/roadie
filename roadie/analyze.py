"""Key/BPM for a synced set, from files you bought.

Matches input/purchased/ against tracks.csv, writes key/BPM/quality into tracks.csv, and (with
delete=True, as the web app does) removes the audio afterwards: the originals stay with you.
"""

from __future__ import annotations

import logging

from . import audio
from .config import PATHS
from .importer import PURCHASE_EXT, match_files
from .models import read_tracks, write_tracks

log = logging.getLogger("analyze")


def run(analyzer: str = "auto", delete: bool = False) -> None:
    PATHS.ensure()
    files = sorted(p for p in PATHS.purchased.rglob("*")
                   if p.is_file() and p.suffix.lower() in PURCHASE_EXT)
    try:
        tracks = read_tracks(PATHS.tracks_csv)
        if not tracks:
            raise SystemExit(f"no tracks in {PATHS.tracks_csv}")
        rows = [{"id": t.id, "artist": t.artist, "title": t.title, "mix": t.mix} for t in tracks]
        matches = match_files(rows, files)
        for t in tracks:
            if t.id not in matches:
                continue
            path, score = matches[t.id]
            try:
                info = audio.probe(path)
                a = audio.analyze(path, analyzer)
            except Exception as exc:
                log.warning("✘ %s: can't analyse '%s' (%s)", t.display, path.name, exc)
                continue
            manual = t.key_source == "manual"
            if not (manual and t.key):
                t.key = a.key.musical if a.key else t.key
                t.key_source = "analysis" if t.key else ""
            if not (manual and t.bpm_value) and a.bpm:
                t.bpm = f"{a.bpm:.1f}"
            t.download_status, t.download_quality = "purchased", info.summary
            log.info("✔ %s ← %s: %s %s BPM%s", t.display, path.name, t.key or "?", t.bpm or "?",
                     f" (loose match {score}, check it)" if score < 90 else "")
        used = {m[0] for m in matches.values()}
        for f in files:
            if f not in used:
                log.warning("? %s didn't match any track in this set", f.name)
        write_tracks(PATHS.tracks_csv, tracks)
    finally:
        if delete:
            for f in files:
                f.unlink(missing_ok=True)
