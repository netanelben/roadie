"""Stage 3 — order tracks into a harmonic set (Camelot + BPM) and write setlist.md/.csv."""

from __future__ import annotations

import logging
from dataclasses import asdict

from rapidfuzz import fuzz, process, utils

from .camelot import MAX_BPM_PCT, describe_transition, transition_cost
from .config import PATHS
from .models import TRACK_FIELDS, Track, read_tracks, write_rows

log = logging.getLogger("order")

SETLIST_FIELDS = ["position", "transition_icon", "transition", "camelot"] + TRACK_FIELDS


def cost_matrix(tracks: list[Track], max_pct: float = MAX_BPM_PCT) -> list[list[float]]:
    keys = [t.camelot for t in tracks]
    bpms = [t.bpm_value for t in tracks]
    n = len(tracks)
    return [[0.0 if i == j else transition_cost(keys[i], bpms[i], keys[j], bpms[j], max_pct)
             for j in range(n)] for i in range(n)]


def path_cost(path: list[int], c: list[list[float]]) -> float:
    return sum(c[a][b] for a, b in zip(path, path[1:]))


class _Nearest:
    """Per-node neighbour lists sorted by cost, so top-k lookups skip a full sort."""

    def __init__(self, c):
        self.c = c
        self.order = [sorted(range(len(c)), key=lambda j, i=i: c[i][j]) for i in range(len(c))]

    def top(self, cur: int, remaining: set[int], k: int) -> list[int]:
        out = []
        for j in self.order[cur]:
            if j in remaining:
                out.append(j)
                if len(out) == k:
                    break
        return out


def _lookahead(cur: int, remaining: set[int], c, depth: int, branch: int, nn: "_Nearest") -> float:
    if depth == 0 or not remaining:
        return 0.0
    cands = nn.top(cur, remaining, branch)
    best = float("inf")
    for j in cands:
        remaining.discard(j)
        v = c[cur][j] + _lookahead(j, remaining, c, depth - 1, branch, nn)
        remaining.add(j)
        best = min(best, v)
    return best


def greedy_lookahead(start: int, c, depth: int = 3, branch: int = 6,
                     nn: "_Nearest | None" = None) -> list[int]:
    n = len(c)
    nn = nn or _Nearest(c)
    path = [start]
    remaining = set(range(n)) - {start}
    while remaining:
        cur = path[-1]
        cands = nn.top(cur, remaining, branch * 2)
        best_j, best_v = None, float("inf")
        for j in cands:
            remaining.discard(j)
            v = c[cur][j] + _lookahead(j, remaining, c, depth - 1, branch, nn)
            remaining.add(j)
            if v < best_v - 1e-9:
                best_j, best_v = j, v
        path.append(best_j)
        remaining.discard(best_j)
    return path


def improve(path: list[int], c, fixed_start: bool = True, max_rounds: int = 50) -> list[int]:
    """Or-opt: move single tracks to a better slot while total cost drops."""
    path = list(path)
    n = len(path)
    first = 1 if fixed_start else 0
    for _ in range(max_rounds):
        improved = False
        for i in range(first, n):
            node = path[i]
            prev_ = path[i - 1] if i > 0 else None
            next_ = path[i + 1] if i + 1 < n else None
            removed = (c[prev_][node] if prev_ is not None else 0) + \
                      (c[node][next_] if next_ is not None else 0) - \
                      (c[prev_][next_] if prev_ is not None and next_ is not None else 0)
            rest = path[:i] + path[i + 1:]
            best_gain, best_k = 1e-9, None
            for k in range(first, len(rest) + 1):
                if k == i:
                    continue
                a = rest[k - 1] if k > 0 else None
                b = rest[k] if k < len(rest) else None
                added = (c[a][node] if a is not None else 0) + \
                        (c[node][b] if b is not None else 0) - \
                        (c[a][b] if a is not None and b is not None else 0)
                gain = removed - added
                if gain > best_gain:
                    best_gain, best_k = gain, k
            if best_k is not None:
                rest.insert(best_k, node)
                path = rest
                improved = True
        if not improved:
            break
    return path


def find_start(tracks: list[Track], query: str) -> int:
    labels = [f"{t.artist} - {t.title} {t.mix}".strip() for t in tracks]
    match = process.extractOne(query, labels, scorer=fuzz.token_set_ratio,
                               processor=utils.default_process)
    if not match or match[1] < 70:
        raise SystemExit(f"--start {query!r} didn't match any track (best: {match[0] if match else '-'})")
    return match[2]


