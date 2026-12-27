"""Speaker diarization sidecar for r2t2-asr: Nemotron 3 Diarization on CPU.

Runs next to asr-server.py in the same pod and is only called by it, over localhost. The ASR
server writes the decoded upload as a 16 kHz mono WAV to a volume both containers mount and
posts its path; this returns who spoke when. Words and their speakers are put together on the
ASR side, which has the word times.

Memory stays bounded however long the recording is: features are computed in pieces and fed to
the model's own streaming loop (speaker cache + FIFO), so a returning speaker keeps its label.
Whole-file diarize() ran the STFT over the entire recording, about 2.5 GiB per hour.

The model has 8 output channels. When all 8 are used there may be more people: a channel may hold
several voices, and someone without a channel is missing from the turns. Each channel's solo speech
and the speech outside every turn are then embedded with ReDimNet2 B3 and clustered over the whole
file: a channel keeps its main voice, other voices go to the speaker they sound like or get a new
number (8, 9, ...), and what matches nobody is -1 (unknown). Channel speech too short or overlapped to
be embedded follows the channel's nearest embedded speech.

/v1/embed returns speaker-identification voiceprints (ReDimNet2 B3) for spans of a recording.
Live utterances and file batches each have their own thread: neither waits behind a long file
being diarized, and a live one not behind a batch. Matching and thresholds are the ASR server's (speaker_id.py).
"""

import asyncio
import bisect
import logging
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

log = logging.getLogger("uvicorn.error")

SR = 16000
MODEL_PATH = os.getenv("DIARIZER_MODEL_PATH", "/models/Nemotron-3-Diarization/Nemotron-3-Diarization.nemo")
THREADS = int(os.getenv("DIARIZER_THREADS", "4"))
# Only files under this directory are read; it is the volume shared with the ASR container.
SHARED_DIR = Path(os.getenv("DIARIZER_SHARED_DIR", "/shared-audio")).resolve()
MAX_SPEAKERS = 8  # output channels of the model
# Feature extraction piece and the context kept on each side of it (features are frame-local).
PIECE_S = 300
PAD_S = 1.0
# "Very high latency (offline)" row of the model card: 30.4 s input buffer. Measured on
# AliMeeting Test: speaker confusion 0.4-0.6%, labels kept across a 3.4 h file of 7 speakers.
STREAMING = dict(spkcache_len=264, fifo_len=40, chunk_len=340, chunk_right_context=40,
                 spkcache_update_period=300)
UNKNOWN = -1
# All-channels-used check. Solo speech of at least MIN_S is cut into ~WIN_S windows; speech outside
# turns is joined over pauses up to PAUSE_S and used when it spans RUN_S (as the ASR server counts it).
MIN_S, WIN_S = 1.5, 3.0
RUN_S, PAUSE_S = 1.0, 0.5
MIN_WINDOW_S = 0.5    # less speech than this has no usable voiceprint
CLUSTER_MIN_S = 2.0   # shorter windows are too noisy to cluster; they are only matched
SPLIT_TAU = 0.6       # average-linkage cut within a channel, cosine distance
POOL_TAU = 0.5        # and across what is left over; 0.55 merged two similar voices on a 12-speaker mix
SAME_SIM = 0.6        # this similar to a speaker's voice is that speaker
NEW_SPEAKER_S = 30.0  # speech a speaker without a channel needs
FOLLOW_S = 60.0       # how far a channel's embedded speech speaks for its fragments
# Speaker model: ReDimNet2 code and weights, fetched and hash-checked by the initContainer.
# speaker_id.MODEL_ID in the ASR server names this model and preprocessing.
SPEAKER_DIR = Path(os.getenv("SPEAKER_MODEL_DIR", "/models/redimnet2"))
SPEAKER_WEIGHTS = "b3-vb2+vox2+cnc2_v0-lm.pt"
# A voiceprint is the mean over windows of at most this; shorter speech than MIN_VECTOR_S has none.
WINDOW_S, MIN_VECTOR_S = 6.0, 0.3

