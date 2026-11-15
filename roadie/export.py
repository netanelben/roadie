"""Stage 6 — write output/rekordbox.xml (rekordbox XML collection + one playlist)."""

from __future__ import annotations

import datetime as dt
import logging
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

from .config import PATHS
from .models import read_rows

log = logging.getLogger("export")

IMPORT_HELP = """
How to load it in rekordbox (6 or 7):
  1. rekordbox → Preferences (Settings) → Advanced → Database → "rekordbox xml"
     → Imported Library → Browse… → choose:
       {xml}
  2. Preferences → View → Layout: tick "rekordbox xml" so it shows in the tree.
  3. In the left tree open "rekordbox xml" → Playlists → "{name}".
     (Click the refresh icon next to "rekordbox xml" after re-exporting.)
  4. Drag the playlist into your own "Playlists" folder — that imports the tracks
     into your collection with key + BPM. Then analyse the tracks for beatgrids/waveforms.
"""


def location_uri(path: Path) -> str:
    """rekordbox wants file://localhost/<url-encoded absolute path>."""
    return "file://localhost" + quote(str(path.resolve()), safe="/")


def build_xml(rows: list[dict], name: str, set_dir: Path) -> ET.ElementTree:
    root = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(root, "PRODUCT", Name="rekordbox", Version="6.0.0", Company="AlphaTheta")
    coll = ET.SubElement(root, "COLLECTION", Entries=str(len(rows)))
    today = dt.date.today().isoformat()
    for i, r in enumerate(rows, 1):
        bpm = r.get("bpm") or ""
        attrs = {
            "TrackID": str(i),
            "Name": r["title"],
            "Artist": r["artist"],
            "Mix": r.get("mix", ""),
            "Kind": r.get("kind", ""),
            "Size": str(r.get("size", "")),
            "TotalTime": str(r.get("duration", "")),
            "DateAdded": today,
            "BitRate": str(r.get("bitrate_kbps", "")),
            "SampleRate": str(r.get("sample_rate", "")),
            "AverageBpm": f"{float(bpm):.2f}" if bpm else "0.00",
            "Tonality": r.get("key", ""),
            "Comments": f"#{r['position']} {r.get('camelot', '')} {r.get('transition', '')}".strip(),
            "Location": location_uri(set_dir / r["file"]),
        }
        ET.SubElement(coll, "TRACK", {k: v for k, v in attrs.items() if v != ""})
    pls = ET.SubElement(root, "PLAYLISTS")
    top = ET.SubElement(pls, "NODE", Type="0", Name="ROOT", Count="1")
    node = ET.SubElement(top, "NODE", Name=name, Type="1", KeyType="0", Entries=str(len(rows)))
    for i in range(1, len(rows) + 1):
        ET.SubElement(node, "TRACK", Key=str(i))
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return tree


def run(name: str | None = None) -> Path:
    rows = read_rows(PATHS.manifest_csv)
    if not rows:
        raise SystemExit(f"no {PATHS.manifest_csv.name} — run `import` first")
    rows.sort(key=lambda r: int(r["position"]))
    missing = [r["file"] for r in rows if not (PATHS.set_dir / r["file"]).exists()]
    if missing:
        log.warning("%d file(s) listed in the manifest are missing from %s — re-run `import`",
                    len(missing), PATHS.set_dir)
    name = name or f"DJ Set {dt.date.today().isoformat()}"
    tree = build_xml(rows, name, PATHS.set_dir)
    tree.write(PATHS.rekordbox_xml, encoding="UTF-8", xml_declaration=True)
    log.info("wrote %s — playlist %r with %d tracks", PATHS.rekordbox_xml, name, len(rows))
    print(IMPORT_HELP.format(xml=PATHS.rekordbox_xml.resolve(), name=name))
    return PATHS.rekordbox_xml
