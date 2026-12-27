"""Tests for the R2T2 ASR server's serving layer.

The R2T2 model and FireRed VAD are replaced by deterministic fakes: these tests
cover segmentation, the event protocol, batching and failure handling, not
recognition quality (that is measured on FLEURS, see deployment-guide.md).

Run inside the image (dependency versions then match production):
    docker run --rm -v $PWD/applications/r2t2-asr:/src -w /src --entrypoint bash <image> \
        -c "pip install -q pytest==8.4.2 && python3 -m pytest tests -q"
or locally:
    uv run -p 3.12 --with fastapi --with httpx --with python-multipart --with numpy \
        --with soundfile --with zhconv==1.4.3 --with pytest pytest applications/r2t2-asr/tests -q
"""

import asyncio
import base64
import importlib.util
import io
import json
import re
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

SERVER = Path(__file__).resolve().parents[1] / "base" / "asr-server.py"
sys.path.insert(0, str(SERVER.parent))  # speaker_id, as uvicorn --app-dir /app has it
SR = 16000
SCRIPT = "今天天气不错我们去公园散步吧"


# --- fakes ---

class FakeState:
    def __init__(self, language):
        self.language = language or ""
        self.chunk_size_sec = 0.16
        self.chunk_size_samples = 2560
        self.text = ""
        self.buffered = 0
        self.buffered_loud = False


class FakeEngine:
    """Each chunk containing sound adds one character; the last one stays unfixed.

    Characters are counted per stream, so concurrent segments each read SCRIPT
    from the start regardless of how threads interleave.
    """

    def __init__(self):
        self.steps = 0

    def new_state(self, language, chunk_s, context=""):
        self.last_context = context
        return FakeState(language)

    def step(self, pcm, state, max_new_tokens):
        self.steps += 1
        if len(pcm) < state.chunk_size_samples:  # R2T2 buffers partial chunks
            state.buffered += len(pcm)
            state.buffered_loud = state.buffered_loud or bool(np.abs(pcm).max() > 0)
            return ""
        if np.abs(pcm).max() > 0:
            state.text += SCRIPT[len(state.text) % len(SCRIPT)]
        return state.text[:-1]

    def finish(self, state, max_new_tokens):
        # Like R2T2, finish() decodes audio still buffered in a partial chunk.
        if state.buffered_loud:
            state.text += SCRIPT[len(state.text) % len(SCRIPT)]
        state.buffered, state.buffered_loud = 0, False
        return state.text

    @staticmethod
    def language(state):
        return "chinese" if state.text else None


class _R:
    def __init__(self, start=False, end=False, frame=1, speech=False):
        self.is_speech_start, self.is_speech_end = start, end
        self.speech_start_frame = self.speech_end_frame = frame
        self.is_speech, self.raw_prob = speech, 1.0 if speech else 0.0


