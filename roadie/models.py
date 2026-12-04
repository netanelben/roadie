"""Track record + CSV persistence (the CSVs are the hand-editable source of truth)."""

from __future__ import annotations

import csv
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .camelot import display_key, parse_key


@dataclass
class Track:
    id: str = ""
    artist: str = ""
    title: str = ""
    mix: str = ""
    featuring: str = ""
    spotify_url: str = ""        # optional: exact track for spotDL instead of a search
    confidence: float = 1.0
    sources: str = ""            # screenshot names, ';'-separated, or spotify:<playlist id>
    key: str = ""                # musical notation (Am, F#)
    bpm: str = ""                # kept as string so blanks survive CSV round trips
    key_source: str = ""         # "" / manual / analysis
    download_status: str = ""    # "" / downloaded / failed / skipped / purchased
    download_path: str = ""
    download_quality: str = ""   # e.g. "aac 128 kbps"
    matched_as: str = ""         # what spotDL actually matched
    notes: str = ""

    # --- helpers -------------------------------------------------------
    @property
    def camelot(self):
        return parse_key(self.key)

    @property
    def bpm_value(self) -> float | None:
        try:
            v = float(self.bpm)
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    @property
    def display(self) -> str:
        s = f"{self.artist} – {self.title}"
        if self.mix:
            s += f" ({self.mix})"
        return s

    @property
    def query(self) -> str:
        """Search string for stores / spotDL."""
        s = f"{self.artist} - {self.title}"
        if self.mix and self.mix.lower() not in {"original mix"}:
            s += f" {self.mix}"
        return s

    def normalise_key(self) -> None:
        if self.key:
            shown = display_key(self.key)
            if shown:
                self.key = shown


TRACK_FIELDS = [f.name for f in fields(Track)]


def slugify(*parts: str) -> str:
    s = " ".join(p for p in parts if p)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s.lower()).strip("-")
    return s[:80] or "track"


def make_id(artist: str, title: str, mix: str = "") -> str:
    return slugify(artist, title, mix)


_lock = threading.Lock()


def read_tracks(path: Path) -> list[Track]:
    if not path.exists():
        return []
    out: list[Track] = []
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            kwargs = {k: (row.get(k) or "").strip() for k in TRACK_FIELDS if k in row}
            try:
                kwargs["confidence"] = float(kwargs.get("confidence") or 1.0)
            except ValueError:
                kwargs["confidence"] = 1.0
            t = Track(**kwargs)
            if not t.id:
                t.id = make_id(t.artist, t.title, t.mix)
            if not t.artist and not t.title:
                continue
            # a key typed by hand with no source -> treat as manual
            if t.key and not t.key_source:
                t.key_source = "manual"
            t.normalise_key()
            out.append(t)
    return out


def write_tracks(path: Path, tracks: list[Track], extra_fields: list[str] | None = None,
                 extra: dict[str, dict] | None = None) -> None:
    """Write tracks atomically. `extra` maps track id -> extra column values."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = TRACK_FIELDS + (extra_fields or [])
    tmp = path.with_suffix(path.suffix + ".tmp")
    with _lock:
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for t in tracks:
                row = asdict(t)
                row["confidence"] = f"{t.confidence:.2f}"
                if extra and t.id in extra:
                    row.update(extra[t.id])
                w.writerow(row)
        tmp.replace(path)


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def write_rows(path: Path, rows: list[dict], cols: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)