_model = None
_pp = None
# One recording at a time: inference already uses every thread the container has.
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="diar")
_busy = asyncio.Lock()
_speaker = None
# Where the recording being diarized stands: path, stage and, when countable, completed of total.
_job: dict = {}
_live_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spk-live")
_batch_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spk-batch")


def _single_thread() -> None:
    import torch

    torch.set_num_threads(1)


# The check's windows go to one-thread workers: twice as fast on the pod as one at a time on 4 threads.
_window_pool = ThreadPoolExecutor(max_workers=THREADS, thread_name_prefix="spk-win", initializer=_single_thread)


def _load() -> None:
    global _model, _pp
    import torch
    from nemo.collections.asr.models import SortformerEncLabelModel
    from nemo.collections.asr.parts.utils.vad_utils import PostProcessingParams
    from omegaconf import OmegaConf

    torch.set_num_threads(THREADS)
    m = SortformerEncLabelModel.restore_from(MODEL_PATH, map_location="cpu", strict=False)
    m.eval()
    for k, v in STREAMING.items():
        setattr(m.sortformer_modules, k, v)
    m._check_streaming_parameters()
    _count_chunks(m)
    _model, _pp = m, OmegaConf.structured(PostProcessingParams())
    _diarize_file_samples(np.zeros(SR * 2, dtype=np.float32))  # warm-up


def _count_chunks(m) -> None:
    """forward_streaming has no progress callback: count the chunks its loader hands out."""
    modules = m.sortformer_modules
    loader = modules.streaming_feat_loader

    def counted(*args, **kwargs):
        total = math.ceil(kwargs["feat_seq"].shape[2] / (modules.chunk_len * modules.subsampling_factor))
        for i, chunk in enumerate(loader(*args, **kwargs)):
            _job.update(stage="diarizing", completed=i, total=total)
            yield chunk

    modules.streaming_feat_loader = counted


def _load_speaker() -> None:
    global _speaker
    import torch

    sys.path.insert(0, str(SPEAKER_DIR))
    from redimnet2.redimnet2 import ReDimNet2Wrap

    d = torch.load(SPEAKER_DIR / SPEAKER_WEIGHTS, map_location="cpu", weights_only=True)
    m = ReDimNet2Wrap(**d["model_config"])
    m.load_state_dict(d["state_dict"])
    _speaker = m.eval()
    _warm_up()


def _warm_up() -> None:
    speaker_vector(np.zeros(SR, dtype=np.float32) + 1e-3)


def speaker_vector(x: np.ndarray) -> np.ndarray | None:
    """Unit-norm voiceprint of speech (16 kHz float32), length-weighted over windows."""
    import torch

    if len(x) < int(MIN_VECTOR_S * SR):
        return None
    parts = np.array_split(x, math.ceil(len(x) / (WINDOW_S * SR)))
    with torch.inference_mode():
        vectors = [_speaker(torch.from_numpy(p.copy())[None])[0].numpy() for p in parts]
    v = np.average([v / np.linalg.norm(v) for v in vectors], axis=0, weights=[len(p) for p in parts])
    return v / np.linalg.norm(v)


def _embed_path(path: Path, groups: dict[str, list[tuple[float, float]]]) -> dict:
    out = {}
    with sf.SoundFile(path) as f:
        if f.samplerate != SR or f.channels != 1:
            raise ValueError(f"expected 16 kHz mono, got {f.samplerate} Hz x {f.channels}")
        for name, spans in groups.items():
            pieces = []
            for b, e in spans:
                f.seek(int(round(b * SR)))
                pieces.append(f.read(int(round((e - b) * SR)), dtype="float32"))
            v = speaker_vector(np.concatenate(pieces)) if pieces else None
            out[name] = None if v is None else [round(float(x), 6) for x in v]
    return out


def _embed_unless_gone(path: Path, groups: dict):
    """None when the caller gave up (timed out) and removed the file while this waited."""
    return _embed_path(path, groups) if path.is_file() else None


