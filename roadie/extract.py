"""Stage 1 — read Spotify screenshots, pull out (title, artist) rows, write tracks.csv."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import PATHS, env
from .models import Track, read_tracks, write_tracks
from .normalize import build_track, clean_text, dedupe, same_track

log = logging.getLogger("extract")

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
LOW_CONFIDENCE = 0.75
CLAUDE_MODEL = "claude-opus-5-5"


@dataclass
class OcrLine:
    text: str
    conf: float  # 0..1
    x: int
    y: int
    w: int
    h: int


@dataclass
class Row:
    title: str
    artist: str
    confidence: float


# --- UI noise filter -----------------------------------------------------------

_NOISE_WORDS = {
    "shuffle", "play", "shuffle play", "liked songs", "download", "downloaded", "downloading", "add",
    "sort", "filter", "search", "edit", "recommended", "sponsored", "advertisement",
    "ad", "home", "your library", "library", "premium", "create", "songs", "song",
    "albums", "album", "playlists", "playlist", "artists", "artist", "podcasts",
    "made for you", "recents", "recently played", "see all", "about", "following",
    "follow", "spotify", "add to this playlist", "add to playlist", "smart shuffle",
    "find in playlist", "search in playlist", "preview", "enhance", "e", "lyrics",
    "connect to a device", "devices available", "explore", "single", "ep",
    "popular releases", "more by", "you might also like", "listen on spotify",
}
_NOISE_RE = [
    re.compile(p, re.I) for p in (
        r"^\d{1,2}:\d{2}(\s*(am|pm))?$",           # 3:45 duration / 9:41 clock
        r"^\d+\s*(songs?|likes?|saves?|tracks?)\b",  # "120 songs, 7 hr 3 min"
        r"^\d+\s*h(r|ours?)?\s*\d*\s*m(in)?",      # "7 hr 3 min"
        r"^\d+\s*min\b",
        r"^\d{1,3}\s*%$",                           # battery
        r"^[\W_\d]+$",                              # pure symbols / numbers
        r"^(january|february|march|april|may|june|july|august|september|october|"
        r"november|december)\b.*\d{4}$",
        r"^\d{4}\s*[•·]",                           # "2019 • Album"
        r"\b(sponsored|advertisement)\b",
        r"^(lte|5g|4g|wi-?fi)$",
    )
]


def is_noise(text: str) -> bool:
    t = clean_text(text).strip(" •·.:").lower()
    if len(t) < 2 or t in _NOISE_WORDS:
        return True
    return any(r.search(t) for r in _NOISE_RE)


# --- layout -> rows (engine independent, unit tested) ---------------------------

def rows_from_lines(lines: list[OcrLine], width: int, height: int,
                    top_frac: float = 0.06, bottom_frac: float = 0.86) -> list[Row]:
    """Pair each title line with the artist line directly below it.

    Spotify rows look like:   [art]  Title (bigger, white)
                                     E  Artist (smaller, grey)
    The status bar (top) and now-playing bar + tab bar (bottom) are cropped off.
    """
    cand = [ln for ln in lines
            if top_frac * height <= ln.y <= bottom_frac * height and not is_noise(ln.text)]
    # the playlist/album name above the list is set much bigger than song titles
    if len(cand) >= 4:
        heights = sorted(ln.h for ln in cand)
        median = heights[len(heights) // 2]
        cand = [ln for ln in cand if ln.h <= 1.5 * median]
    cand.sort(key=lambda ln: (ln.y, ln.x))
    rows: list[Row] = []
    used: set[int] = set()
    x_tol = max(0.05 * width, 12)
    for i, top in enumerate(cand):
        if i in used:
            continue
        for j in range(i + 1, min(i + 4, len(cand))):
            if j in used:
                continue
            below = cand[j]
            gap = below.y - (top.y + top.h)
            if gap > 1.4 * max(top.h, below.h):
                break
            if gap < -0.3 * top.h or abs(below.x - top.x) > x_tol:
                continue
            conf = (top.conf + below.conf) / 2
            if below.h > top.h * 1.15:  # artist line should not be taller than the title
                conf *= 0.8
            rows.append(Row(top.text, below.text, round(conf, 3)))
            used.update({i, j})
            break
    return rows


def group_words(words: list[dict]) -> list[OcrLine]:
    """Group tesseract word boxes into visual lines."""
    # 1) bands: words whose vertical extents overlap belong to the same visual row.
    #    (Sorting by centre alone breaks lines: descenders push "Losing" below "It".)
    bands: list[list[dict]] = []
    for w in sorted(words, key=lambda w: w["top"]):
        top, bot = w["top"], w["top"] + w["height"]
        for band in bands:
            # compare against the band's typical word box, not its union, so a band
            # can't grow downward and swallow the (smaller) artist line below it
            tops = sorted(b["top"] for b in band)
            bots = sorted(b["top"] + b["height"] for b in band)
            btop, bbot = tops[len(tops) // 2], bots[len(bots) // 2]
            overlap = min(bot, bbot) - max(top, btop)
            if overlap > 0.5 * min(w["height"], bbot - btop):
                band.append(w)
                break
        else:
            bands.append([w])
    # 2) split each band left-to-right where there's a big horizontal gap
    lines: list[list[dict]] = []
    for band in bands:
        band.sort(key=lambda w: w["left"])
        cur = [band[0]]
        for w in band[1:]:
            ref = cur[-1]
            gap = w["left"] - (ref["left"] + ref["width"])
            if gap > 3 * max(ref["height"], w["height"]):
                lines.append(cur)
                cur = [w]
            else:
                cur.append(w)
        lines.append(cur)
    out = []
    for line in lines:
        text = " ".join(w["text"] for w in line)
        x0 = min(w["left"] for w in line)
        y0 = min(w["top"] for w in line)
        x1 = max(w["left"] + w["width"] for w in line)
        y1 = max(w["top"] + w["height"] for w in line)
        conf = sum(w["conf"] for w in line) / len(line) / 100
        out.append(OcrLine(text, conf, x0, y0, x1 - x0, y1 - y0))
    return out


# --- engines ---------------------------------------------------------------------

_TIME_RE = re.compile(r"^-?\d{1,2}:\d{2}$")


def _tesseract_words(img, min_conf: float = 30, psm: int = 11) -> list[dict]:
    """Run tesseract on a (preprocessed, already-scaled) image; return word boxes."""
    import pytesseract

    data = pytesseract.image_to_data(img, config=f"--psm {psm}", output_type=pytesseract.Output.DICT)
    words = []
    for i, text in enumerate(data["text"]):
        text = (text or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if not text or conf < min_conf:
            continue
        words.append({"text": text, "conf": conf, "left": data["left"][i], "top": data["top"][i],
                      "width": data["width"][i], "height": data["height"][i],
                      "line": (data["block_num"][i], data["par_num"][i], data["line_num"][i])})
    return words


def find_now_playing_anchor(lines: list[OcrLine], width: int, height: int) -> int | None:
    """The Now Playing screen has elapsed/remaining time labels under the progress bar
    ('3:42' at the left, '-1:57' at the right). Return their y, or None for list views."""
    for ln in lines:
        if ln.y < 0.4 * height or not _TIME_RE.match(ln.text.replace(" ", "")):
            continue
        for other in lines:
            if other is ln or abs(other.y - ln.y) > 0.012 * height:
                continue
            left, right = (ln, other) if ln.x < other.x else (other, ln)
            if left.x < 0.2 * width and right.x + right.w > 0.75 * width:
                return min(ln.y, other.y)
    # sometimes only one label is readable: a '-1:57' remaining-time label at the right
    for ln in lines:
        if ln.y >= 0.5 * height and ln.text.startswith("-") and _TIME_RE.match(ln.text) \
                and ln.x + ln.w > 0.75 * width:
            return ln.y
    return None


NOW_PLAYING_ANCHOR = 0.76  # typical y of the time labels, as a fraction of screen height


def _now_playing_row(img, anchor_y: int) -> list[Row]:
    """Read the title + artist block just above the progress bar, left of the ✕/⊕ buttons.

    The background changes colour with the album art, so the block is OCR'd twice
    (inverted, and thresholded on the brightest pixels) and the better line wins.
    """
    import numpy as np
    from PIL import Image, ImageOps

    w, h = img.size
    box = (int(0.04 * w), max(0, int(anchor_y - 0.115 * h)), int(0.745 * w), int(anchor_y - 0.035 * h))
    crop = img.convert("L").crop(box)
    g = np.asarray(crop, dtype=np.float32)
    thr = max(150.0, float(np.percentile(g, 97)) - 70)
    variants = [
        ImageOps.autocontrast(ImageOps.invert(crop)),
        Image.fromarray(np.where(g >= thr, 0, 255).astype(np.uint8)),
    ]
    best: list[tuple[str, float, bool]] | None = None
    for v in variants:
        scale = 3
        v = v.resize((v.width * scale, v.height * scale), Image.LANCZOS)
        lines: dict[tuple, list[dict]] = {}
        for wd in _tesseract_words(v, min_conf=0, psm=6):
            lines.setdefault(wd["line"], []).append(wd)
        got = []
        for ws in sorted(lines.values(), key=lambda ws: min(x["top"] for x in ws)):
            # leading quote-ish marks are left over from the marquee fade at the left edge
            text = clean_text(" ".join(x["text"] for x in ws)).lstrip(" '‘’|").rstrip(" |")
            if not text or is_noise(text):
                continue
            conf = sum(x["conf"] for x in ws) / len(ws) / 100
            # a scrolling (marquee) title runs into the edge of the text area: it's cut off
            right = max(x["left"] + x["width"] for x in ws)
            got.append((text, conf, right > 0.93 * v.width))
        got = got[:2]
        if len(got) < 2:
            continue
        if best is None:
            best = got
        else:  # keep the more confident reading of each line
            best = [a if a[1] >= b[1] else b for a, b in zip(best, got)]
    if not best:
        return []
    (title, tconf, cut), (artist, aconf, artist_cut) = best
    # build_track() lowers confidence for truncated text and notes it for review
    if cut:
        title += "…"
    if artist_cut:
        artist += "…"
    return [Row(title, artist, round((tconf + aconf) / 2, 3))]


def _tesseract_rows(path: Path) -> list[Row]:
    from PIL import Image, ImageOps

    original = Image.open(path).convert("RGB")
    img = original.convert("L")
    w, h = img.size
    # Spotify is white-on-black: invert so tesseract sees dark text on light
    import numpy as np

    if float(np.asarray(img.resize((32, 32))).mean()) < 128:
        img = ImageOps.invert(img)
    scale = 2 if w < 1600 else 1
    img = ImageOps.autocontrast(img.resize((w * scale, h * scale)))
    words = _tesseract_words(img)
    for wd in words:
        for k in ("left", "top", "width", "height"):
            wd[k] //= scale
    lines = group_words(words)
    anchor = find_now_playing_anchor(lines, w, h)
    if anchor is not None:
        log.debug("%s: Now Playing screen (time labels at y=%d)", path.name, anchor)
        return _now_playing_row(original, anchor)
    rows = rows_from_lines(lines, w, h)
    if not rows and h > 1.8 * w:
        # nothing list-like found on a phone screenshot: try the usual Now Playing position
        # (on light album colours the time labels are too faint to find)
        rows = _now_playing_row(original, int(NOW_PLAYING_ANCHOR * h))
    return rows


_CLAUDE_PROMPT = (
    "This is a screenshot of the Spotify mobile app: either a list (playlist, album or Liked "
    "Songs view) or the Now Playing screen (one song: big title with the artist under it, above "
    "the progress bar). List every song that is visible, top to bottom, as title + artist exactly as shown "
    "(keep feat./remix text that is part of the title). Ignore UI: headers, playlist name, "
    "Shuffle/Play buttons, ads, durations, the 'E' explicit badge, download icons, the "
    "now-playing bar at the bottom and the tab bar. If a row is cut off at the top or bottom "
    "edge, include it only if both title and artist are readable. If text is truncated with "
    "'…', keep the '…'. confidence is 0-1: how sure you are you read the row correctly."
)


def _claude_rows(path: Path) -> list[Row]:
    import anthropic
    from pydantic import BaseModel

    class SongRow(BaseModel):
        title: str
        artist: str
        confidence: float

    class SongRows(BaseModel):
        rows: list[SongRow]

    media = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".webp": "image/webp"}[path.suffix.lower()]
    data = base64.standard_b64encode(path.read_bytes()).decode()
    client = anthropic.Anthropic()
    resp = client.messages.parse(
        model=env("DJ_CLAUDE_MODEL", CLAUDE_MODEL),
        max_tokens=8000,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}},
            {"type": "text", "text": _CLAUDE_PROMPT},
        ]}],
        output_format=SongRows,
    )
    if resp.stop_reason == "refusal" or resp.parsed_output is None:
        raise RuntimeError(f"Claude returned no rows for {path.name} (stop_reason={resp.stop_reason})")
    return [Row(r.title, r.artist, max(0.0, min(1.0, r.confidence)))
            for r in resp.parsed_output.rows]


def pick_engine(requested: str) -> str:
    if requested == "auto":
        if env("ANTHROPIC_API_KEY"):
            return "claude"
        return "tesseract"
    return requested


def _check_engine(engine: str) -> None:
    if engine == "tesseract" and not (shutil.which("tesseract") or env("TESSERACT_CMD")):
        raise SystemExit(
            "tesseract is not installed. Install it with `brew install tesseract`, "
            "or set ANTHROPIC_API_KEY and use --engine claude.")
    if engine == "tesseract" and env("TESSERACT_CMD"):
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd = env("TESSERACT_CMD")
    if engine == "claude" and not env("ANTHROPIC_API_KEY"):
        raise SystemExit("--engine claude needs ANTHROPIC_API_KEY in your environment or .env")


def _image_sort_key(path: Path):
    """Natural order: 'x.jpeg' before 'x (1).jpeg' before 'x (2).jpeg' (WhatsApp/AirDrop names)."""
    m = re.match(r"^(.*?)(?: \((\d+)\))?$", path.stem)
    return (str(path.parent), m.group(1), int(m.group(2) or 0))


def list_images(folder: Path) -> list[Path]:
    """All screenshots in the folder and any subfolders (e.g. input/screenshots/set001/)."""
    if not folder.exists():
        return []
    return sorted((p for p in folder.rglob("*")
                   if p.is_file() and p.suffix.lower() in IMAGE_EXT and not p.name.startswith(".")),
                  key=_image_sort_key)


def _cache_file(path: Path, engine: str) -> Path:
    digest = hashlib.sha1(path.read_bytes()).hexdigest()[:16]
    return PATHS.cache / "ocr" / f"{engine}-{digest}.json"


def read_screenshot(path: Path, engine: str) -> list[Row]:
    # tesseract is free and fast; only cache the paid Claude results
    if engine != "claude":
        return _tesseract_rows(path)
    cache = _cache_file(path, engine)
    if cache.exists():
        return [Row(**r) for r in json.loads(cache.read_text())]
    rows = _claude_rows(path) if engine == "claude" else _tesseract_rows(path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps([r.__dict__ for r in rows], ensure_ascii=False, indent=1))
    return rows


# --- stage -----------------------------------------------------------------------

def run(engine: str = "auto", fresh: bool = False, yes: bool = False,
        threshold: int = 90) -> list[Track]:
    PATHS.ensure()
    images = list_images(PATHS.screenshots)
    existing = [] if fresh else read_tracks(PATHS.tracks_csv)
    if not images:
        log.warning("no screenshots in %s", PATHS.screenshots)
        return existing
    engine = pick_engine(engine)
    _check_engine(engine)

    if engine == "claude":
        todo = [p for p in images if not _cache_file(p, engine).exists()]
        if todo and not yes:
            msg = (f"Claude vision is a paid API call: {len(todo)} screenshot(s) to send "
                   f"to {env('DJ_CLAUDE_MODEL', CLAUDE_MODEL)} (cached ones are free). Continue? [y/N] ")
            if not sys.stdin.isatty():
                raise SystemExit(msg.replace("Continue? [y/N] ", "Re-run with --yes to allow."))
            if input(msg).strip().lower() not in {"y", "yes"}:
                raise SystemExit("aborted — no API calls made. Use --engine tesseract for free OCR.")

    log.info("reading %d screenshot(s) with %s", len(images), engine)
    found: list[Track] = []
    for img in images:
        try:
            rows = read_screenshot(img, engine)
        except Exception as exc:  # keep going; report at the end
            log.error("%s: %s", img.name, exc)
            continue
        log.info("  %-40s %2d rows", img.name, len(rows))
        for r in rows:
            found.append(build_track(r.title, r.artist, r.confidence, img.name))

    unique = dedupe(found, threshold)
    log.info("%d rows -> %d unique tracks", len(found), len(unique))

    # merge: rows already in tracks.csv win (keeps your hand edits)
    merged = list(existing)
    added = 0
    for t in unique:
        match = next((e for e in merged if same_track(e, t, threshold)), None)
        if match:
            srcs = set(filter(None, match.sources.split(";"))) | set(filter(None, t.sources.split(";")))
            match.sources = ";".join(sorted(srcs))
        else:
            merged.append(t)
            added += 1
    write_tracks(PATHS.tracks_csv, merged)
    log.info("wrote %s (%d tracks, %d new)", PATHS.tracks_csv, len(merged), added)

    low = [t for t in merged if t.confidence < LOW_CONFIDENCE]
    if low:
        print(f"\n⚠️  {len(low)} low-confidence row(s) — check/fix these in {PATHS.tracks_csv}:")
        for t in low:
            print(f"   {t.confidence:.2f}  {t.artist!r:32} {t.title!r:40} [{t.sources}] {t.notes}")
        print("   (delete junk rows, fix typos, then re-run the next stage; extract won't overwrite edits)\n")
    return merged
