from roadie.download import build_command, match_problem
from roadie.models import Track


def test_match_check_catches_artist_looking_like_title():
    t = Track(artist="The Irresistible Force", title="Bliss", mix="DJ Food remix nex")
    assert match_problem(t, "Bassnectar", "Irresistible Force") == "different title"


def test_match_check_allows_title_cut_off_in_screenshot():
    t = Track(artist="TORCH SONG, William Orbit", title="earl and John - 2022 Ren")
    assert match_problem(t, "TORCH SONG", "Ballad of Pearl and John - 2022 Remaster") == ""


def test_match_check_flags_other_version():
    t = Track(artist="Levitation, Cathy Battistessa", title="lore Than Ever People - Lat")
    assert "different version" in match_problem(t, "Levitation", "More Than Ever People - Original")


def test_match_check_accepts_exact():
    t = Track(artist="St Germain", title="Mary L.")
    assert match_problem(t, "St Germain", "Mary L.") == ""


def test_spotify_url_overrides_search():
    t = Track(id="x", artist="Akasha", title="Crazy Baby",
              spotify_url="https://open.spotify.com/track/0U8izVAeT0g07uHYQcdNQG")
    assert build_command(t)[build_command(t).index("download") + 1] == t.spotify_url
    assert "Akasha - Crazy Baby" in build_command(Track(id="x", artist="Akasha", title="Crazy Baby"))