def cap_speakers(preds: np.ndarray, k: int, threshold: float = 0.5) -> np.ndarray:
    """Keep the k channels with the most speech; give each dropped channel's frames to the kept
    channel the model rates most likely there. The caller says how many people can speak."""
    if k >= preds.shape[1]:
        return preds
    active = (preds > threshold).sum(axis=0)
    keep = np.argsort(-active, kind="stable")[:k]
    out = np.zeros_like(preds)
    out[:, keep] = preds[:, keep]
    for d in sorted(set(range(preds.shape[1])) - set(keep.tolist())):
        frames = np.nonzero(preds[:, d] > threshold)[0]
        if len(frames):
            target = keep[np.argmax(preds[frames][:, keep], axis=1)]
            out[frames, target] = np.maximum(out[frames, target], preds[frames, d])
    return out


def _cut(b: float, e: float) -> list[tuple[float, float]]:
    k = max(1, round((e - b) / WIN_S))
    step = (e - b) / k
    return [(round(b + i * step, 2), round(b + (i + 1) * step, 2)) for i in range(k)]


def _subtract(spans, holes) -> list[tuple[float, float]]:
    """Parts of `spans` (in order) not covered by any of `holes`."""
    merged: list[list] = []
    for b, e in sorted(holes):
        if merged and b <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([b, e])
    out = []
    for b, e in spans:
        for hb, he in merged:
            if he <= b or hb >= e:
                continue
            if hb > b:
                out.append((b, hb))
            b = max(b, he)
            if b >= e:
                break
        if e > b:
            out.append((b, e))
    return out


# A window is (pieces, channel): the spans of audio embedded together; channel None outside every turn.


def solo_windows(turns: list[tuple[float, float, int]]) -> list[tuple[tuple, int]]:
    """Where exactly one speaker is active, cut into ~WIN_S windows; pieces under MIN_S dropped."""
    events = sorted((t, d, s) for b, e, s in turns for t, d in ((b, 1), (e, -1)))
    active: dict[int, int] = {}
    pieces: list[list] = []
    prev = None
    for t, d, s in events:
        if prev is not None and t > prev and len(active) == 1:
            (only,) = active
            if pieces and pieces[-1][2] == only and pieces[-1][1] == prev:
                pieces[-1][1] = t
            else:
                pieces.append([prev, t, only])
        active[s] = active.get(s, 0) + d
        if not active[s]:
            del active[s]
        prev = t
    return [((w,), s) for b, e, s in pieces if e - b >= MIN_S for w in _cut(b, e)]


def uncovered_windows(turns: list[tuple[float, float, int]],
                      spans: list[tuple[float, float]]) -> list[tuple[tuple, None]]:
    """Speech (VAD spans) outside every turn, in windows of ~WIN_S of speech. A speaker without a
    channel is mostly here, often in pieces too short to embed one by one."""
    runs: list[list] = []
    for b, e in _subtract(spans, [(b, e) for b, e, _ in turns]):
        if runs and b - runs[-1][-1][1] <= PAUSE_S:
            runs[-1].append((b, e))
        else:
            runs.append([(b, e)])
    out = []
    for run in runs:
        total = sum(e - b for b, e in run)
        if run[-1][1] - run[0][0] < RUN_S or total < MIN_WINDOW_S:
            continue
        size = total / max(1, round(total / WIN_S))
        window, room = [], size
        for b, e in run:
            while e - b > 1e-6:
                take = min(e - b, room)
                if round(b + take, 2) > round(b, 2):
                    window.append((round(b, 2), round(b + take, 2)))
                b, room = b + take, room - take
                if room <= 1e-6:
                    out.append((tuple(window), None))
                    window, room = [], size
        if sum(e - b for b, e in window) >= MIN_WINDOW_S:
            out.append((tuple(window), None))
    return out


def _cluster(vectors: np.ndarray, distance: float) -> np.ndarray:
    from scipy.cluster.hierarchy import fcluster, linkage

    if len(vectors) < 2:
        return np.ones(len(vectors), int)
    return fcluster(linkage(vectors, "average", metric="cosine"), distance, "distance")


