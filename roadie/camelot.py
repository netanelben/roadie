"""Musical key <-> Camelot wheel conversion and transition rules.

Keys are *displayed* in musical notation (Am, C#m, F) but all compatibility
logic runs on Camelot codes (8A, 12A, 7B).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Camelot number -> (minor display name, major display name)
_WHEEL: dict[int, tuple[str, str]] = {
    1: ("Abm", "B"),
    2: ("Ebm", "F#"),
    3: ("Bbm", "Db"),
    4: ("Fm", "Ab"),
    5: ("Cm", "Eb"),
    6: ("Gm", "Bb"),
    7: ("Dm", "F"),
    8: ("Am", "C"),
    9: ("Em", "G"),
    10: ("Bm", "D"),
    11: ("F#m", "A"),
    12: ("C#m", "E"),
}

# pitch class (C=0) for every spelling we accept
_PITCH = {
    "C": 0, "B#": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3, "E": 4, "FB": 4,
    "F": 5, "E#": 5, "F#": 6, "GB": 6, "G": 7, "G#": 8, "AB": 8, "A": 9,
    "A#": 10, "BB": 10, "B": 11, "CB": 11,
}

# pitch class -> camelot number
_MAJOR_PC_TO_NUM = {11: 1, 6: 2, 1: 3, 8: 4, 3: 5, 10: 6, 5: 7, 0: 8, 7: 9, 2: 10, 9: 11, 4: 12}
_MINOR_PC_TO_NUM = {8: 1, 3: 2, 10: 3, 5: 4, 0: 5, 7: 6, 2: 7, 9: 8, 4: 9, 11: 10, 6: 11, 1: 12}

_CAMELOT_RE = re.compile(r"^\s*(1[0-2]|0?[1-9])\s*([AB])\s*$", re.I)
_OPENKEY_RE = re.compile(r"^\s*(1[0-2]|0?[1-9])\s*([MD])\s*$", re.I)
_MUSICAL_RE = re.compile(
    r"^\s*([A-G])\s*([#♯b♭]?)\s*(m|min|minor|maj|major|M)?\s*$"
)


@dataclass(frozen=True, order=True)
class Camelot:
    number: int  # 1..12
    letter: str  # "A" (minor) or "B" (major)

    def __str__(self) -> str:
        return f"{self.number}{self.letter}"

    @property
    def is_minor(self) -> bool:
        return self.letter == "A"

    @property
    def musical(self) -> str:
        minor, major = _WHEEL[self.number]
        return minor if self.is_minor else major

    @property
    def pitch_class(self) -> int:
        table = _MINOR_PC_TO_NUM if self.is_minor else _MAJOR_PC_TO_NUM
        return next(pc for pc, n in table.items() if n == self.number)


def parse_key(text: str | None) -> Camelot | None:
    """Parse 'Am', 'A minor', 'C#m', 'Dbm', 'F', '8A', '1m' (Open Key) ... -> Camelot."""
    if not text:
        return None
    s = str(text).strip()
    if not s or s in {"?", "-", "none", "None"}:
        return None
    m = _CAMELOT_RE.match(s)
    if m:
        return Camelot(int(m.group(1)), m.group(2).upper())
    m = _OPENKEY_RE.match(s)
    if m:  # Open Key: 1d = C major = 8B ; 1m = Am = 8A
        n = (int(m.group(1)) + 6) % 12 + 1
        return Camelot(n, "A" if m.group(2).lower() == "m" else "B")
    m = _MUSICAL_RE.match(s.replace("♯", "#").replace("♭", "b"))
    if not m:
        return None
    root = m.group(1).upper() + (m.group(2) or "").replace("b", "B").replace("♭", "B")
    pc = _PITCH.get(root)
    if pc is None:
        return None
    qual = m.group(3) or ""
    minor = qual in {"m", "min", "minor"}
    table = _MINOR_PC_TO_NUM if minor else _MAJOR_PC_TO_NUM
    return Camelot(table[pc], "A" if minor else "B")


def key_from_pitch_class(pc: int, minor: bool) -> Camelot:
    table = _MINOR_PC_TO_NUM if minor else _MAJOR_PC_TO_NUM
    return Camelot(table[pc % 12], "A" if minor else "B")


def display_key(text: str | None) -> str:
    k = parse_key(text)
    return k.musical if k else ""


# --- transitions -----------------------------------------------------------

HARMONIC = "harmonic"
BOOST = "boost"
CLASH = "clash"
UNKNOWN = "unknown"

ICONS = {HARMONIC: "✅", BOOST: "⚠️", CLASH: "❌", UNKNOWN: "❔"}


def _step(a: int, b: int) -> int:
    """Clockwise distance on the wheel from a to b (0..11)."""
    return (b - a) % 12


@dataclass(frozen=True)
class KeyTransition:
    kind: str
    note: str

    @property
    def icon(self) -> str:
        return ICONS[self.kind]


def key_transition(a: Camelot | None, b: Camelot | None) -> KeyTransition:
    if a is None or b is None:
        return KeyTransition(UNKNOWN, "key unknown")
    if a == b:
        return KeyTransition(HARMONIC, "same key")
    if a.letter == b.letter:
        step = _step(a.number, b.number)
        if step == 1:
            return KeyTransition(HARMONIC, "+1 (up a fifth)")
        if step == 11:
            return KeyTransition(HARMONIC, "-1 (down a fifth)")
        if step == 2:
            return KeyTransition(BOOST, "+2 energy boost")
        if step == 7:
            return KeyTransition(BOOST, "+7 energy boost (semitone up)")
        return KeyTransition(CLASH, f"{a}→{b} key clash")
    if a.number == b.number:
        return KeyTransition(HARMONIC, "relative major/minor")
    return KeyTransition(CLASH, f"{a}→{b} key clash")


def bpm_change(a: float | None, b: float | None) -> tuple[float | None, float]:
    """Return (pct change, multiplier) considering half/double time.

    pct is the smallest absolute % difference between b and a*{1, 2, 0.5}.
    The multiplier says which relation was used (1.0 = straight).
    """
    if not a or not b:
        return None, 1.0
    best = (abs(b - a) / a * 100, 1.0)
    for mult in (2.0, 0.5):
        pct = abs(b - a * mult) / (a * mult) * 100
        # half/double only wins if it is clearly better
        if pct + 1.0 < best[0]:
            best = (pct, mult)
    return round(best[0], 2), best[1]


MAX_BPM_PCT = 6.0

# cost weights for the ordering search
COST = {HARMONIC: 0.0, BOOST: 2.0, CLASH: 10.0, UNKNOWN: 5.0}


def transition_cost(a_key: Camelot | None, a_bpm: float | None,
                    b_key: Camelot | None, b_bpm: float | None,
                    max_pct: float = MAX_BPM_PCT) -> float:
    cost = COST[key_transition(a_key, b_key).kind]
    pct, mult = bpm_change(a_bpm, b_bpm)
    if pct is None:
        cost += 2.0
    else:
        if mult != 1.0:
            cost += 1.5  # half/double-time works, but it's not a straight blend
        if pct <= max_pct:
            cost += pct * 0.15  # mild preference for smaller jumps
        else:
            cost += 4.0 + (pct - max_pct) * 0.5
    return cost


def describe_transition(a_key, a_bpm, b_key, b_bpm, max_pct: float = MAX_BPM_PCT) -> tuple[str, str]:
    """Return (icon, human note) for a transition a -> b."""
    kt = key_transition(a_key, b_key)
    pct, mult = bpm_change(a_bpm, b_bpm)
    parts = [kt.note]
    icon = kt.icon
    if pct is None:
        parts.append("BPM unknown")
    else:
        sign = "+" if (b_bpm or 0) >= (a_bpm or 0) * mult else "-"
        bpm_txt = f"{sign}{pct:.1f}% BPM"
        if mult == 2.0:
            bpm_txt += " (double-time)"
        elif mult == 0.5:
            bpm_txt += " (half-time)"
        if pct > max_pct:
            bpm_txt += " — big tempo jump"
            if kt.kind == HARMONIC:
                icon = ICONS[BOOST]
        parts.append(bpm_txt)
    return icon, "; ".join(parts)
