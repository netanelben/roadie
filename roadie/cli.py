"""Command line: one sub-command per stage, plus `run` for stages 1–4."""

from __future__ import annotations

import argparse
import logging
import sys

from .config import setup_logging

log = logging.getLogger("dj")


def _add_extract(p):
    p.add_argument("--engine", choices=["auto", "tesseract", "claude"], default="auto",
                   help="OCR engine. auto = Claude vision if ANTHROPIC_API_KEY is set, else tesseract")
    p.add_argument("--fresh", action="store_true",
                   help="rebuild tracks.csv from scratch (default: merge, keeping your edits)")
    p.add_argument("--yes", "-y", action="store_true", help="don't ask before paid Claude API calls")
    p.add_argument("--dedupe-threshold", type=int, default=90, help="rapidfuzz score to merge rows")


def _add_download(p):
    p.add_argument("--jobs", "-j", type=int, default=2, help="parallel spotDL downloads")
    p.add_argument("--retry-failed", action="store_true", help="retry tracks that failed before")
    p.add_argument("--analyzer", choices=["auto", "librosa", "essentia"], default="auto")
    p.add_argument("--only", help="only tracks whose 'Artist – Title' contains this text")


def _add_order(p):
    p.add_argument("--start", help='opening track, e.g. "Artist - Title" (fuzzy)')
    p.add_argument("--bpm-min", type=float)
    p.add_argument("--bpm-max", type=float)
    p.add_argument("--max-bpm-jump", type=float, default=6.0, help="%% BPM change still counted as smooth")
    p.add_argument("--depth", type=int, default=3, help="lookahead depth for the search")


def _add_buylist(p):
    p.add_argument("--title", default="Song list", help="page title")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="roadie.py", description=__doc__)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    _add_extract(sub.add_parser("extract", help="1. screenshots -> output/tracks.csv"))
    _add_download(sub.add_parser("download", help="2. spotDL download + key/BPM analysis"))
    _add_order(sub.add_parser("order", help="3. harmonic ordering -> setlist.md/.csv"))
    _add_buylist(sub.add_parser("buylist", help="4. song list / shopping page -> buylist.html"))

    p = sub.add_parser("analyze", help="key/BPM from files in input/purchased/ -> tracks.csv")
    p.add_argument("--delete", action="store_true", help="delete the audio files afterwards")
    p.add_argument("--analyzer", choices=["auto", "librosa", "essentia"], default="auto")

    p = sub.add_parser("import", help="5. purchased WAVs (+ spotDL fallback) -> output/set/")
    p.add_argument("--no-analyze", action="store_true", help="skip key/BPM re-analysis")
    p.add_argument("--no-spectrum", action="store_true", help="skip the lossy-source spectrum check")
    p.add_argument("--no-fallback", action="store_true", help="don't use spotDL files for unbought tracks")
    p.add_argument("--analyzer", choices=["auto", "librosa", "essentia"], default="auto")

    p = sub.add_parser("export", help="6. output/rekordbox.xml")
    p.add_argument("--name", help="playlist name (default: 'DJ Set <date>')")

    p = sub.add_parser("run", help="stages 1-4: extract -> download -> order -> buylist")
    _add_extract(p)
    _add_download(p)
    _add_order(p)
    _add_buylist(p)
    p.add_argument("--skip-download", action="store_true")

    a = ap.parse_args(argv)
    setup_logging(a.verbose)

    try:
        if a.cmd in ("extract", "run"):
            from . import extract
            extract.run(engine=a.engine, fresh=a.fresh, yes=a.yes, threshold=a.dedupe_threshold)
        if a.cmd == "download" or (a.cmd == "run" and not a.skip_download):
            from . import download
            download.run(jobs=a.jobs, retry_failed=a.retry_failed, analyzer=a.analyzer, only=a.only)
        if a.cmd == "analyze":
            from . import analyze
            analyze.run(analyzer=a.analyzer, delete=a.delete)
        if a.cmd in ("order", "run"):
            from . import order
            order.run(start=a.start, bpm_min=a.bpm_min, bpm_max=a.bpm_max, depth=a.depth,
                      max_pct=a.max_bpm_jump)
        if a.cmd in ("buylist", "run"):
            from . import buylist
            buylist.run(title=a.title)
        if a.cmd == "import":
            from . import importer
            importer.run(analyze=not a.no_analyze, analyzer=a.analyzer,
                         spectrum=not a.no_spectrum, fallback=not a.no_fallback)
        if a.cmd == "export":
            from . import export
            export.run(name=a.name)
    except KeyboardInterrupt:
        log.warning("interrupted — progress so far is saved; re-run to resume")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