def best_order(tracks: list[Track], start: int | None = None, depth: int = 3,
               max_pct: float = MAX_BPM_PCT) -> list[int]:
    if not tracks:
        return []
    c = cost_matrix(tracks, max_pct)
    nn = _Nearest(c)
    if start is not None:
        return improve(greedy_lookahead(start, c, depth, nn=nn), c, fixed_start=True)
    # try every opener with a cheaper search, keep the best, then refine it
    best_path, best_cost = None, float("inf")
    quick_depth = 2 if len(tracks) > 40 else depth
    for s in range(len(tracks)):
        p = greedy_lookahead(s, c, quick_depth, branch=4, nn=nn)
        v = path_cost(p, c)
        if v < best_cost:
            best_path, best_cost = p, v
    p = greedy_lookahead(best_path[0], c, depth, nn=nn)
    if path_cost(p, c) > best_cost:
        p = best_path
    return improve(p, c, fixed_start=False)


def run(start: str | None = None, bpm_min: float | None = None, bpm_max: float | None = None,
        depth: int = 3, max_pct: float = MAX_BPM_PCT) -> list[dict]:
    PATHS.ensure()
    tracks = read_tracks(PATHS.tracks_csv)
    if not tracks:
        raise SystemExit(f"no tracks in {PATHS.tracks_csv} — run `extract` first")
    before = len(tracks)
    if bpm_min is not None:
        tracks = [t for t in tracks if t.bpm_value is None or t.bpm_value >= bpm_min]
    if bpm_max is not None:
        tracks = [t for t in tracks if t.bpm_value is None or t.bpm_value <= bpm_max]
    if len(tracks) != before:
        log.info("BPM filter kept %d of %d tracks", len(tracks), before)
    unknown = [t for t in tracks if not t.camelot or not t.bpm_value]
    if unknown:
        log.warning("%d track(s) have no key/BPM yet (run `download`, or type them into tracks.csv):",
                    len(unknown))
        for t in unknown[:15]:
            log.warning("   %s", t.display)

    start_idx = find_start(tracks, start) if start else None
    order = best_order(tracks, start_idx, depth, max_pct)
    ordered = [tracks[i] for i in order]

    rows: list[dict] = []
    counts = {"✅": 0, "⚠️": 0, "❌": 0, "❔": 0}
    for pos, t in enumerate(ordered, 1):
        if pos == 1:
            icon, note = "▶", "opener"
        else:
            p = ordered[pos - 2]
            icon, note = describe_transition(p.camelot, p.bpm_value, t.camelot, t.bpm_value, max_pct)
            counts[icon] = counts.get(icon, 0) + 1
        row = asdict(t)
        row["confidence"] = f"{t.confidence:.2f}"
        row.update(position=pos, transition_icon=icon, transition=note,
                   camelot=str(t.camelot) if t.camelot else "")
        rows.append(row)

    write_rows(PATHS.setlist_csv, rows, SETLIST_FIELDS)
    _write_md(rows, counts)
    log.info("set of %d: %d ✅ harmonic, %d ⚠️ boost/tempo, %d ❌ clash, %d ❔ unknown",
             len(rows), counts["✅"], counts["⚠️"], counts["❌"], counts["❔"])
    log.info("wrote %s and %s", PATHS.setlist_md, PATHS.setlist_csv)
    return rows


def _md_escape(s: str) -> str:
    return str(s).replace("|", "\\|")


def _write_md(rows: list[dict], counts: dict) -> None:
    lines = [
        "# DJ set", "",
        f"{len(rows)} tracks — {counts['✅']} ✅ harmonic · {counts['⚠️']} ⚠️ energy boost / tempo jump · "
        f"{counts['❌']} ❌ clash · {counts['❔']} ❔ unknown", "",
        "| # | Artist – Title (Mix) | Key | BPM | Transition |",
        "|---:|---|---|---:|---|",
    ]
    for r in rows:
        name = f"{r['artist']} – {r['title']}" + (f" ({r['mix']})" if r["mix"] else "")
        key = f"{r['key']} ({r['camelot']})" if r["key"] else "?"
        lines.append(f"| {r['position']} | {_md_escape(name)} | {key} | {r['bpm'] or '?'} | "
                     f"{r['transition_icon']} {_md_escape(r['transition'])} |")
    lines += ["", "✅ same key, ±1 on the wheel, or relative major/minor (BPM within 6%) · "
              "⚠️ +2 / +7 energy boost, or a tempo jump over 6% · ❌ key clash", ""]
    PATHS.setlist_md.write_text("\n".join(lines), encoding="utf-8")