class FrameVadStream:
    """FireRed-like: one result per 25 ms frame every 10 ms of what it is given, the speech
    decision LAG frames late as FireRed's smoothing makes it, an end reported min_silence
    frames into a silence."""

    LAG = 3

    def __init__(self, min_silence_frame=20):
        self.min_silence, self.frame, self.silent, self.in_speech = min_silence_frame, 0, 0, False
        self.loud = [False] * self.LAG

    def detect_chunk(self, pcm_int16):
        out = []
        for k in range(0 if len(pcm_int16) < 400 else 1 + (len(pcm_int16) - 400) // 160):
            self.frame += 1
            self.loud.append(bool(np.abs(pcm_int16[k * 160:k * 160 + 160]).max() > 0))
            loud = self.loud.pop(0)
            r = _R(frame=self.frame, speech=loud)
            if loud:
                self.silent = 0
                if not self.in_speech:
                    self.in_speech = True
                    r.is_speech_start, r.speech_start_frame = True, max(1, self.frame - self.LAG)
            elif self.in_speech:
                self.silent += 1
                if self.silent >= self.min_silence:
                    self.in_speech = False
                    r.is_speech_end = True
            out.append(r)
        return out

    def reset(self):
        self.__init__(self.min_silence)


class FakeVad:
    def __init__(self, spans=None):
        self.spans = spans

    def stream(self, **overrides):
        self.overrides = overrides
        return FrameVadStream(overrides.get("min_silence_frame", 1))

    def speech_spans(self, audio):
        if self.spans is not None:
            return self.spans
        return [(0.0, len(audio) / SR)]


def tone(seconds):
    t = np.arange(int(seconds * SR)) / SR
    return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def silence(seconds):
    return np.zeros(int(seconds * SR), dtype=np.float32)


def wav_bytes(audio):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


@pytest.fixture
def server():
    spec = importlib.util.spec_from_file_location("asr_server", SERVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    def fake_load():
        m._engine = FakeEngine()
        m._vad = FakeVad()

    m._load_runtime = fake_load
    return m


def kinds(events):
    return [e.kind for e in events]


# --- Session ---

def test_client_commit_yields_append_only_deltas_and_one_completed(server):
    s = server.Session(FakeEngine(), FakeVad(), None, 160)
    events = s.feed(tone(1.0)) + s.finalize()
    deltas = [e.text for e in events if e.kind == "delta"]
    completed = [e for e in events if e.kind == "completed"]
    assert len(completed) == 1
    assert completed[0].text == "".join(deltas)  # nothing ever rewritten
    assert completed[0].text and SCRIPT.startswith(completed[0].text)
    assert completed[0].language == "chinese"


def test_final_on_empty_segment_still_completes(server):
    s = server.Session(FakeEngine(), FakeVad(), None, 160)
    events = s.finalize()
    assert kinds(events) == ["completed"]
    assert events[0].text == ""


def test_server_vad_closes_segment_at_pause(server):
    s = server.Session(FakeEngine(), FakeVad(), None, 160, server_vad=True)
    events = s.feed(np.concatenate([tone(1.0), silence(0.5), tone(1.0), silence(0.5)]))
    done = [e.text for e in events if e.kind == "completed"]
    assert len(done) == 2
    assert all(done)
    assert kinds(events).count("speech_started") == 2


class FrameVad(FakeVad):
    def stream(self, **overrides):
        self.overrides = overrides
        return FrameVadStream(overrides.get("min_silence_frame", 20))


class LoudCountEngine(FakeEngine):
    """Records how many loud samples each segment was given."""

    def __init__(self):
        super().__init__()
        self.loud = []

    def new_state(self, language, chunk_s, context=""):
        self.loud.append(0)
        return super().new_state(language, chunk_s, context)

    def step(self, pcm, state, max_new_tokens):
        self.loud[-1] += int((np.abs(pcm) > 0).sum())
        return super().step(pcm, state, max_new_tokens)


def test_server_vad_cut_keeps_next_turn_onset(server):
    # The pause is detected 200 ms into the gap, mid-chunk, and the next phrase
    # starts in that same chunk. Its onset must go to the next turn, not be
    # decoded into the closing one and then lost.
    eng = LoudCountEngine()
    s = server.Session(eng, FrameVad(), None, 480, server_vad=True, vad_overrides={"min_silence_frame": 20})
    first, second = tone(0.83), tone(1.2)
    events = s.feed(np.concatenate([first, silence(0.25), second, silence(0.6)]))
    assert kinds(events).count("completed") == 2
    assert eng.loud[0] == int((np.abs(first) > 0).sum())
    assert eng.loud[1] == int((np.abs(second) > 0).sum())


def test_vad_timestamps_are_client_audio_positions_across_commits(server):
    s = server.Session(FakeEngine(), FrameVad(), None, 480, server_vad=True,
                       vad_overrides={"min_silence_frame": 20})
    s.feed(tone(1.0))
    commit = s.finalize()  # its 0.5 s of padding is not client audio
    events = commit + s.feed(np.concatenate([silence(1.0), tone(1.0), silence(1.0)]))
    started = [e.ms for e in events if e.kind == "speech_started"]
    stopped = [e.ms for e in events if e.kind == "speech_stopped"]
    assert len(started) == 1 and abs(started[0] - 2000) <= 10
    # Where speech ended, not where the silence confirmed it. The committed
    # turn's end is reported with the commit, at the client's 1.0 s.
    assert len(stopped) == 2 and all(abs(a - b) <= 10 for a, b in zip(stopped, (1000, 3000)))


def test_short_pause_does_not_end_turn_at_default_silence(server):
    s = server.Session(FakeEngine(), FrameVad(), None, 480, server_vad=True,
                       vad_overrides={"min_silence_frame": server.VAD_SILENCE_MS // 10})
    events = s.feed(np.concatenate([tone(0.6), silence(0.33), tone(1.0), silence(0.4),
                                    tone(0.6), silence(0.3), tone(0.8), silence(1.5)]))
    # Comma pauses stay inside the turn. The VAD's detection lag is taken off the silence, so a
    # pause within ~70 ms of silence_duration_ms may already end it.
    assert kinds(events).count("completed") == 1


def _vad_session(server, silence_ms=500):
    return server.Session(FakeEngine(), FrameVad(), None, 480, server_vad=True,
                          vad_overrides={"min_silence_frame": silence_ms // 10})


def _feed_in(s, audio, append_s=0.1):
    events = []
    for i in range(0, len(audio), int(append_s * SR)):
        events += s.feed(audio[i:i + int(append_s * SR)])
    return events + s.flush()  # the realtime loop flushes when the client pauses


def test_vad_times_do_not_drift_over_a_long_stream(server):
    s = _vad_session(server)
    onsets, parts, t = [], [], 0.0
    for _ in range(60):  # 3 minutes
        parts += [silence(2.0), tone(1.0)]
        onsets.append(t + 2.0)
        t += 3.0
    started = [e.ms for e in _feed_in(s, np.concatenate(parts + [silence(1.0)])) if e.kind == "speech_started"]
    assert len(started) == 60 and abs(started[-1] - onsets[-1] * 1000) <= 10


def test_turn_closes_once_silence_duration_ms_has_arrived(server):
    s = _vad_session(server, 800)
    events = _feed_in(s, np.concatenate([tone(1.0), silence(0.8)]))
    assert kinds(events).count("completed") == 1


def test_long_turn_is_cut_at_a_dip_and_reports_the_cut(server):
    s = _vad_session(server)
    audio = np.concatenate([tone(17.0), silence(0.06), tone(6.0), silence(1.0)])
    events = _feed_in(s, audio)
    k = kinds(events)
    first_stop = k.index("speech_stopped")
    assert k.index("completed") > first_stop
    # The next turn opens after the cut turn completed, at the very position it was cut.
    second_start = [i for i, x in enumerate(k) if x == "speech_started"][1]
    assert second_start > k.index("completed")
    cut_ms = events[first_stop].ms
    assert events[second_start].ms == cut_ms and 17000 <= cut_ms <= 17060


def test_unbroken_turn_is_cut_by_the_hard_limit(server):
    s = _vad_session(server)
    events = _feed_in(s, np.concatenate([tone(25.0), silence(1.0)]))
    stops = [e.ms for e in events if e.kind == "speech_stopped"]
    starts = [e.ms for e in events if e.kind == "speech_started"]
    assert kinds(events).count("completed") == 2
    assert (server.TURN_HARD_S - server.CUT_SEARCH_S) * 1000 <= stops[0] <= server.TURN_HARD_S * 1000
    assert starts[1] == stops[0]


def test_speech_going_on_after_a_commit_starts_the_next_turn_there(server):
    s = _vad_session(server, 800)
    _feed_in(s, tone(12.0))
    s.finalize()
    events = _feed_in(s, np.concatenate([tone(10.0), silence(1.0)]))
    starts = [e.ms for e in events if e.kind == "speech_started"]
    assert starts == [12000]
    # The 20 s limit counts from the commit, not from the committed turn's start.
    assert kinds(events).count("completed") == 1


def test_without_server_vad_turns_are_not_cut_at_dips(server):
    s = server.Session(FakeEngine(), FrameVad(), None, 480, server_vad=False)
    events = _feed_in(s, np.concatenate([tone(16.0), silence(0.06), tone(3.0)]))
    assert kinds(events).count("completed") == 0  # the client commits


def test_finalize_padding_never_adds_a_second_completed(server):
    s = server.Session(FakeEngine(), FakeVad(), None, 160, server_vad=True)
    events = s.feed(tone(0.6)) + s.finalize()  # padding would read as a pause
    assert kinds(events).count("completed") == 1


def test_without_vad_long_segment_is_force_split(server):
    s = server.Session(FakeEngine(), FakeVad(), None, 160,
                       stream_policy=server.SegmentPolicy(100.0, 2.0))
    events = s.feed(tone(5.0))
    assert kinds(events).count("completed") >= 2


def test_stream_cuts_at_first_pause_past_threshold(server):
    # Pauses after 1 s and 2.5 s of audio; threshold 2 s -> only the second cuts.
    p = server.SegmentPolicy(2.0, 30.0)
    s = server.Session(FakeEngine(), FakeVad(), None, 160, stream_policy=p)
    audio = np.concatenate([tone(1.0), silence(0.5), tone(1.0), silence(0.5), tone(1.0)])
    events = s.feed(audio)
    assert kinds(events).count("completed") == 1
    assert len(s.finalize()[-1].text) > 0  # third tone is its own segment


def test_rolling_peak_forgets_loud_past(server):
    peak = server.RecentPeak()
    peak.update(np.full(SR, 0.9, dtype=np.float32))
    assert peak.update(np.full(SR, 0.001, dtype=np.float32)) == pytest.approx(0.9)
    for _ in range(3):
        last = peak.update(np.full(SR, 0.001, dtype=np.float32))
    assert last == pytest.approx(0.001)  # gain can rise for a quiet speaker


def test_clear_drops_segment(server):
    s = server.Session(FakeEngine(), FakeVad(), None, 160)
    s.feed(tone(1.0))
    assert s.clear() == []
    assert s.finalize()[-1].text == ""


def test_partial_tail_is_decoded_by_finish(server):
    eng = FakeEngine()
    s = server.Session(eng, None, None, 480)
    s.feed(tone(0.7))  # one 640 ms first chunk, 60 ms left over
    s.finalize(pad_s=0.0)
    assert eng.steps == 2  # the leftover went to step() before finish()


# --- helpers ---

def test_hallucination_detection(server):
    assert server.detect_hallucination("好的。" * 6)
    assert server.detect_hallucination("Okay. Okay. Okay. Okay. Okay. Okay.")
    assert not server.detect_hallucination("今天天气不错，我们去公园散步吧。")


def test_join_texts(server):
    assert server.join_texts(["你好。", "再见。"]) == "你好。再见。"
    assert server.join_texts(["Hello.", "World."]) == "Hello. World."
    assert server.join_texts(["我用AWS", "部署"]) == "我用AWS部署"
    assert server.join_texts(["", " ok ", ""]) == "ok"


def test_segment_bounds_are_contiguous_and_cut_at_pauses(server):
    p = server.SegmentPolicy(5.0, 10.0)
    spans = [(0.5, 3.0), (3.4, 7.0), (7.4, 12.0), (12.6, 25.0)]  # pauses 3.2, 7.2, 12.3
    bounds = server.segment_bounds(25.0, spans, p)
    secs = [(a / SR, b / SR) for a, b in bounds]
    assert bounds[0][0] == 0 and bounds[-1][1] == 25 * SR
    assert all(b1 == a2 for (_, b1), (a2, _) in zip(bounds, bounds[1:]))  # no audio dropped
    assert secs[0][1] == pytest.approx(7.2)  # 3.2 is under the 5 s threshold
    assert secs[1][1] == pytest.approx(12.3)  # first pause 5 s after the last cut
    assert all(b - a <= 10.0 + 1e-6 for a, b in secs)  # hard cap
    # No pause anywhere: falls back to the clock, still bounded.
    assert [(b - a) / SR for a, b in server.segment_bounds(25.0, [(0.0, 25.0)], p)] == [10.0, 10.0, 5.0]
    # VAD found nothing at all: the audio is still transcribed.
    assert server.segment_bounds(4.0, [], p) == [(0, 4 * SR)]
    # Threshold 0 cuts at every pause.
    assert len(server.segment_bounds(25.0, spans, server.SegmentPolicy(0.0, 30.0))) == 4


def test_window_gain_lifts_quiet_window_next_to_loud_one(server):
    loud = np.full(3 * SR, 0.9, dtype=np.float32)
    quiet = np.full(3 * SR, 10 ** (-55 / 20), dtype=np.float32)
    g = server.window_gains(np.concatenate([loud, quiet]))
    assert g[1] * quiet.max() == pytest.approx(10 ** (server.VAD_TARGET_PEAK_DBFS / 20), rel=1e-3)
    assert g[0] == pytest.approx(1.0)


def test_vad_gain_only_boosts_and_is_capped(server):
    assert server.vad_gain(1.0) == 1.0  # never attenuates
    assert server.vad_gain(0.0) == 1.0
    quiet = 10 ** (-47 / 20)  # FLEURS English that VAD missed
    assert abs(20 * np.log10(quiet * server.vad_gain(quiet)) - server.VAD_TARGET_PEAK_DBFS) < 0.01
    assert server.vad_gain(1e-9) == 10 ** (server.VAD_MAX_GAIN_DB / 20)


def test_to_simplified(server):
    pytest.importorskip("zhconv")
    assert server.to_simplified("執政黨在議會選舉中") == "执政党在议会选举中"


# --- Batcher ---

def test_batcher_merges_concurrent_calls_and_keeps_order(server):
    calls = []

    class LLM:
        def generate(self, prompts, sampling_params=None, use_tqdm=False):
            calls.append(len(prompts))
            time.sleep(0.05)
            return [f"out:{p}" for p in prompts]

    b = server.Batcher(LLM())
    results = [None] * 8

    def w(i):
        results[i] = b.generate([i])

    threads = [threading.Thread(target=w, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [[f"out:{i}"] for i in range(8)]
    assert sum(calls) == 8 and max(calls) > 1


def test_engine_failure_marks_dead_and_fails_health(server):
    class Broken:
        def generate(self, *a, **k):
            raise RuntimeError("EngineCore died")

    b = server.Batcher(Broken())
    with pytest.raises(server.EngineDead):
        b.generate([1])
    with pytest.raises(server.EngineDead):  # later calls fail fast
        b.generate([2])
    server._batcher = b
    with TestClient(server.app) as c:
        assert c.get("/health").status_code == 503
        assert c.get("/ready").status_code == 503
        r = c.post("/v1/audio/transcriptions", files={"file": ("a.wav", wav_bytes(tone(1)), "audio/wav")})
        assert r.status_code == 503 and r.headers["retry-after"] == "30"


# --- HTTP: /v1/audio/transcriptions ---

def _post(c, audio, **data):
    return c.post("/v1/audio/transcriptions", data=data,
                  files={"file": ("a.wav", wav_bytes(audio), "audio/wav")})


def test_http_json_is_openai_shape(server, monkeypatch):
    monkeypatch.setattr(server, "FILE_POLICY", server.SegmentPolicy(1.0, 30.0))
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 1.0), (2.0, 3.0)])
        r = _post(c, np.concatenate([tone(1.0), silence(1.0), tone(1.0)]), language="zh")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"text", "usage"}
    assert body["usage"] == {"type": "duration", "seconds": 3}
    assert body["text"].count(SCRIPT[0]) == 2  # two segments, joined in order


def test_http_verbose_json_srt_vtt_text(server, monkeypatch):
    monkeypatch.setattr(server, "FILE_POLICY", server.SegmentPolicy(1.0, 30.0))
    audio = np.concatenate([tone(1.0), silence(1.0), tone(1.0)])
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 1.0), (2.0, 3.0)])
        v = _post(c, audio, response_format="verbose_json").json()
        srt = _post(c, audio, response_format="srt").text
        vtt = _post(c, audio, response_format="vtt").text
        txt = _post(c, audio, response_format="text")
    assert v["task"] == "transcribe" and v["duration"] == 3.0
    assert [(s["start"], s["end"]) for s in v["segments"]] == [(0.0, 1.5), (1.5, 3.0)]
    assert srt.startswith("1\n00:00:00,000 --> 00:00:01,500\n")
    assert vtt.startswith("WEBVTT\n\n00:00:00.000 --> 00:00:01.500\n")
    assert txt.headers["content-type"].startswith("text/plain") and txt.text == v["text"]


def test_http_stream_sse(server):
    with TestClient(server.app) as c:
        r = _post(c, tone(1.0), stream="true")
    events = [json.loads(l[6:]) for l in r.text.splitlines() if l.startswith("data: ")]
    assert [e["type"] for e in events][-1] == "transcript.text.done"
    assert "".join(e["delta"] for e in events if e["type"] == "transcript.text.delta") == events[-1]["text"]


def test_http_prompt_reaches_model(server):
    with TestClient(server.app) as c:
        _post(c, tone(1.0), prompt="会议纪要")
        assert server._engine.last_context == "会议纪要"


def test_http_errors_are_openai_shape(server):
    with TestClient(server.app) as c:
        bad = c.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"nope", "audio/wav")})
        fmt = _post(c, tone(1.0), response_format="xml")
        server._vad = FakeVad(spans=[])
        missed = _post(c, tone(1.0))
    assert bad.status_code == 400 and set(bad.json()["error"]) == {"message", "type", "param", "code"}
    assert fmt.status_code == 400 and fmt.json()["error"]["param"] == "response_format"
    assert missed.status_code == 200 and missed.json()["text"]  # VAD miss loses nothing