def _centroid(vectors: np.ndarray, durations: np.ndarray) -> np.ndarray:
    v = (vectors * durations[:, None]).sum(axis=0)
    return v / np.linalg.norm(v)


def window_speakers(windows: list[tuple[tuple, int | None]], vectors: np.ndarray) -> np.ndarray:
    """A speaker per window, from their unit-norm voiceprints: the channel, a new number or UNKNOWN."""
    dur = np.array([sum(e - b for b, e in pieces) for pieces, _ in windows])
    out = np.array([UNKNOWN if s is None else s for _, s in windows])
    voices: dict[int, np.ndarray] = {}
    pool = [i for i, (_, s) in enumerate(windows) if s is None]
    for channel in sorted({s for _, s in windows if s is not None}):
        idx = np.nonzero(out == channel)[0]
        labels = _cluster(vectors[idx], SPLIT_TAU)
        main = max(set(labels), key=lambda k: dur[idx[labels == k]].sum())
        voices[channel] = _centroid(vectors[idx[labels == main]], dur[idx[labels == main]])
        pool += idx[labels != main].tolist()
    if not voices or not pool:
        return out
    channels, known = list(voices), np.stack(list(voices.values()))
    pool = np.array(sorted(pool))
    long = pool[dur[pool] >= CLUSTER_MIN_S]
    matched: set[int] = set()
    number = MAX_SPEAKERS
    labels = _cluster(vectors[long], POOL_TAU)
    for k in sorted(set(labels), key=lambda k: -dur[long[labels == k]].sum()):
        members = long[labels == k]
        voice = _centroid(vectors[members], dur[members])
        sims = known @ voice
        if sims.max() >= SAME_SIM:
            out[members] = channels[int(sims.argmax())]
        elif dur[members].sum() >= NEW_SPEAKER_S:
            out[members] = number
            voices[number] = voice
            number += 1
        else:
            continue
        matched.update(members.tolist())
    rest = np.array([i for i in pool if i not in matched], int)
    if len(rest):
        names = np.array(list(voices))
        sims = vectors[rest] @ np.stack(list(voices.values())).T
        out[rest] = np.where(sims.max(axis=1) >= SAME_SIM, names[sims.argmax(axis=1)], UNKNOWN)
    return out


def relabel(turns: list[tuple[float, float, int]], windows: list[tuple[tuple, int | None]],
            speakers: np.ndarray) -> list[tuple[float, float, int]]:
    """Turns with each window's speaker applied. The model can emit a channel as a string of 0.1 s
    turns, none long enough for a window: they take the speaker of the channel's nearest window, or
    they would alternate with it word by word."""
    moved: list[tuple[float, float, int]] = []
    holes: dict[int, list] = {}  # per channel: a fragment may overlap another channel's turn
    judged: dict[int, list] = {}
    for (pieces, channel), spk in zip(windows, speakers):
        spk = int(spk)
        if channel is None or spk != channel:
            moved += [(b, e, spk) for b, e in pieces]
        if channel is not None:
            judged.setdefault(channel, []).extend((b, e, spk) for b, e in pieces)
            if spk != channel:
                holes.setdefault(channel, []).extend(pieces)
    for channel, near in judged.items():
        near.sort()
        starts, ends = [w[0] for w in near], [w[1] for w in near]
        named = [w for w in near if w[2] != UNKNOWN]  # "nobody" is not something to inherit
        named_starts = [w[0] for w in named]
        for b, e, s in turns:
            if s != channel:
                continue
            x = b
            for wb, we, _ in near[bisect.bisect_right(ends, b):bisect.bisect_left(starts, e)] + [(e, e, 0)]:
                if wb > x:  # (x, wb) is in no window
                    k = bisect.bisect_left(named_starts, wb)
                    gap, spk = min(((max(p - wb, x - q, 0.0), v) for p, q, v in named[max(0, k - 1):k + 1]),
                                   default=(0.0, channel))
                    if spk != channel and gap <= FOLLOW_S:
                        moved.append((x, wb, spk))
                        holes.setdefault(channel, []).append((x, wb))
                x = max(x, we)
    kept = [(x, y, s) for b, e, s in turns for x, y in _subtract([(b, e)], holes.get(s, []))]
    return sorted(kept + moved)


