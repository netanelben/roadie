"""Clean OCR text, split feat./mix tags, and dedupe overlapping screenshots."""

from __future__ import annotations

import re
import unicodedata

from rapidfuzz import fuzz

from .models import Track, make_id

# --- OCR fix-ups -------------------------------------------------------------

_CHAR_FIXES = {
    "’": "'", "‘": "'", "`": "'", "“": '"', "”": '"',
    "—": "-", "–": "-", "‐": "-", "|": "I", "¦": "I",
    " ": " ",
}

_WORD_FIXES = [
    (r"\bRemlx\b", "Remix"), (r"\bRernix\b", "Remix"), (r"\bRemix\.", "Remix"),
    (r"\bOrlginal\b", "Original"), (r"\bOriginaI\b", "Original"),
    (r"\bExtencled\b", "Extended"), (r"\bExtendecl\b", "Extended"),
    (r"\bEdlt\b", "Edit"), (r"\bMlx\b", "Mix"), (r"\bMIx\b", "Mix"),
    (r"\bfeat,", "feat."), (r"\bFeat\b\.?", "feat."), (r"\bft\.?(?=\s)", "feat."),
    (r"\bfeaturing\b", "feat."), (r"\bVlP\b", "VIP"), (r"\bRadlo\b", "Radio"),
]

# leading glyphs OCR produces for the explicit badge / download arrow / heart icons
_LEADING_JUNK = re.compile(r"^(?:[EeⒺ🅴]\s+|[•·●○◉⬇↓✓✔♥❤+*=>»\-]+\s*)+")
_TRAILING_JUNK = re.compile(r"(?:\s+[•·…⋯:]+|\s+\d{1,2}:\d{2})+\s*$")


def clean_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    for a, b in _CHAR_FIXES.items():
        s = s.replace(a, b)
    for pat, rep in _WORD_FIXES:
        s = re.sub(pat, rep, s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _TRAILING_JUNK.sub("", s).strip()
    return s


def clean_artist(s: str) -> str:
    s = clean_text(s)
    # "E  Artist" (explicit badge) / "⬇ Artist" (downloaded) / "Song • Artist"
    s = _LEADING_JUNK.sub("", s).strip()
    s = re.sub(r"^(?:Song|Single|EP|Album)\s*[•·]\s*", "", s, flags=re.I)
    return s.strip(" ,;")


def is_truncated(s: str) -> bool:
    return s.endswith("…") or s.endswith("...")


# --- title / artist parsing --------------------------------------------------

_MIX_WORDS = (
    r"(?:extended|original|radio|club|dub|vip|instrumental|acoustic|live|"
    r"mix|remix|edit|rework|re-edit|bootleg|flip|version|remaster(?:ed)?|"
    r"remastered \d{4}|\d{4} remaster)"
)
_FEAT_RE = re.compile(r"[\(\[]\s*(?:feat\.|with)\s+([^\)\]]+)[\)\]]", re.I)
_FEAT_BARE_RE = re.compile(r"\s+feat\.\s+(.+)$", re.I)
_MIX_PAREN_RE = re.compile(rf"[\(\[]\s*([^\)\]]*\b{_MIX_WORDS}\b[^\)\]]*)[\)\]]", re.I)
_MIX_DASH_RE = re.compile(rf"\s+-\s+([^-]*\b{_MIX_WORDS}\b[^-]*)$", re.I)


def split_title(raw_title: str) -> tuple[str, str, str]:
    """'Song (feat. X) - Y Remix' -> ('Song', 'Y Remix', 'X')."""
    title = clean_text(raw_title).rstrip("…").rstrip(".").strip() if is_truncated(raw_title) else clean_text(raw_title)
    featuring = ""
    m = _FEAT_RE.search(title)
    if m:
        featuring = m.group(1).strip()
        title = (title[:m.start()] + title[m.end():]).strip()
    mix = ""
    m = _MIX_PAREN_RE.search(title)
    if m:
        mix = m.group(1).strip()
        title = (title[:m.start()] + title[m.end():]).strip()
    else:
        m = _MIX_DASH_RE.search(title)
        if m:
            mix = m.group(1).strip()
            title = title[:m.start()].strip()
    if not featuring:
        m = _FEAT_BARE_RE.search(title)
        if m:
            featuring = m.group(1).strip()
            title = title[:m.start()].strip()
    title = re.sub(r"\s{2,}", " ", title).strip(" -")
    return title, mix, featuring


def split_artist(raw_artist: str) -> tuple[str, str]:
    """'A feat. B' -> ('A', 'B')."""
    artist = clean_artist(raw_artist)
    if is_truncated(artist):
        artist = artist.rstrip("…").rstrip(".").strip()
    m = re.search(r"\s+(?:feat\.|with)\s+(.+)$", artist, flags=re.I)
    if m:
        return artist[:m.start()].strip(), m.group(1).strip()
    return artist, ""


def build_track(raw_title: str, raw_artist: str, confidence: float, source: str) -> Track:
    title, mix, feat_t = split_title(raw_title)
    artist, feat_a = split_artist(raw_artist)
    featuring = ", ".join(x for x in (feat_t, feat_a) if x)
    conf = confidence
    notes = []
    if is_truncated(raw_title) or is_truncated(raw_artist):
        conf = min(conf, 0.7)
        notes.append("truncated in screenshot")
    if not artist or not title:
        conf = min(conf, 0.4)
    return Track(
        id=make_id(artist, title, mix), artist=artist, title=title, mix=mix,
        featuring=featuring, confidence=round(conf, 2), sources=source,
        notes="; ".join(notes),
    )


# --- dedupe ------------------------------------------------------------------

def match_key(t: Track) -> str:
    s = f"{t.artist} {t.title} {t.mix}".lower()
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


def same_track(a: Track, b: Track, threshold: int = 90) -> bool:
    ka, kb = match_key(a), match_key(b)
    if not ka or not kb:
        return False
    if fuzz.token_sort_ratio(ka, kb) >= threshold:
        return True
    # one side truncated ("Strobe - Club Ed…"): prefix match on title, same artist
    ta, tb = a.title.lower(), b.title.lower()
    if ("truncated" in a.notes or "truncated" in b.notes) and \
            fuzz.ratio(a.artist.lower(), b.artist.lower()) >= threshold:
        short, long_ = sorted((ta, tb), key=len)
        if len(short) >= 4 and long_.startswith(short):
            return True
    return False


def _merge(keep: Track, other: Track) -> Track:
    """Merge `other` into `keep`, preferring the higher-confidence, longer text."""
    if other.confidence > keep.confidence or (
            "truncated" in keep.notes and "truncated" not in other.notes):
        base, extra = other, keep
    else:
        base, extra = keep, other
    srcs = sorted({s for s in (base.sources + ";" + extra.sources).split(";") if s})
    base.sources = ";".join(srcs)
    base.confidence = max(base.confidence, extra.confidence)
    if not base.mix and extra.mix:
        base.mix = extra.mix
    if not base.featuring and extra.featuring:
        base.featuring = extra.featuring
    if "truncated" in base.notes and "truncated" not in extra.notes:
        base.notes = extra.notes
    return base


def dedupe(tracks: list[Track], threshold: int = 90) -> list[Track]:
    out: list[Track] = []
    for t in tracks:
        for i, existing in enumerate(out):
            if same_track(existing, t, threshold):
                out[i] = _merge(existing, t)
                break
        else:
            out.append(t)
    for t in out:
        t.id = make_id(t.artist, t.title, t.mix)
    return out