# --- WebSocket: GA transcription session ---

def _append(ws, audio, rate=SR, append_bytes=6400):
    if rate != SR:
        n = int(len(audio) * rate / SR)
        audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)
    pcm = (audio * 32767).astype(np.int16).tobytes()
    for i in range(0, len(pcm), append_bytes):
        ws.send_text(json.dumps({"type": "input_audio_buffer.append",
                                 "audio": base64.b64encode(pcm[i:i + append_bytes]).decode()}))


def _recv_until(ws, kind):
    events = []
    while True:
        e = json.loads(ws.receive_text())
        events.append(e)
        if e["type"] == kind or e["type"] == "error":
            return events


def _session(ws, **audio_input):
    ws.send_text(json.dumps({"type": "session.update", "session": {
        "type": "transcription", "audio": {"input": audio_input}}}))
    return _recv_until(ws, "session.updated")[-1]


def test_realtime_manual_commit_flow(server):
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        created = json.loads(ws.receive_text())
        assert created["type"] == "session.created"
        assert created["session"]["type"] == "transcription"
        assert created["session"]["audio"]["input"]["turn_detection"] == {
            "type": "server_vad", "silence_duration_ms": 500, "prefix_padding_ms": 300}
        upd = _session(ws, format={"type": "audio/pcm", "rate": 16000}, turn_detection=None,
                       transcription={"model": "gpt-4o-transcribe", "language": "zh"})
        assert upd["session"]["audio"]["input"]["turn_detection"] is None
        assert upd["session"]["audio"]["input"]["transcription"]["language"] == "zh"
        _append(ws, tone(1.0))
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit", "event_id": "c1"}))
        events = _recv_until(ws, "conversation.item.input_audio_transcription.completed")
    committed = next(e for e in events if e["type"] == "input_audio_buffer.committed")
    deltas = [e for e in events if e["type"].endswith("transcription.delta")]
    done = events[-1]
    assert all("event_id" in e for e in events)
    assert {e["item_id"] for e in deltas} | {done["item_id"]} == {committed["item_id"]}
    assert done["content_index"] == 0 and done["transcript"] == "".join(e["delta"] for e in deltas)
    assert done["languages"] == [{"code": "zh"}]