def _window_vectors(read, windows) -> np.ndarray:
    out = []
    for i in range(0, len(windows), 64):  # the file is read here, a few windows at a time
        _job.update(stage="matching_voices", completed=i, total=len(windows))
        audio = [np.concatenate([read(int(b * SR), int(e * SR)) for b, e in pieces])
                 for pieces, _ in windows[i:i + 64]]
        out += _window_pool.map(speaker_vector, audio)
    return np.stack(out)


def _features(read, n: int):
    """Log-mel features in PIECE_S pieces, each with PAD_S of context trimmed off again."""
    import torch

    m = _model
    hop = m.cfg.preprocessor.window_stride * SR
    total = math.floor(n / hop) + 1
    feats, pos = None, 0
    for start in range(0, n, PIECE_S * SR):
        a, b = max(0, start - int(PAD_S * SR)), min(n, start + PIECE_S * SR + int(PAD_S * SR))
        x = torch.from_numpy(read(a, b))[None]
        fx, _ = m.preprocessor(input_signal=x, length=torch.tensor([x.shape[1]]))
        skip = round((start - a) / hop)
        keep = round((min(n, start + PIECE_S * SR) - start) / hop)
        fx = fx[:, :, skip:skip + keep]
        if feats is None:
            feats = torch.empty((1, fx.shape[1], total), dtype=fx.dtype)
        k = min(fx.shape[2], total - pos)
        feats[:, :, pos:pos + k] = fx[:, :, :k]
        pos += k
    return feats[:, :, :pos]


def _diarize(read, n: int, max_speakers: int | None,
             spans: list[tuple[float, float]]) -> tuple[list[tuple[float, float, int]], bool]:
    """Turns, and whether all channels were used (then there may be speakers past 8 and UNKNOWN).
    A caller-set max_speakers already says how many people there are, so no check runs then."""
    import torch
    from nemo.collections.asr.parts.utils.vad_utils import predlist_to_timestamps

    m = _model
    with torch.inference_mode():
        feats = _features(read, n)
        preds = m.forward_streaming(feats, torch.tensor([feats.shape[2]]))
    preds = preds[0, : math.ceil(feats.shape[2] / m.output_subsampling_factor)].numpy()
    if max_speakers:
        preds = cap_speakers(preds, max_speakers)
    stamps = predlist_to_timestamps([torch.from_numpy(preds)[None]],
                                    {"rec": {"offset": 0.0, "duration": n / SR}}, _pp,
                                    unit_10ms_frame_count=m.output_subsampling_factor)[0]
    turns = sorted((round(float(b), 2), round(float(e), 2), spk)
                   for spk, segs in enumerate(stamps) for b, e in segs if e > b)
    full = not max_speakers and len({s for _, _, s in turns}) == MAX_SPEAKERS
    if full and _speaker is not None:
        t = time.monotonic()
        windows = solo_windows(turns) + uncovered_windows(turns, spans)
        try:
            if windows:
                turns = relabel(turns, windows, window_speakers(windows, _window_vectors(read, windows)))
        except Exception:
            log.exception("speaker check failed; returning turns unchecked")
        log.info("all %d channels used: checked %d windows in %.1f s, %d speakers, %.0f s unknown",
                 MAX_SPEAKERS, len(windows), time.monotonic() - t,
                 len({s for _, _, s in turns if s != UNKNOWN}),
                 sum(e - b for b, e, s in turns if s == UNKNOWN))
    return turns, full


def _diarize_file_samples(x: np.ndarray):
    return _diarize(lambda a, b: x[a:b], len(x), None, [])


