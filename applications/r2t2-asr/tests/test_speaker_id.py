"""speaker_id: candidate parsing, results and speech spans. Runs with numpy only."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "base"))
import speaker_id as sid  # noqa: E402


def vec(*weights):
    v = np.zeros(sid.DIM)
    v[: len(weights)] = weights
    return v / np.linalg.norm(v)


def cand(cid, *vectors, model=sid.MODEL_ID):
    return {"id": cid, "embeddings": [{"model": model, "embedding": sid.encode(v)} for v in vectors]}


def test_matched_takes_the_best_of_a_persons_vectors():
    g = sid.parse_candidates([cand("a", vec(0, 1), vec(1, 0)), cand("b", vec(0, 0, 1))])
    r = sid.identify(vec(1, 0.1), 5.0, g)
    assert r["status"] == "matched" and r["speaker"]["id"] == "a"
    assert [c["id"] for c in r["candidates"]] == ["a", "b"]


@pytest.mark.parametrize("query, seconds, status, reason", [
    (vec(0, 0, 0, 1), 5.0, "unknown", None),
    (vec(0.53, 0, 0, 0.85), 5.0, "uncertain", "borderline_score"),
    (vec(1, 0), 0.6, "uncertain", "too_short"),
    (None, 0.1, "uncertain", "too_short"),
])
def test_statuses_and_candidates_are_always_reported(query, seconds, status, reason):
    g = sid.parse_candidates([cand("a", vec(1, 0))])
    r = sid.identify(query, seconds, g)
    assert (r["status"], r["reason"], r["speaker"]) == (status, reason, None)
    assert bool(r["candidates"]) == (query is not None)


def test_two_equal_candidates_are_a_tie():
    g = sid.parse_candidates([cand("a", vec(1, 0)), cand("b", vec(1, 0.01))])
    assert sid.identify(vec(1, 0), 5.0, g)["reason"] == "close_candidates"


def test_vectors_of_another_model_are_ignored_and_reported():
    stale = cand("old", vec(1, 0), model="redimnet2-b3-v0")
    mixed = cand("a", vec(1, 0))
    mixed["embeddings"].append(stale["embeddings"][0])
    g = sid.parse_candidates([mixed, stale])
    assert g.ids == ["a"] and g.error is None
    assert g.ignored == [{"id": "a", "vectors": 1}, {"id": "old", "vectors": 1}]
    assert sid.parse_candidates([stale]).error == "model_mismatch"


@pytest.mark.parametrize("bad", [
    "x", [{"id": "a"}], [cand("a", vec(1)), cand("a", vec(1))],
    [{"id": "a", "embeddings": [{"model": sid.MODEL_ID, "embedding": "AAAA"}]}],
    [cand("a", *[vec(1)] * 6)],
    [cand(str(i), vec(1)) for i in range(201)],
])
def test_bad_candidates_make_the_result_unavailable_without_raising(bad):
    r = sid.identify(vec(1), 5.0, sid.parse_candidates(bad))
    assert (r["status"], r["reason"]) == ("unavailable", "invalid_candidates")


def test_threshold_rises_with_candidates_and_falls_with_short_speech():
    assert sid.thresholds(3, 4)[0] < sid.thresholds(3, 45)[0] < sid.thresholds(3, 200)[0]
    assert sid.thresholds(1, 4)[0] < sid.thresholds(6, 4)[0]
    assert all(m > p for m, p in (sid.thresholds(s, n) for s in (0.3, 2, 100) for n in (1, 10, 200)))


def test_solo_spans_and_speech_intersection():
    turns = [(0.0, 5.0, 0), (4.0, 6.0, 1), (8.0, 9.0, 0)]
    assert sid.solo_spans(turns) == {0: [(0.0, 4.0), (8.0, 9.0)], 1: [(5.0, 6.0)]}
    assert sid.intersect([(0.0, 4.0), (8.0, 9.0)], [(1.0, 2.0), (3.0, 8.5)]) == [(1.0, 2.0), (3.0, 4.0), (8.0, 8.5)]