def test_realtime_two_turns_link_previous_item(server):
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()
        _session(ws, format={"type": "audio/pcm", "rate": 16000}, turn_detection=None)
        ids = []
        for _ in range(2):
            _append(ws, tone(1.0))
            ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))
            ev = _recv_until(ws, "conversation.item.input_audio_transcription.completed")
            ids.append(next(e for e in ev if e["type"] == "input_audio_buffer.committed"))
    assert ids[0]["previous_item_id"] is None
    assert ids[1]["previous_item_id"] == ids[0]["item_id"] != ids[1]["item_id"]


def test_realtime_server_vad_default_and_24k_input(server):
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()  # defaults: server_vad, audio/pcm 24 kHz
        _append(ws, np.concatenate([tone(1.0), silence(1.0)]), rate=24000)
        events = _recv_until(ws, "conversation.item.input_audio_transcription.completed")
    kinds_ = [e["type"] for e in events]
    assert kinds_.index("input_audio_buffer.speech_started") < kinds_.index("input_audio_buffer.speech_stopped") \
        < kinds_.index("input_audio_buffer.committed")
    assert events[-1]["transcript"]
    # OpenAI's 500 ms default, less the VAD's detection lag
    assert server._vad.overrides == {"min_silence_frame": 50 - server.VAD_END_LAG_FRAMES, "max_speech_frame": 10 ** 9}


def test_realtime_turn_closes_on_exactly_the_configured_silence(server):
    # The last frames wait for a VAD batch; the idle flush runs them once appends stop.
    # The real model reports an end up to ~4 frames late, leaving almost no margin for frames
    # held back.
    class Laggy(FrameVadStream):
        LAG = 4

    class LaggyVad(FakeVad):
        def stream(self, **overrides):
            return Laggy(overrides.get("min_silence_frame", 1))

    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        server._vad = LaggyVad()
        ws.receive_text()
        _session(ws, format={"type": "audio/pcm", "rate": 16000},
                 turn_detection={"type": "server_vad", "silence_duration_ms": 800})
        _append(ws, np.concatenate([tone(1.0), silence(0.8)]), append_bytes=640)  # 20 ms appends
        events = _recv_until(ws, "conversation.item.input_audio_transcription.completed")
    assert events[-1]["transcript"]


def test_realtime_vad_params_and_prompt_reach_session(server):
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()
        _session(ws, turn_detection={"type": "server_vad", "threshold": 0.6, "silence_duration_ms": 1300},
                 transcription={"prompt": "AWS Karpenter"})
        _append(ws, np.concatenate([tone(1.0), silence(1.5)]), rate=24000)  # > 1300 ms closes it
        _recv_until(ws, "conversation.item.input_audio_transcription.completed")
    assert server._vad.overrides == {"speech_threshold": 0.6, "min_silence_frame": 130 - server.VAD_END_LAG_FRAMES,
                                     "max_speech_frame": 10 ** 9}
    assert server._engine.last_context == "AWS Karpenter"


def test_realtime_errors(server):
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit", "event_id": "c9"}))
        e = json.loads(ws.receive_text())
        assert e["error"]["code"] == "input_audio_buffer_commit_empty" and e["error"]["event_id"] == "c9"
        ws.send_text("not json")
        assert json.loads(ws.receive_text())["error"]["code"] == "invalid_json"
        ws.send_text(json.dumps({"type": "session.update", "session": {"type": "realtime"}}))
        assert json.loads(ws.receive_text())["error"]["param"] == "session.type"
        ws.send_text(json.dumps({"type": "session.update", "session": {
            "type": "transcription", "audio": {"input": {"transcription": {"language": "fr"}}}}}))
        assert json.loads(ws.receive_text())["error"]["code"] == "unsupported_language"
        ws.send_text(json.dumps({"type": "input_audio_buffer.clear"}))
        assert json.loads(ws.receive_text())["type"] == "input_audio_buffer.cleared"


def test_realtime_not_ready_closes_1013(server):
    with TestClient(server.app) as c:
        server._ready = False
        with c.websocket_connect("/v1/realtime") as ws:
            assert json.loads(ws.receive_text())["error"]["code"] == "backend_unavailable"
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
    assert closed.value.code == 1013


def test_realtime_session_limit(server, monkeypatch):
    with TestClient(server.app) as c:
        monkeypatch.setattr(server, "_sessions", server.asyncio.Semaphore(1))
        with c.websocket_connect("/v1/realtime") as first:
            first.receive_text()
            with c.websocket_connect("/v1/realtime") as second:
                assert json.loads(second.receive_text())["error"]["code"] == "backend_unavailable"
                with pytest.raises(WebSocketDisconnect) as closed:
                    second.receive_text()
    assert closed.value.code == 1013


