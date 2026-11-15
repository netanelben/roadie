import pytest

from roadie.camelot import (BOOST, CLASH, HARMONIC, UNKNOWN, Camelot, bpm_change,
                            describe_transition, key_transition, parse_key, transition_cost)


@pytest.mark.parametrize("text,code", [
    ("Am", "8A"), ("A minor", "8A"), ("Amin", "8A"), ("C", "8B"), ("C major", "8B"),
    ("C#m", "12A"), ("Dbm", "12A"), ("F", "7B"), ("F#", "2B"), ("Gb", "2B"),
    ("Abm", "1A"), ("G#m", "1A"), ("B", "1B"), ("E", "12B"), ("Ebm", "2A"),
    ("8A", "8A"), ("12b", "12B"), ("01A", "1A"), ("1m", "8A"), ("1d", "8B"),
])
def test_parse_key(text, code):
    assert str(parse_key(text)) == code


@pytest.mark.parametrize("text", ["", None, "?", "H", "13A", "xyz"])
def test_parse_key_rejects(text):
    assert parse_key(text) is None


def test_display_is_musical():
    assert parse_key("12A").musical == "C#m"
    assert parse_key("7B").musical == "F"
    assert parse_key("Dbm").musical == "C#m"


@pytest.mark.parametrize("a,b,kind", [
    ("8A", "8A", HARMONIC),   # same key
    ("8A", "9A", HARMONIC),   # +1
    ("8A", "7A", HARMONIC),   # -1
    ("12A", "1A", HARMONIC),  # wraps around the wheel
    ("1B", "12B", HARMONIC),
    ("8A", "8B", HARMONIC),   # relative major
    ("8B", "8A", HARMONIC),   # relative minor
    ("8A", "10A", BOOST),     # +2
    ("8A", "3A", BOOST),      # +7 (semitone up)
    ("8A", "6A", CLASH),      # -2 is not a boost
    ("8A", "2A", CLASH),
    ("8A", "9B", CLASH),      # diagonal
])
def test_key_transition(a, b, kind):
    assert key_transition(parse_key(a), parse_key(b)).kind == kind


def test_unknown_key():
    assert key_transition(None, Camelot(8, "A")).kind == UNKNOWN


def test_bpm_change_straight_and_double():
    assert bpm_change(124, 124)[0] == 0
    pct, mult = bpm_change(124, 130)
    assert mult == 1.0 and round(pct, 1) == 4.8
    pct, mult = bpm_change(87, 174)
    assert mult == 2.0 and pct == 0
    assert bpm_change(None, 120) == (None, 1.0)


def test_cost_prefers_harmonic_and_close_bpm():
    am, em, fsm = parse_key("Am"), parse_key("Em"), parse_key("F#m")
    good = transition_cost(am, 124, em, 125)
    big_jump = transition_cost(am, 124, em, 140)
    clash = transition_cost(am, 124, fsm, 125)
    assert good < big_jump < clash or good < clash < big_jump
    assert good < 1


def test_describe_flags_big_tempo_jump():
    icon, note = describe_transition(parse_key("Am"), 120, parse_key("Am"), 135)
    assert icon == "⚠️" and "tempo" in note
    icon, _ = describe_transition(parse_key("Am"), 120, parse_key("Em"), 122)
    assert icon == "✅"
    icon, _ = describe_transition(parse_key("Am"), 120, parse_key("Gm"), 122)  # -2
    assert icon == "❌"
