#!/usr/bin/env python3
"""roadie: Spotify screenshots -> harmonic DJ set -> rekordbox.  See README.md."""

import sys

if sys.version_info < (3, 11):
    sys.exit("Python 3.11+ is required (try: .venv/bin/python roadie.py ...)")

from roadie.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