# --- forced alignment ---

def _units(text):
    """Stand-in for the aligner's tokenizer: CJK characters and Latin words."""
    out = []
    for w in re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9']+", text):
        out.append(w)
    return out


class FakeAligner:
    """Spreads the text's units evenly over the audio it is given."""

    def __init__(self):
        self.calls = []

    tokenize = staticmethod(_units)

    def align(self, audio, text, language):
        self.calls.append((len(audio) / SR, text, language))
        units = _units(text)
        step = len(audio) / SR / max(1, len(units))
        return [(u, i * step, (i + 1) * step) for i, u in enumerate(units)]


def _w(word, start, end):
    return {"word": word, "start": start, "end": end}


def test_zero_length_word_follows_the_word_before(server):
    words = [_w("police", 3.6, 3.9), _w("officers", 8.48, 8.48), _w("Saint", 8.56, 8.8)]
    fixed = server.fix_zero_spans(words)
    assert fixed[1]["start"] == 3.9 and 3.9 < fixed[1]["end"] <= 8.56
    assert fixed[0] == words[0] and fixed[2] == words[2]


def test_word_running_into_a_pause_ends_at_it(server):
    spans = [(1.0, 14.9), (16.1, 20.0)]
    words = [_w("the", 14.4, 14.48), _w("terms", 14.56, 16.16), _w("The", 16.16, 16.3)]
    out = server.tidy_words(words, spans)
    assert out[1]["end"] == 14.9 and out[0] == words[0] and out[2] == words[2]


def test_long_sentence_without_marks_is_cut_at_a_pause(server):
    text = "said the victim. They are sandy"
    t = [0.0, 0.3, 0.6, 2.0, 2.3, 2.6]  # 1.1 s pause before "They"
    words = [_w(x, s, s + 0.2) for x, s in zip(_units(text), t)]
    segs = server.sentence_segments("said the victim\u201d They are sandy", words, _units, max_cue=1.0)
    assert [s["text"] for s in segs] == ["said the victim\u201d", "They are sandy"]
    assert segs[1]["start"] == 2.0


def test_split_sentences_keeps_every_character(server):
    text = "第一句，这是测试。第二句！Version 3.5 shipped. Done"
    parts = server.split_sentences(text)
    assert "".join(parts) == text
    assert [p.strip() for p in parts] == ["第一句，这是测试。", "第二句！", "Version 3.5 shipped.", "Done"]


def test_sentence_segments_take_their_words_and_reject_a_mismatch(server):
    text = "你好。再见。"
    words = [{"word": w, "start": i * 0.5, "end": i * 0.5 + 0.4} for i, w in enumerate("你好再见")]
    segs = server.sentence_segments(text, words, _units)
    assert [(s["text"], s["start"], s["end"]) for s in segs] == [("你好。", 0.0, 0.9), ("再见。", 1.0, 1.9)]
    assert server.sentence_segments(text, words[:3], _units) is None


def test_abbreviation_is_not_a_sentence_end(server):
    assert [p.strip() for p in server.split_sentences("St. Petersburg is big. Dr. Who left.")] == \
        ["St. Petersburg is big.", "Dr. Who left."]


def test_punctuation_inside_a_token_does_not_split_it(server):
    text = "Between 10:00-11:00 pm, a fire started. Next."
    units = _units(text)
    words = [{"word": w, "start": float(i), "end": i + 0.5} for i, w in enumerate(units)]
    segs = server.sentence_segments(text, words, lambda t: [server._norm_token(x) for x in _units(t)], max_cue=60)
    assert segs is not None and [s["text"] for s in segs] == ["Between 10:00-11:00 pm, a fire started.", "Next."]


def test_long_comma_run_is_packed_into_short_cues(server):
    text = "甲乙，丙丁，戊己，庚辛。"
    words = [{"word": w, "start": i * 1.0, "end": i * 1.0 + 0.9} for i, w in enumerate("甲乙丙丁戊己庚辛")]
    segs = server.sentence_segments(text, words, _units, max_cue=4.0)
    assert [s["text"] for s in segs] == ["甲乙，丙丁，", "戊己，庚辛。"]
    assert all(s["end"] - s["start"] <= 4.0 for s in segs)
    assert len(server.sentence_segments(text, words, _units, max_cue=60)) == 1


def _two_segment_upload(server, monkeypatch):
    monkeypatch.setattr(server, "FILE_POLICY", server.SegmentPolicy(1.0, 30.0))
    texts = iter(["第一句。第二句。", "Hello world. Bye."] * 10)
    monkeypatch.setattr(server, "transcribe_span",
                        lambda *a, **k: (next(texts), "chinese"))
    return np.concatenate([tone(2.0), silence(1.0), tone(2.0)])


def test_http_word_timestamps_and_sentence_segments(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 2.0), (3.0, 5.0)])
        server._aligner = FakeAligner()
        v = c.post("/v1/audio/transcriptions",
                   data={"response_format": "verbose_json",
                         "timestamp_granularities[]": ["word", "segment"]},
                   files={"file": ("a.wav", wav_bytes(audio), "audio/wav")}).json()
        srt = _post(c, audio, response_format="srt").text
    assert [w["word"] for w in v["words"]] == list("第一句第二句") + ["Hello", "world", "Bye"]
    assert all(a["start"] <= b["start"] for a, b in zip(v["words"], v["words"][1:]))
    assert v["words"][6]["start"] == pytest.approx(2.5)  # second segment offset
    assert [s["text"] for s in v["segments"]] == ["第一句。", "第二句。", "Hello world.", "Bye."]
    assert v["segments"][1]["end"] <= 2.5 + 1e-6 and v["segments"][2]["start"] >= 2.5 - 1e-6
    assert srt.count("-->") == 4  # one cue per sentence


def test_http_words_only_and_granularity_errors(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 2.0), (3.0, 5.0)])
        server._aligner = FakeAligner()
        only = c.post("/v1/audio/transcriptions",
                      data={"response_format": "verbose_json", "timestamp_granularities[]": "word"},
                      files={"file": ("a.wav", wav_bytes(audio), "audio/wav")}).json()
        on_json = c.post("/v1/audio/transcriptions",
                         data={"timestamp_granularities[]": "word"},
                         files={"file": ("a.wav", wav_bytes(audio), "audio/wav")})
        server._aligner = None
        missing = c.post("/v1/audio/transcriptions",
                         data={"response_format": "verbose_json", "timestamp_granularities[]": "word"},
                         files={"file": ("a.wav", wav_bytes(audio), "audio/wav")})
        plain = _post(c, audio, response_format="verbose_json").json()
    assert "words" in only and "segments" not in only
    assert on_json.status_code == 400 and on_json.json()["error"]["param"] == "timestamp_granularities"
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "unsupported_value"
    assert len(plain["segments"]) == 2 and "words" not in plain  # pause-cut without the aligner


def _align(c, audio, **data):
    return c.post("/v1/audio/alignments", data=data,
                  files={"file": ("a.wav", wav_bytes(audio), "audio/wav")})


