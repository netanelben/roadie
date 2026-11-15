import random

from roadie.camelot import CLASH, key_transition
from roadie.models import Track
from roadie.order import best_order, cost_matrix, find_start, path_cost


def T(name, key, bpm):
    return Track(id=name, artist=name, title=name, key=key, bpm=str(bpm))


def test_orders_a_shuffled_harmonic_chain_without_clashes():
    chain = [T(f"t{i}", f"{(i % 12) + 1}A", 120 + i * 0.5) for i in range(12)]
    shuffled = chain[:]
    random.Random(1).shuffle(shuffled)
    order = best_order(shuffled)
    seq = [shuffled[i] for i in order]
    clashes = sum(key_transition(a.camelot, b.camelot).kind == CLASH for a, b in zip(seq, seq[1:]))
    assert clashes == 0
    assert sorted(order) == list(range(12))  # every track exactly once


def test_start_track_is_respected():
    tracks = [T("a", "8A", 124), T("b", "9A", 125), T("c", "3B", 128), T("d", "8B", 124)]
    idx = find_start(tracks, "c - c")
    order = best_order(tracks, start=idx)
    assert order[0] == idx


def test_search_beats_input_order():
    tracks = [T("a", "8A", 124), T("b", "2A", 124), T("c", "9A", 124), T("d", "3A", 124),
              T("e", "10A", 125), T("f", "4A", 125)]
    c = cost_matrix(tracks)
    assert path_cost(best_order(tracks), c) < path_cost(list(range(len(tracks))), c)


def test_handles_unknown_keys_and_single_track():
    assert best_order([T("solo", "", "")]) == [0]
    tracks = [T("a", "8A", 124), T("b", "", ""), T("c", "9A", 124)]
    assert sorted(best_order(tracks)) == [0, 1, 2]
