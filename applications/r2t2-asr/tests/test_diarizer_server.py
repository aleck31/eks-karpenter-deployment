"""Diarizer sidecar logic that needs no model. Runs with numpy, soundfile, fastapi, pydantic."""

import asyncio
import importlib.util
import threading
from pathlib import Path

import numpy as np
import pytest

SERVER = Path(__file__).resolve().parents[1] / "base" / "diarizer-server.py"


@pytest.fixture(scope="module")
def ds():
    spec = importlib.util.spec_from_file_location("diarizer_server", SERVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_cap_speakers_folds_the_quietest_channel_into_the_likeliest_kept_one(ds):
    p = np.zeros((10, 3), dtype=np.float32)
    p[0:5, 0] = 0.9           # speaker 0: 5 frames
    p[5:9, 1] = 0.9           # speaker 1: 4 frames
    p[9, 2] = 0.8             # speaker 2: 1 frame, closer to speaker 1 there
    p[9, 1] = 0.3
    out = ds.cap_speakers(p, 2)
    assert (out[:, 2] == 0).all()
    assert out[9, 1] == pytest.approx(0.8) and out[9, 0] == 0
    assert np.array_equal(out[:9], p[:9])
    assert ds.cap_speakers(p, 3) is p


def test_solo_windows_skip_overlap_and_short_pieces(ds):
    turns = [(0.0, 7.0, 0), (6.0, 8.0, 1), (10.0, 11.0, 2)]
    # speaker 0 alone 0-6 s -> two 3 s windows; 1 alone 7-8 s and 2's 1 s turn are too short
    assert ds.solo_windows(turns) == [(((0.0, 3.0),), 0), (((3.0, 6.0),), 0)]


def test_uncovered_speech_is_joined_over_short_pauses(ds):
    spans = [(0.0, 10.6), (10.8, 11.2), (11.4, 12.0), (20.0, 20.6)]  # the last run is under 1 s
    assert ds.uncovered_windows([(0.0, 10.0, 0)], spans) == [(((10.0, 10.6), (10.8, 11.2), (11.4, 12.0)), None)]


def _check(ds, turns, spans, voice_at):
    """The all-channels-used check with a stand-in voiceprint: one axis per voice."""
    windows = ds.solo_windows(turns) + ds.uncovered_windows(turns, spans)
    vectors = np.stack([np.eye(192)[voice_at(pieces[0][0])] for pieces, _ in windows])
    return ds.relabel(turns, windows, ds.window_speakers(windows, vectors))


def test_extra_voices_get_their_own_speaker_and_misplaced_ones_go_back(ds):
    turns = [(0.0, 90.0, 0), (90.0, 120.0, 1)]
    # channel 0 holds a second voice from 54 s; 117-120 s on channel 1 is channel 0's voice;
    # 3 s outside every turn sound like nobody
    out = _check(ds, turns, [(0.0, 123.0)], lambda t: 2 if 54 <= t < 90 else 3 if t >= 120 else 0 if t < 54 or t >= 117 else 1)

    def at(t):
        return {s for b, e, s in out if b <= t < e}

    assert [at(t) for t in (10, 60, 100, 118, 121)] == [{0}, {8}, {1}, {0}, {ds.UNKNOWN}]


def test_fragments_too_short_to_embed_follow_their_channel(ds):
    # From 100 s channel 0 holds another voice, first as 0.3 s turns, one of them over channel 1's.
    turns = [(0.0, 60.0, 0), (60.0, 90.0, 1), (100.0, 100.3, 0), (100.5, 101.0, 1), (100.6, 100.9, 0),
             (101.2, 141.2, 0), (200.0, 203.0, 0), (203.5, 203.8, 0), (300.0, 300.3, 0)]
    out = _check(ds, turns, [(0.0, 90.0), (100.0, 141.2), (200.0, 203.0)],
                 lambda t: 0 if t < 60 else 1 if t < 90 else 3 if t >= 200 else 2)

    def at(t):
        return {s for b, e, s in out if b <= t < e}

    # the voice at 200 s matches nobody, and the fragment beside it does not inherit that
    assert [at(t) for t in (100.1, 100.7, 120, 201, 203.6, 300.1)] == [{8}, {8, 1}, {8}, {ds.UNKNOWN}, {0}, {0}]


def test_the_check_leaves_consistent_channels_alone(ds):
    turns = [(0.0, 90.0, 0), (90.0, 120.0, 1)]
    assert _check(ds, turns, [(0.0, 120.0)], lambda t: int(t >= 90)) == turns


def test_live_embedding_does_not_wait_behind_a_batch(ds, tmp_path, monkeypatch):
    # A file's voiceprints and a live utterance's arrive together: the live one must not queue.
    release = threading.Event()

    def slow_for_batch(path, groups):
        if "file" in groups:
            assert release.wait(10)
        return {k: [1.0] for k in groups}

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(ds, "SHARED_DIR", tmp_path.resolve())
    monkeypatch.setattr(ds, "_speaker", object())
    monkeypatch.setattr(ds, "_embed_path", slow_for_batch)

    async def run():
        def req(name, live):
            return ds.embed(ds.EmbedRequest(path=str(wav), groups={name: [(0.0, 1.0)]}, live=live))

        batch = asyncio.ensure_future(req("file", False))
        await asyncio.sleep(0.05)
        live = await asyncio.wait_for(req("u", True), 2)
        release.set()
        return live, await batch

    live, batch = asyncio.run(run())
    assert live == {"embeddings": {"u": [1.0]}} and batch == {"embeddings": {"file": [1.0]}}


def test_progress_is_of_the_file_being_diarized(ds, tmp_path, monkeypatch):
    job = {"path": str(tmp_path.resolve() / "a.wav"), "stage": "diarizing", "completed": 3, "total": 9}
    monkeypatch.setattr(ds, "_job", job)
    assert asyncio.run(ds.progress(str(tmp_path / "a.wav"))) == {"stage": "diarizing", "completed": 3, "total": 9}
    assert asyncio.run(ds.progress(str(tmp_path / "b.wav"))) == {"stage": "queued"}
    monkeypatch.setattr(ds, "_job", {"stage": "diarizing", "completed": 0, "total": 1})  # idle after the warm-up
    assert asyncio.run(ds.progress(str(tmp_path / "b.wav"))) == {"stage": "preparing"}