def test_alignments_returns_the_script_timed(server):
    script = "有一句话。Then another one!"
    with TestClient(server.app) as c:
        server._aligner = FakeAligner()
        r = _align(c, tone(4.0), text=script, **{"timestamp_granularities[]": ["word", "segment"]})
        srt = _align(c, tone(4.0), text=script, response_format="srt").text
        server._aligner = None
        off = _align(c, tone(1.0), text=script)
    body = r.json()
    assert r.status_code == 200, r.text
    assert [w["word"] for w in body["words"]] == ["有", "一", "句", "话", "Then", "another", "one"]
    assert [s["text"] for s in body["segments"]] == ["有一句话。", "Then another one!"]
    assert body["segments"][-1]["end"] == pytest.approx(4.0)
    assert srt.count("-->") == 2
    assert off.status_code == 503 and off.json()["error"]["code"] == "aligner_unavailable"


def test_alignments_long_audio_is_windowed_by_recognised_text(server, monkeypatch):
    monkeypatch.setattr(server, "ALIGN_WINDOW_S", 3.0)
    monkeypatch.setattr(server, "FILE_POLICY", server.SegmentPolicy(1.0, 30.0))
    heard = iter(["甲乙丙", "丁戊己"])  # what recognition hears in each half
    monkeypatch.setattr(server, "transcribe_span", lambda *a, **k: (next(heard), "chinese"))
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 2.0), (2.5, 4.5)])
        server._aligner = fa = FakeAligner()
        r = _align(c, np.concatenate([tone(2.0), silence(0.5), tone(2.0)]), text="甲乙丙。丁戊己。",
                   **{"timestamp_granularities[]": "word"})
    assert r.status_code == 200, r.text
    assert [t for _, t, _ in fa.calls] == ["甲 乙 丙", "丁 戊 己"]  # script split at the window
    words = r.json()["words"]
    assert words[3]["word"] == "丁" and words[3]["start"] >= 2.25 - 1e-6


# --- API key auth ---

@pytest.fixture
def keyed_server(tmp_path, monkeypatch):
    keys = tmp_path / "api-keys"
    keys.write_text("# comment\nsk-asr-good\n")
    monkeypatch.setenv("ASR_API_KEYS_FILE", str(keys))
    spec = importlib.util.spec_from_file_location("asr_server_keyed", SERVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    def fake_load():
        m._engine = FakeEngine()
        m._vad = FakeVad()

    m._load_runtime = fake_load
    m.keys_file = keys
    return m


def test_http_requires_bearer_key_and_probes_do_not(keyed_server):
    with TestClient(keyed_server.app) as c:
        assert c.get("/health").status_code == 200
        r = c.get("/v1/models")
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
        assert r.json()["error"] == {"message": r.json()["error"]["message"], "type": "invalid_request_error",
                                     "param": None, "code": "missing_api_key"}
        bad = c.get("/v1/models", headers={"Authorization": "Bearer sk-asr-bad"})
        assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_api_key"
        ok = {"Authorization": "Bearer sk-asr-good"}
        assert c.get("/v1/models", headers=ok).status_code == 200
        assert _post(c, tone(1.0)).status_code == 401
        r = c.post("/v1/audio/transcriptions", headers=ok,
                   files={"file": ("a.wav", wav_bytes(tone(1.0)), "audio/wav")})
        assert r.status_code == 200 and r.json()["text"]


def test_websocket_key_by_header_or_subprotocol(keyed_server):
    with TestClient(keyed_server.app) as c:
        with pytest.raises(Exception) as denied:
            with c.websocket_connect("/v1/realtime"):
                pass
        assert getattr(denied.value, "status_code", None) == 401
        with c.websocket_connect("/v1/realtime", headers={"Authorization": "Bearer sk-asr-good"}) as ws:
            assert json.loads(ws.receive_text())["type"] == "session.created"
        with c.websocket_connect("/v1/realtime",
                                 subprotocols=["realtime", "openai-insecure-api-key.sk-asr-good"]) as ws:
            assert ws.accepted_subprotocol == "realtime"
            assert json.loads(ws.receive_text())["type"] == "session.created"


def test_rotated_key_takes_effect_without_restart(keyed_server):
    with TestClient(keyed_server.app) as c:
        keyed_server.keys_file.write_text("sk-asr-new\n")
        assert c.get("/v1/models", headers={"Authorization": "Bearer sk-asr-good"}).status_code == 401
        assert c.get("/v1/models", headers={"Authorization": "Bearer sk-asr-new"}).status_code == 200


# --- speaker diarization ---

def test_words_take_the_speaker_covering_most_of_them(server):
    turns = [(0.0, 1.0, 0), (0.9, 2.0, 1), (5.0, 6.0, 0)]
    words = [_w("a", 0.1, 0.5), _w("b", 0.95, 1.6), _w("c", 3.0, 3.2), _w("d", 4.6, 4.8)]
    got = [w["speaker"] for w in server.assign_speakers(words, turns)]
    assert got == [0, 1, 1, 0]  # c is nearest to the turn ending at 2.0, d to the one at 5.0


def test_at_the_speaker_limit_long_uncovered_speech_is_unknown(server):
    turns = [(0.0, 1.0, server.UNKNOWN_SPEAKER), (1.0, 2.0, 0), (6.0, 7.0, 1)]
    words = [_w("a", 0.1, 0.5), _w("b", 1.2, 1.6),            # in an unknown turn, in a turn
             _w("c", 1.98, 3.5), _w("d", 3.6, 4.2),           # 2.2 s outside, c brushing a turn
             _w("e", 5.5, 5.8)]                               # 0.3 s outside: nearest turn
    got = [w["speaker"] for w in server.assign_speakers(words, turns, limit_reached=True)]
    assert got == [-1, 0, -1, -1, 1]
    assert [w["speaker"] for w in server.assign_speakers(words, turns)][2:] == [0, 0, 1]


def test_diarized_body_names_unknown_and_warns_at_the_limit(server):
    segs = [{"start": 0, "end": 1, "text": "x", "speaker": server.UNKNOWN_SPEAKER},
            {"start": 1, "end": 2, "text": "y", "speaker": 5}]
    body = server.diarized_body("xy", 2.0, segs, {}, limit_reached=True)
    assert [s["speaker"] for s in body["segments"]] == ["unknown", "A"]
    assert body["warnings"][0]["code"] == "speaker_limit_reached"
    assert "warnings" not in server.diarized_body("xy", 2.0, segs, {})


def test_segments_break_where_the_speaker_changes(server):
    text = "你好吗？我很好，谢谢。"
    words = [{**_w(ch, i * 0.3, i * 0.3 + 0.25), "speaker": 0 if i < 5 else 1}
             for i, ch in enumerate("你好吗我很好谢谢")]
    segs = server.sentence_segments(text, words, _units)
    assert [(s["text"], s["speaker"]) for s in segs] == [("你好吗？", 0), ("我很", 0), ("好，谢谢。", 1)]


def test_wide_punctuation_between_latin_words_does_not_glue_them(server):
    def whitespace_words(text):  # as the aligner splits: at spaces, punctuation dropped
        return [t for t in ("".join(c for c in w if c.isalnum()) for w in text.split()) if t]

    aligner = object.__new__(server.Aligner)
    aligner._fa = SimpleNamespace(aligner_processor=SimpleNamespace(tokenize_space_lang=whitespace_words))
    text = "Think about that—a trillion. No feedback，ok."
    words = [{"word": w, "start": i, "end": i + 0.5} for i, w in enumerate(aligner.tokenize(text))]
    assert [w["word"] for w in words] == ["Think", "about", "that", "a", "trillion", "No", "feedback", "ok"]
    assert server.sentence_segments(text, words, aligner.tokenize) is not None


def test_speaker_names_count_like_spreadsheet_columns(server):
    assert [server._speaker_name(i) for i in (0, 1, 25, 26, 27)] == ["A", "B", "Z", "AA", "AB"]


def _diarized(c, audio, **data):
    return c.post("/v1/audio/transcriptions", data={"response_format": "diarized_json", **data},
                  files={"file": ("a.wav", wav_bytes(audio), "audio/wav")})


def test_http_diarized_json_is_openai_shape(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)
    seen = {}

    async def fake_diarize(a, max_speakers, spans, job):
        seen["max_speakers"], seen["spans"] = max_speakers, spans
        return [(0.0, 2.4, 3), (2.6, 5.0, 1)], False  # sidecar channels need not start at 0

    monkeypatch.setattr(server, "DIARIZER_URL", "http://diarizer")
    monkeypatch.setattr(server, "diarize", fake_diarize)
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 2.0), (3.0, 5.0)])
        server._aligner = FakeAligner()
        r = _diarized(c, audio, max_speakers="2", chunking_strategy="auto")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"task", "duration", "text", "segments", "usage"}
    segs = body["segments"]
    assert all(s["type"] == "transcript.text.segment" and s["id"] == f"seg_{i}" for i, s in enumerate(segs))
    assert [(s["text"], s["speaker"]) for s in segs] == [
        ("第一句。", "A"), ("第二句。", "A"), ("Hello world.", "B"), ("Bye.", "B")]
    assert seen == {"max_speakers": 2, "spans": [(0.0, 2.0), (3.0, 5.0)]}


