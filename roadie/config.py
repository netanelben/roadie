"""Paths and environment settings shared by all stages."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:  # optional: load .env if python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Paths:
    root: Path = ROOT

    @property
    def screenshots(self) -> Path:
        return self.root / "input" / "screenshots"

    @property
    def purchased(self) -> Path:
        return self.root / "input" / "purchased"

    @property
    def output(self) -> Path:
        return self.root / "output"

    @property
    def tracks_csv(self) -> Path:
        return self.output / "tracks.csv"

    @property
    def setlist_csv(self) -> Path:
        return self.output / "setlist.csv"

    @property
    def setlist_md(self) -> Path:
        return self.output / "setlist.md"

    @property
    def buylist_html(self) -> Path:
        return self.output / "buylist.html"

    @property
    def downloads(self) -> Path:
        return self.output / "downloads"

    @property
    def covers(self) -> Path:
        return self.output / "covers"

    @property
    def set_dir(self) -> Path:
        return self.output / "set"

    @property
    def manifest_csv(self) -> Path:
        return self.output / "set_manifest.csv"

    @property
    def rekordbox_xml(self) -> Path:
        return self.output / "rekordbox.xml"

    @property
    def cache(self) -> Path:
        return self.output / ".cache"

    def ensure(self) -> None:
        for p in (self.screenshots, self.purchased, self.output, self.downloads,
                  self.covers, self.set_dir, self.cache):
            p.mkdir(parents=True, exist_ok=True)


PATHS = Paths(Path(env("DJ_ROOT")) if env("DJ_ROOT") else ROOT)


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # quiet chatty libraries
    for noisy in ("numba", "httpx", "urllib3", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
