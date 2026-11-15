from pathlib import Path

from roadie.export import build_xml, location_uri
from roadie.importer import match_files, set_filename


def test_rekordbox_xml_structure(tmp_path):
    rows = [
        {"position": "1", "artist": "Bicep", "title": "Glue", "mix": "", "key": "Am", "camelot": "8A",
         "bpm": "130.00", "file": "01 - Bicep - Glue [Am 130].wav", "kind": "WAV File",
         "size": "100", "duration": "269", "sample_rate": "44100", "bitrate_kbps": "1411",
         "transition": "▶ opener"},
        {"position": "2", "artist": "A & B", "title": "Ünïcode", "mix": "Dub", "key": "Em",
         "camelot": "9A", "bpm": "128.5", "file": "02 - A & B - Ünïcode (Dub) [Em 128].m4a",
         "kind": "M4A File", "size": "50", "duration": "200", "sample_rate": "44100",
         "bitrate_kbps": "128", "transition": "✅ +1"},
    ]
    root = build_xml(rows, "My Set", tmp_path).getroot()
    tracks = root.find("COLLECTION").findall("TRACK")
    assert root.find("COLLECTION").get("Entries") == "2"
    assert tracks[0].get("Tonality") == "Am" and tracks[0].get("AverageBpm") == "130.00"
    assert tracks[1].get("Location").startswith("file://localhost/")
    assert "%20" in tracks[1].get("Location") and "&" not in tracks[1].get("Location")
    pl = root.find("PLAYLISTS/NODE/NODE")
    assert pl.get("Name") == "My Set" and [t.get("Key") for t in pl] == ["1", "2"]


def test_location_uri_encodes_spaces():
    assert location_uri(Path("/tmp/a b.wav")).endswith("/a%20b.wav")


def test_set_filename():
    assert set_filename(3, "Bicep", "Glue", "Extended Mix", "Am", 130.2, ".WAV") == \
        "03 - Bicep - Glue (Extended Mix) [Am 130].wav"
    assert "/" not in set_filename(1, "AC/DC", "T", "", "", None, ".wav")


def test_match_purchased_files(tmp_path):
    files = [tmp_path / "12345678_Glue_Original_Mix.wav", tmp_path / "Losing It (Extended Mix).wav",
             tmp_path / "random.wav"]
    for f in files:
        f.write_bytes(b"")
    rows = [{"id": "glue", "artist": "Bicep", "title": "Glue", "mix": ""},
            {"id": "losing", "artist": "FISHER", "title": "Losing It", "mix": "Extended Mix"}]
    m = match_files(rows, files)
    assert m["glue"][0].name.startswith("12345678_Glue")
    assert m["losing"][0].name.startswith("Losing It")