def _events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def test_http_diarized_json_stream_sends_keepalives_then_the_openai_events(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)

    async def slow_diarize(a, max_speakers, spans, job):
        await asyncio.sleep(0.3)
        return [(0.0, 2.4, 0), (2.6, 5.0, 1)], False

    monkeypatch.setattr(server, "DIARIZER_URL", "http://diarizer")
    monkeypatch.setattr(server, "diarize", slow_diarize)
    monkeypatch.setattr(server, "KEEPALIVE_S", 0.05)
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 2.0), (3.0, 5.0)])
        server._aligner = FakeAligner()
        r = _diarized(c, audio, stream="true")
        with_progress = _diarized(c, audio, stream="true", stream_progress="true")
        plain = _diarized(c, audio).json()
        misused = _diarized(c, audio, stream_progress="true")
    assert r.status_code == 200 and r.text.startswith(": ping\n\n") and r.text.count(": ping") > 2
    events = _events(r)
    assert [e["type"] for e in events] == ["transcript.text.delta", "transcript.text.segment"] * 4 + [
        "transcript.text.done"]  # nothing outside OpenAI's events unless asked for
    assert events[1:-1:2] == plain["segments"] and events[0]["segment_id"] == "seg_0"
    assert plain["text"] == "".join(e["delta"] for e in events[:-1:2])
    assert events[-1] == {**plain, "type": "transcript.text.done"}  # the last event is the whole response
    stages = [e["stage"] for e in _events(with_progress) if e["type"] == "x_progress"]
    assert stages[0] == "preparing" and "diarizing" in stages  # no sidecar here: the stage alone
    assert misused.status_code == 400 and misused.json()["error"]["param"] == "stream_progress"


def test_http_diarized_json_stream_answers_before_it_decodes(server, monkeypatch):
    monkeypatch.setattr(server, "DIARIZER_URL", "http://diarizer")
    with TestClient(server.app) as c:
        files = {"file": ("a.wav", b"not audio", "audio/wav")}
        streamed = c.post("/v1/audio/transcriptions",
                          data={"response_format": "diarized_json", "stream": "true"}, files=files)
        plain = c.post("/v1/audio/transcriptions", data={"response_format": "diarized_json"}, files=files)
    assert plain.status_code == 400 and streamed.status_code == 200
    assert streamed.text.startswith(": ping")
    assert _events(streamed) == [{"type": "error", "error": plain.json()["error"]}]


def test_http_diarized_json_stream_reports_a_failure_as_an_event(server, monkeypatch):
    async def broken(a, max_speakers, spans, job):
        raise RuntimeError("sidecar down")

    monkeypatch.setattr(server, "DIARIZER_URL", "http://diarizer")
    monkeypatch.setattr(server, "diarize", broken)
    with TestClient(server.app) as c:
        r = _diarized(c, tone(1.0), stream="true")
    assert r.status_code == 200
    assert _events(r)[-1]["type"] == "error" and _events(r)[-1]["error"]["code"] == "diarization_failed"


def test_http_diarized_json_errors(server, monkeypatch):
    audio = tone(1.0)
    with TestClient(server.app) as c:
        off = _diarized(c, audio)
        monkeypatch.setattr(server, "DIARIZER_URL", "http://diarizer")
        known = c.post("/v1/audio/transcriptions",
                       data={"response_format": "diarized_json", "known_speaker_names[]": ["agent"]},
                       files={"file": ("a.wav", wav_bytes(audio), "audio/wav")})
        cap = _post(c, audio, max_speakers="2")  # json, not diarized_json
        many = _diarized(c, audio, max_speakers="9")
    assert off.status_code == 400 and off.json()["error"]["code"] == "unsupported_value"
    assert known.status_code == 400 and known.json()["error"]["param"] == "known_speaker_names"
    assert cap.status_code == 400 and cap.json()["error"]["param"] == "max_speakers"
    assert many.status_code == 400 and many.json()["error"]["param"] == "max_speakers"


# --- speaker identification ---

def _voice(*weights):
    v = np.zeros(192)
    v[: len(weights)] = weights
    return v / np.linalg.norm(v)


def _candidate(server, cid, v, model=None):
    return {"id": cid, "embeddings": [{"model": model or server.speaker_id.MODEL_ID,
                                       "embedding": server.speaker_id.encode(v)}]}


def _fake_embed(server, monkeypatch, vectors):
    """Sidecar stand-in: the voice of each group by name, its seconds from the spans."""
    calls = []

    async def embed_groups(audio, groups, cap_s=60.0, live=False):
        calls.append(groups)
        assert live == (list(groups) == ["u"])  # realtime utterances take the live lane
        return {k: (vectors.get(k), sum(e - s for s, e in v)) for k, v in groups.items()}

    monkeypatch.setattr(server, "embed_groups", embed_groups)
    monkeypatch.setattr(server, "DIARIZER_URL", "http://diarizer")
    return calls


