"""Write title/artist/key/BPM tags that rekordbox and other DJ apps read."""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("tags")


def write_tags(path: Path, *, artist: str, title: str, mix: str = "", key: str = "",
               bpm: float | None = None, comment: str = "", album: str = "") -> None:
    full_title = f"{title} ({mix})" if mix else title
    ext = path.suffix.lower()
    try:
        if ext in (".wav", ".aif", ".aiff", ".mp3"):
            _write_id3(path, ext, artist, full_title, key, bpm, comment, album)
        elif ext == ".flac":
            from mutagen.flac import FLAC
            f = FLAC(path)
            f["artist"], f["title"] = artist, full_title
            if album:
                f["album"] = album
            if key:
                f["initialkey"] = key
            if bpm:
                f["bpm"] = f"{bpm:.0f}"
            if comment:
                f["comment"] = comment
            f.save()
        elif ext in (".m4a", ".mp4", ".aac", ".alac"):
            from mutagen.mp4 import MP4, MP4FreeForm
            f = MP4(path)
            f["\xa9ART"], f["\xa9nam"] = [artist], [full_title]
            if album:
                f["\xa9alb"] = [album]
            if bpm:
                f["tmpo"] = [int(round(bpm))]
            if key:
                f["----:com.apple.iTunes:initialkey"] = [MP4FreeForm(key.encode())]
            if comment:
                f["\xa9cmt"] = [comment]
            f.save()
        else:
            log.warning("don't know how to tag %s", path.name)
    except Exception as exc:
        log.warning("tagging %s failed: %s", path.name, exc)


def _write_id3(path: Path, ext: str, artist, title, key, bpm, comment, album) -> None:
    from mutagen.id3 import COMM, ID3, TALB, TBPM, TIT2, TKEY, TPE1

    if ext == ".wav":
        from mutagen.wave import WAVE as Container
    elif ext in (".aif", ".aiff"):
        from mutagen.aiff import AIFF as Container
    else:
        Container = None

    if Container is not None:
        f = Container(path)
        if f.tags is None:
            f.add_tags()
        tags = f.tags
    else:
        try:
            tags = ID3(path)
        except Exception:
            tags = ID3()
    tags.setall("TPE1", [TPE1(encoding=3, text=artist)])
    tags.setall("TIT2", [TIT2(encoding=3, text=title)])
    if album:
        tags.setall("TALB", [TALB(encoding=3, text=album)])
    if key:
        tags.setall("TKEY", [TKEY(encoding=3, text=key)])
    if bpm:
        tags.setall("TBPM", [TBPM(encoding=3, text=f"{bpm:.0f}")])
    if comment:
        tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="", text=comment)])
    if Container is not None:
        f.save()
    else:
        tags.save(path)
