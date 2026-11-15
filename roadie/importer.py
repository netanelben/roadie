"""Stage 5 — match purchased files to the set, check quality, re-analyse, rename + tag.

Tracks with no purchased file fall back to their spotDL download (flagged lossy),
so output/set/ always holds a playable copy of every track that has any audio.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

from rapidfuzz import fuzz

from . import audio
from .camelot import bpm_change, key_transition, parse_key, HARMONIC
from .config import PATHS
from .models import read_rows, write_rows
from .tags import write_tags

log = logging.getLogger("import")

PURCHASE_EXT = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".m4a", ".alac"}
MATCH_THRESHOLD = 75

MANIFEST_FIELDS = [
    "position", "id", "artist", "title", "mix", "key", "camelot", "bpm", "file", "source",
    "original", "quality", "flags", "duration", "sample_rate", "bit_depth", "bitrate_kbps",
    "size", "kind", "transition",
]


def _norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[_\.]+", " ", s)
    s = re.sub(r"\b(feat|ft|featuring)\b", " ", s)
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


def file_label(path: Path) -> str:
    """Best guess at 'artist title mix' for a purchased file (tags first, then filename)."""
    artist, title = audio.read_tags(path)
    if artist and title:
        return f"{artist} {title}"
    stem = path.stem
    stem = re.sub(r"^\d{5,}[_\s-]+", "", stem)          # beatport id prefix "1234567_"
    stem = re.sub(r"^\d{1,3}\s*[-.]\s*", "", stem)      # "01 - "
    return stem


def match_files(rows: list[dict], files: list[Path]) -> dict[str, tuple[Path, int]]:
    """Greedy best-first assignment of files to set rows. Returns id -> (file, score)."""
    labels = {f: _norm(file_label(f)) for f in files}
    scored = []
    for r in rows:
        want = _norm(f"{r['artist']} {r['title']} {r.get('mix', '')}")
        want_nomix = _norm(f"{r['artist']} {r['title']}")
        # store filenames often have no artist: "1234567_Title_Original_Mix.wav"
        want_title = _norm(f"{r['title']} {r.get('mix') or 'original mix'}")
        for f, lab in labels.items():
            s = max(fuzz.token_set_ratio(want, lab), fuzz.token_sort_ratio(want_nomix, lab),
                    fuzz.token_sort_ratio(want_title, lab) - 5)
            if s >= MATCH_THRESHOLD:
                scored.append((s, r["id"], f))
    scored.sort(key=lambda x: -x[0])
    out: dict[str, tuple[Path, int]] = {}
    used: set[Path] = set()
    for s, tid, f in scored:
        if tid in out or f in used:
            continue
        out[tid] = (f, int(s))
        used.add(f)
    return out


_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def set_filename(pos: int, artist: str, title: str, mix: str, key: str, bpm: float | None, ext: str) -> str:
    name = f"{pos:02d} - {artist} - {title}"
    if mix:
        name += f" ({mix})"
    tag = " ".join(x for x in (key, f"{bpm:.0f}" if bpm else "") if x)
    if tag:
        name += f" [{tag}]"
    name = _BAD_CHARS.sub("_", name).strip(". ")
    return name[:200] + ext.lower()


def _kind(ext: str) -> str:
    return {".wav": "WAV File", ".aif": "AIFF File", ".aiff": "AIFF File", ".flac": "FLAC File",
            ".mp3": "MP3 File", ".m4a": "M4A File", ".alac": "M4A File"}.get(ext.lower(), "Audio File")


def run(analyze: bool = True, analyzer: str = "auto", spectrum: bool = True,
        fallback: bool = True) -> list[dict]:
    PATHS.ensure()
    rows = read_rows(PATHS.setlist_csv)
    if not rows:
        raise SystemExit(f"no {PATHS.setlist_csv.name} — run `order` first")
    files = sorted(p for p in PATHS.purchased.rglob("*")
                   if p.is_file() and p.suffix.lower() in PURCHASE_EXT)
    matches = match_files(rows, files)
    log.info("%d purchased file(s), %d matched to the set of %d", len(files), len(matches), len(rows))

    old = {r["file"] for r in read_rows(PATHS.manifest_csv)}
    manifest: list[dict] = []
    problems: list[str] = []

    for r in rows:
        pos = int(r["position"])
        src: Path | None = None
        source = ""
        if r["id"] in matches:
            src, score = matches[r["id"]]
            source = "purchased"
            if score < 90:
                problems.append(f"#{pos} {r['artist']} – {r['title']}: fuzzy match ({score}) to '{src.name}' — check it")
        elif fallback and r.get("download_path") and (PATHS.root / r["download_path"]).exists():
            src = PATHS.root / r["download_path"]
            source = "spotdl"
        if src is None:
            problems.append(f"#{pos} {r['artist']} – {r['title']}: no audio (not bought, not downloaded)")
            continue

        info = audio.probe(src)
        flags = audio.quality_flags(src, info, check_spectrum=spectrum and source == "purchased")
        if source == "purchased" and src.suffix.lower() not in (".wav", ".aif", ".aiff"):
            flags.insert(0, f"not WAV/AIFF ({src.suffix})")
        if source == "spotdl":
            flags.insert(0, "spotDL fallback — buy the WAV")

        key = r.get("key", "")
        bpm = float(r["bpm"]) if r.get("bpm") else None
        if source == "purchased" and analyze:
            try:
                a = audio.analyze(src, analyzer)
                set_key = parse_key(key)
                if a.key and set_key and a.key != set_key and \
                        key_transition(set_key, a.key).kind != HARMONIC:
                    flags.append(f"key disagrees: set says {set_key.musical}, file analyses as {a.key.musical}")
                pct, _ = bpm_change(bpm, a.bpm)
                if pct is not None and pct > 2:
                    flags.append(f"BPM disagrees: set says {bpm:g}, file analyses as {a.bpm:g}")
                manual = r.get("key_source") == "manual"
                if not manual or not key:
                    key = a.key.musical if a.key else key
                if (not manual or not bpm) and a.bpm:
                    bpm = a.bpm
            except Exception as exc:
                flags.append(f"analysis failed: {exc}")

        name = set_filename(pos, r["artist"], r["title"], r.get("mix", ""), key, bpm, src.suffix)
        dest = PATHS.set_dir / name
        if not dest.exists() or dest.stat().st_size != src.stat().st_size or \
                dest.stat().st_mtime < src.stat().st_mtime:
            shutil.copy2(src, dest)
        cam = parse_key(key)
        write_tags(dest, artist=r["artist"], title=r["title"], mix=r.get("mix", ""), key=key,
                   bpm=bpm, comment=f"{cam or ''} | set #{pos}".strip(" |"))
        if flags:
            problems.append(f"#{pos} {r['artist']} – {r['title']}: " + "; ".join(flags))
        manifest.append({
            "position": pos, "id": r["id"], "artist": r["artist"], "title": r["title"],
            "mix": r.get("mix", ""), "key": key, "camelot": str(cam) if cam else "",
            "bpm": f"{bpm:.2f}" if bpm else "", "file": name, "source": source,
            "original": str(src), "quality": info.summary, "flags": "; ".join(flags),
            "duration": f"{info.duration:.0f}", "sample_rate": info.sample_rate,
            "bit_depth": info.bit_depth or "", "bitrate_kbps": info.bitrate_kbps or "",
            "size": dest.stat().st_size, "kind": _kind(dest.suffix),
            "transition": f"{r.get('transition_icon', '')} {r.get('transition', '')}".strip(),
        })
        log.info("%02d %-9s %-45s %s", pos, source, name[:45], info.summary)

    # remove files from an earlier import that are no longer part of the set
    current = {m["file"] for m in manifest}
    for stale in old - current:
        p = PATHS.set_dir / stale
        if p.exists():
            p.unlink()
            log.info("removed stale %s", stale)

    write_rows(PATHS.manifest_csv, manifest, MANIFEST_FIELDS)
    unmatched = [f for f in files if f not in {m[0] for m in matches.values()}]
    n_buy = sum(1 for m in manifest if m["source"] == "purchased")
    print(f"\nImported {len(manifest)} of {len(rows)} tracks into {PATHS.set_dir} "
          f"({n_buy} purchased, {len(manifest) - n_buy} spotDL fallback).")
    if unmatched:
        print(f"\n❔ {len(unmatched)} purchased file(s) didn't match any track in the set:")
        for f in unmatched:
            print(f"   {f.name}")
    if problems:
        print(f"\n⚠️  {len(problems)} thing(s) to check:")
        for p in problems:
            print(f"   {p}")
    print()
    return manifest
