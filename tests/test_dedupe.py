from roadie.extract import OcrLine, find_now_playing_anchor, group_words, is_noise, rows_from_lines
from roadie.normalize import build_track, clean_artist, dedupe, split_title


def test_split_feat_and_mix():
    assert split_title("Strobe (Club Edit)") == ("Strobe", "Club Edit", "")
    assert split_title("Losing It - Extended Mix") == ("Losing It", "Extended Mix", "")
    assert split_title("Cola (feat. Elderbrook) - Robin Schulz Remix") == \
        ("Cola", "Robin Schulz Remix", "Elderbrook")
    assert split_title("Midnight City") == ("Midnight City", "", "")
    assert split_title("Song ft. Someone") == ("Song", "", "Someone")


def test_ocr_fixes():
    assert split_title("Opus - Orlginal Mlx")[1] == "Original Mix"
    assert clean_artist("E  Fisher") == "Fisher"
    assert clean_artist("⬇ Bicep") == "Bicep"
    assert clean_artist("Song • Bicep") == "Bicep"


def test_dedupe_overlapping_screenshots():
    rows = [
        build_track("Glue", "Bicep", 0.95, "s1.png"),
        build_track("Losing It", "FISHER", 0.92, "s1.png"),
        build_track("Losing It", "FlSHER", 0.80, "s2.png"),   # OCR l/I confusion
        build_track("Glue", "Bicep", 0.97, "s2.png"),
        build_track("Opus", "Eric Prydz", 0.90, "s2.png"),
    ]
    out = dedupe(rows)
    assert [t.title for t in out] == ["Glue", "Losing It", "Opus"]
    glue = out[0]
    assert glue.sources == "s1.png;s2.png"
    assert glue.confidence == 0.97


def test_dedupe_truncated_title():
    rows = [build_track("Cola (feat. Elderbrook) - Rob…", "CamelPhat", 0.9, "a.png"),
            build_track("Cola (feat. Elderbrook) - Robin Schulz Remix", "CamelPhat", 0.9, "b.png")]
    out = dedupe(rows)
    assert len(out) == 1
    assert out[0].mix == "Robin Schulz Remix"


def test_different_mixes_are_kept_apart():
    rows = [build_track("Strobe - Radio Edit", "deadmau5", 0.9, "a.png"),
            build_track("Strobe - Extended Mix", "deadmau5", 0.9, "a.png")]
    assert len(dedupe(rows)) == 2


def test_noise_filter():
    for t in ["Shuffle", "3:45", "9:41", "120 songs, 7 hr 3 min", "Liked Songs", "87%", "E"]:
        assert is_noise(t), t
    for t in ["Losing It", "Bicep", "Strobe (Club Edit)"]:
        assert not is_noise(t), t


def test_rows_from_lines_pairs_title_and_artist():
    W, H = 1170, 2532
    L = lambda text, y, h=40, x=230, conf=0.9: OcrLine(text, conf, x, y, 400, h)
    lines = [
        L("9:41", 40, x=60),                 # status bar
        L("Liked Songs", 300, h=60, x=60),   # header
        L("Shuffle", 420, x=60),
        L("Glue", 600), L("Bicep", 650, h=32),
        L("3:45", 610, x=1000),              # duration (noise)
        L("Losing It", 760), L("E FISHER", 810, h=32),
        L("Now Playing Thing", 2250), L("Some Artist", 2300, h=32),  # now-playing bar
    ]
    rows = rows_from_lines(lines, W, H)
    assert [(r.title, r.artist) for r in rows] == [("Glue", "Bicep"), ("Losing It", "E FISHER")]


def _w(text, left, top, width, height):
    return {"text": text, "conf": 95, "left": left, "top": top, "width": width, "height": height}


def test_group_words_keeps_descender_words_on_one_line():
    # real tesseract boxes: "Losing" is taller (descender) so its centre sits below "It"
    words = [_w("Losing", 203, 523, 129, 44), _w("It", 352, 523, 20, 33),
             _w("FISHER", 203, 584, 127, 27)]
    texts = [ln.text for ln in group_words(words)]
    assert texts == ["Losing It", "FISHER"]


def test_group_words_splits_far_apart_words():
    words = [_w("Home", 63, 2302, 91, 27), _w("Library", 900, 2302, 106, 34)]
    assert sorted(ln.text for ln in group_words(words)) == ["Home", "Library"]


def test_header_bigger_than_titles_is_dropped():
    lines = [OcrLine("House Bangers", .95, 65, 263, 475, 67)]
    y = 520
    for t, a in [("Glue", "Bicep"), ("Innerbloom", "RUFUS DU SOL"), ("Cola", "CamelPhat")]:
        lines += [OcrLine(t, .95, 200, y, 200, 36), OcrLine(a, .95, 200, y + 62, 150, 28)]
        y += 190
    rows = rows_from_lines(lines, 1170, 2532)
    assert [r.title for r in rows] == ["Glue", "Innerbloom", "Cola"]


def test_now_playing_detected_from_time_labels():
    lines = [OcrLine("Playing recommended tracks", .96, 219, 121, 300, 22),
             OcrLine("Planetary Deadlock", .95, 47, 1040, 372, 39),
             OcrLine("Beanfield", .9, 47, 1091, 116, 20),
             OcrLine("3:42", .95, 46, 1191, 40, 15), OcrLine("-1:57", .9, 641, 1191, 50, 15)]
    assert find_now_playing_anchor(lines, 738, 1600) == 1191


def test_now_playing_single_remaining_label():
    lines = [OcrLine("Mango di Bango", .9, 47, 1066, 300, 40), OcrLine("-2:33", .9, 641, 1217, 49, 15)]
    assert find_now_playing_anchor(lines, 738, 1600) == 1217


def test_list_view_is_not_now_playing():
    lines = [OcrLine("Glue", .9, 200, 520, 100, 36), OcrLine("Bicep", .9, 200, 582, 90, 28),
             OcrLine("4:29", .9, 1000, 540, 60, 28)]  # durations sit at the right only
    assert find_now_playing_anchor(lines, 1170, 2532) is None


def test_truncated_artist_is_flagged():
    t = build_track("A Special Morning", "Ralph Myerz And The Jack Herren Ban…", 0.95, "x.png")
    assert t.artist == "Ralph Myerz And The Jack Herren Ban"
    assert t.confidence == 0.7 and "truncated" in t.notes