def _diarize_path(path: Path, max_speakers: int | None, spans: list[tuple[float, float]]):
    with sf.SoundFile(path) as f:
        if f.samplerate != SR or f.channels != 1:
            raise ValueError(f"expected 16 kHz mono, got {f.samplerate} Hz x {f.channels}")

        def read(a, b):
            f.seek(a)
            return f.read(b - a, dtype="float32")

        return *_diarize(read, f.frames, max_speakers, spans), f.frames / SR


@asynccontextmanager
async def _lifespan(_app):
    await asyncio.get_running_loop().run_in_executor(_pool, _load)
    try:
        await asyncio.get_running_loop().run_in_executor(_batch_pool, _load_speaker)
        # A thread takes torch's thread count on first use: run the live one before the window workers set 1.
        await asyncio.get_running_loop().run_in_executor(_live_pool, _warm_up)
    except Exception:  # diarization works without it; identification reports unavailable
        log.exception("speaker model failed to load")
    yield


app = FastAPI(title="r2t2-asr diarizer", lifespan=_lifespan)


class DiarizeRequest(BaseModel):
    path: str
    max_speakers: int | None = Field(default=None, ge=1, le=MAX_SPEAKERS)
    spans: list[tuple[float, float]] = []  # speech (VAD), for the all-channels-used check


@app.post("/v1/diarize")
async def diarize(req: DiarizeRequest):
    """{"turns": [[start, end, speaker], ...], "speakers": n, "speaker_limit_reached": bool}.
    Speakers 0-7 are the model's channels, 8 and up were told apart by voice; -1 matched none."""
    path = Path(req.path).resolve()
    if SHARED_DIR not in path.parents or not path.is_file():
        return JSONResponse(status_code=400, content={"error": "path must be a file in the shared directory"})
    async with _busy:
        if not path.is_file():  # the caller gave up while this waited
            return JSONResponse(status_code=410, content={"error": "the file was removed while waiting"})
        t = time.monotonic()
        _job.clear()
        _job.update(path=str(path), stage="diarizing")
        try:
            turns, full, duration = await asyncio.get_running_loop().run_in_executor(
                _pool, _diarize_path, path, req.max_speakers, req.spans)
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})
        finally:
            _job.clear()
    log.info("diarized %.0f s in %.1f s, %d turns", duration, time.monotonic() - t, len(turns))
    return {"turns": turns, "speakers": len({s for _, _, s in turns if s != UNKNOWN}),
            "speaker_limit_reached": full}


@app.get("/v1/progress")
async def progress(path: str):
    """{"stage": "preparing" | "queued" | "diarizing" | "matching_voices", "completed": n, "total": m}
    of a shared file. Queued means another recording is being diarized."""
    job = dict(_job)  # a copy: the diarizing thread updates it
    running = job.pop("path", None)  # None when idle; the warm-up leaves counts without one
    if running != str(Path(path).resolve()):
        return {"stage": "queued" if running else "preparing"}
    return job


class EmbedRequest(BaseModel):
    path: str
    groups: dict[str, list[tuple[float, float]]]
    live: bool = False  # a realtime utterance with a deadline


@app.post("/v1/embed")
async def embed(req: EmbedRequest):
    """{"embeddings": {group: [192 floats] | null}} for spans (seconds) of a shared file."""
    if _speaker is None:
        return JSONResponse(status_code=503, content={"error": "speaker model not loaded"})
    path = Path(req.path).resolve()
    if SHARED_DIR not in path.parents or not path.is_file():
        return JSONResponse(status_code=400, content={"error": "path must be a file in the shared directory"})
    t = time.monotonic()
    try:
        out = await asyncio.get_running_loop().run_in_executor(
            _live_pool if req.live else _batch_pool, _embed_unless_gone, path, req.groups)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    if out is None:
        return JSONResponse(status_code=410, content={"error": "the file was removed while waiting"})
    log.info("embedded %d groups (%s) in %.2f s", len(out), "live" if req.live else "batch",
             time.monotonic() - t)
    return {"embeddings": out}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/ready")
async def ready():
    if _model is None:
        return JSONResponse(status_code=503, content={"status": "loading"})
    return {"status": "ready"}