def test_http_diarized_json_identifies_each_speaker_but_not_unknown(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)
    _fake_embed(server, monkeypatch, {"3": _voice(1, 0), "1": _voice(0, 1)})

    async def fake_diarize(a, max_speakers, spans, job):
        return [(0.0, 2.4, 3), (2.6, 4.0, 1), (4.0, 5.0, server.UNKNOWN_SPEAKER)], True

    monkeypatch.setattr(server, "diarize", fake_diarize)
    candidates = [_candidate(server, "alice", _voice(1, 0)), _candidate(server, "old", _voice(1), "v0")]
    candidates += [_candidate(server, f"p{i}", _voice(0, 0, 1, i)) for i in range(2)]
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 2.0), (3.0, 5.0)])
        server._aligner = FakeAligner()
        r = _diarized(c, audio, speaker_candidates=json.dumps(candidates), speaker_embeddings="true")
    assert r.status_code == 200, r.text
    body = r.json()
    speakers = {s["label"]: s for s in body["speakers"]}
    assert set(speakers) == {s["speaker"] for s in body["segments"]} - {"unknown"}
    assert speakers["A"]["status"] == "matched" and speakers["A"]["speaker"]["id"] == "alice"
    assert speakers["A"]["embedding"] and speakers["A"]["speech_seconds"] == 2.0
    assert speakers["B"]["status"] == "unknown" and speakers["B"]["embedding"] is None  # 1 s of speech
    assert body["ignored_candidates"] == [{"id": "old", "vectors": 1}]
    assert body["speaker_model"] == server.speaker_id.MODEL_ID


def test_http_identification_problems_never_fail_the_transcription(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)
    _fake_embed(server, monkeypatch, {})

    async def fake_diarize(a, max_speakers, spans, job):
        return [(0.0, 5.0, 0)], False

    async def broken(*a, **k):
        raise RuntimeError("sidecar down")

    monkeypatch.setattr(server, "diarize", fake_diarize)
    monkeypatch.setattr(server, "embed_groups", broken)
    stale = json.dumps([_candidate(server, "old", _voice(1), "v0")])
    good = json.dumps([_candidate(server, "a", _voice(1))])
    with TestClient(server.app) as c:
        reasons = [_diarized(c, audio, speaker_candidates=v).json()["speakers"][0]["reason"]
                   for v in (stale, "not json", good)]
        wrong_format = _post(c, audio, speaker_candidates=good)
    assert reasons == ["model_mismatch", "invalid_candidates", "compute_failed"]
    assert wrong_format.status_code == 400 and wrong_format.json()["error"]["param"] == "speaker_candidates"


def test_http_accepts_candidates_over_a_megabyte(server, monkeypatch):
    audio = _two_segment_upload(server, monkeypatch)
    _fake_embed(server, monkeypatch, {"0": _voice(1)})

    async def fake_diarize(a, max_speakers, spans, job):
        return [(0.0, 5.0, 0)], False

    monkeypatch.setattr(server, "diarize", fake_diarize)
    candidates = [{"id": f"p{i}", "embeddings": _candidate(server, "x", _voice(1, i))["embeddings"] * 5}
                  for i in range(200)]
    value = json.dumps(candidates, indent=1)
    assert len(value) > 1024 * 1024
    with TestClient(server.app) as c:
        r = _diarized(c, audio, speaker_candidates=value)
    assert r.status_code == 200, r.text
    assert r.json()["speakers"][0]["status"] in ("matched", "uncertain")


def test_http_speaker_embeddings_uses_the_speech_in_each_labels_segments(server, monkeypatch):
    calls = _fake_embed(server, monkeypatch, {"alice": _voice(1), "bob": _voice(0, 1)})
    with TestClient(server.app) as c:
        server._vad = FakeVad(spans=[(0.0, 4.0)])
        files = {"file": ("a.wav", wav_bytes(tone(5.0)), "audio/wav")}
        r = c.post("/v1/speakers/embeddings", files=files,
                   data={"segments": json.dumps({"alice": [[0, 2], [1, 3]], "bob": [[3.5, 5]]})})
        bad = c.post("/v1/speakers/embeddings", files=files, data={"segments": '{"a": [[2, 1]]}'})
    assert r.status_code == 200, r.text
    assert calls[0] == {"alice": [(0.0, 3.0)], "bob": [(3.5, 4.0)]}
    body = r.json()
    assert (body["model"], body["dimension"], body["normalized"]) == (server.speaker_id.MODEL_ID, 192, True)
    alice, bob = body["embeddings"]
    assert np.allclose(server.speaker_id.decode(alice["embedding"]), _voice(1))
    assert bob == {"label": "bob", "speech_seconds": 0.5, "embedding": None}
    assert bad.status_code == 400 and bad.json()["error"]["param"] == "segments"


def _speaker_session(ws, spec):
    ws.send_text(json.dumps({"type": "session.update", "session": {
        "type": "transcription", "x_speaker": spec,
        "audio": {"input": {"format": {"type": "audio/pcm", "rate": SR}}}}}))
    return _recv_until(ws, "session.updated")[-1]


def test_realtime_one_speaker_result_after_an_empty_commit(server, monkeypatch):
    _fake_embed(server, monkeypatch, {"u": _voice(1)})
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()
        updated = _speaker_session(ws, {"candidates": [_candidate(server, "alice", _voice(1))]})
        assert updated["session"]["x_speaker"]["candidates"] == 1
        server._vad.spans = [(0.0, 1.5), (2.5, 4.0)]
        _append(ws, np.concatenate([tone(1.5), silence(1.0), tone(1.5), silence(1.0)]))
        events = []
        while sum(e["type"].endswith("transcription.completed") for e in events) < 2:
            events += [json.loads(ws.receive_text())]
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))  # nothing new since
        events += _recv_until(ws, "x_speaker.completed")
    done = [e for e in events if e["type"].endswith("transcription.completed")]
    result = events[-1]
    assert events[-2] == done[-1]  # after the commit's own transcript
    assert result["item_ids"] == [e["item_id"] for e in done]
    assert (result["status"], result["speaker"]["id"], result["speech_seconds"]) == ("matched", "alice", 3.0)
    assert sum(e["type"] == "x_speaker.completed" for e in events) == 1


def test_realtime_bad_candidates_give_unavailable_and_no_error_event(server, monkeypatch):
    _fake_embed(server, monkeypatch, {})
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()
        updated = _speaker_session(ws, {"candidates": "nope"})
        assert updated["session"]["x_speaker"]["error"] == "invalid_candidates"
        _append(ws, tone(1.0))
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))
        events = _recv_until(ws, "x_speaker.completed")
    assert not any(e["type"] == "error" for e in events)
    assert events[-1]["status"] == "unavailable" and events[-1]["reason"] == "invalid_candidates"


def test_realtime_without_candidates_is_unchanged(server):
    with TestClient(server.app) as c, c.websocket_connect("/v1/realtime") as ws:
        ws.receive_text()
        _session(ws, format={"type": "audio/pcm", "rate": SR}, turn_detection=None)
        _append(ws, tone(1.0))
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))
        _recv_until(ws, "conversation.item.input_audio_transcription.completed")
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))  # buffer is empty
        assert json.loads(ws.receive_text())["type"] == "error"
