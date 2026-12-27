"""Open-set speaker identification: candidate voiceprints, thresholds and results.

The server stores no voiceprints and assigns no ids: callers send candidates with each request
and keep the id-to-person mapping. Voiceprints are only comparable within one MODEL_ID.
"""

import base64
import math
from dataclasses import dataclass, field

import numpy as np

# Change it whenever the model, its weights or its preprocessing changes.
MODEL_ID = "redimnet2-b3-vb2+vox2+cnc2-lm-v1"
DIM = 192
MAX_CANDIDATES = 200
MAX_VECTORS = 5
MIN_SPEECH_S = 1.0  # less speech than this is never a match
MIN_EMBED_S = 2.0   # less speech than this returns no voiceprint to store
MARGIN = 0.02       # two candidates this close are a tie (e.g. one person under two ids)

# Cosine thresholds accepting 1% (match) and 5% (possible) of strangers, measured with this model
# on meeting recordings across sessions, by seconds of speech and number of candidates.
_SECONDS = (0.5, 1.0, 2.0, 3.0, 6.0, 30.0)
_COUNTS = (4, 10, 25, 45)
_MATCH = ((0.46, 0.50, 0.53, 0.55), (0.51, 0.53, 0.58, 0.61), (0.55, 0.58, 0.61, 0.63),
          (0.56, 0.60, 0.62, 0.65), (0.57, 0.61, 0.64, 0.68), (0.61, 0.65, 0.70, 0.72))
_POSSIBLE = ((0.40, 0.43, 0.46, 0.48), (0.45, 0.49, 0.51, 0.53), (0.49, 0.53, 0.56, 0.58),
             (0.50, 0.54, 0.57, 0.59), (0.51, 0.55, 0.58, 0.61), (0.55, 0.59, 0.62, 0.64))
_PER_DOUBLING = 0.03  # beyond the 45 candidates measured


def thresholds(seconds: float, count: int) -> tuple[float, float]:
    """(match, possible) for this much speech against this many candidates."""
    n = math.log2(max(count, _COUNTS[0]))
    extra = _PER_DOUBLING * max(0.0, n - math.log2(_COUNTS[-1]))
    out = []
    for table in (_MATCH, _POSSIBLE):
        by_count = [float(np.interp(n, np.log2(_COUNTS), row)) for row in table]
        out.append(float(np.interp(seconds, _SECONDS, by_count)) + extra)
    return out[0], out[1]


def encode(vector) -> str:
    return base64.b64encode(np.asarray(vector, dtype="<f4").tobytes()).decode()


def decode(text) -> np.ndarray:
    """A unit vector from base64 little-endian float32. Raises ValueError."""
    if not isinstance(text, str):
        raise ValueError("embedding must be a base64 string")
    raw = base64.b64decode(text, validate=True)
    if len(raw) != DIM * 4:
        raise ValueError(f"embedding must hold {DIM} float32 values")
    v = np.frombuffer(raw, dtype="<f4").astype(np.float64)
    norm = float(np.linalg.norm(v))
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("embedding is not a usable vector")
    return v / norm


@dataclass
class Gallery:
    """Parsed candidates. `ignored` lists ids with vectors from another model."""
    ids: list[str] = field(default_factory=list)
    vectors: list[np.ndarray] = field(default_factory=list)  # per id: (k, DIM)
    ignored: list[dict] = field(default_factory=list)
    error: str | None = None  # "invalid_candidates" or "model_mismatch": nothing to compare

    @property
    def count(self) -> int:
        return len(self.ids)


def parse_candidates(value) -> Gallery:
    """[{"id": str, "embeddings": [{"model": str, "embedding": base64}]}] -> Gallery.

    Never raises: speaker identification must not fail a transcription."""
    if value is None:
        return Gallery()
    try:
        if not isinstance(value, list) or len(value) > MAX_CANDIDATES:
            raise ValueError
        g, seen, sent = Gallery(), set(), 0
        for c in value:
            cid, items = c["id"], c["embeddings"]
            if not isinstance(cid, str) or not cid or cid in seen:
                raise ValueError
            if not isinstance(items, list) or not 1 <= len(items) <= MAX_VECTORS:
                raise ValueError
            seen.add(cid)
            sent += 1
            current = [decode(i["embedding"]) for i in items if i["model"] == MODEL_ID]
            if len(current) < len(items):
                g.ignored.append({"id": cid, "vectors": len(items) - len(current)})
            if current:
                g.ids.append(cid)
                g.vectors.append(np.stack(current))
        if sent and not g.ids:
            g.error = "model_mismatch"
        return g
    except (ValueError, KeyError, TypeError):
        return Gallery(error="invalid_candidates")


def unavailable(reason: str, seconds: float = 0.0) -> dict:
    return {"status": "unavailable", "reason": reason, "speech_seconds": round(seconds, 1),
            "speaker": None, "candidates": []}


def identify(vector, seconds: float, gallery: Gallery) -> dict:
    """The result for one unit of speech (a diarized speaker, or one realtime utterance)."""
    if gallery.error:
        return unavailable(gallery.error, seconds)
    out = {"status": "unknown", "reason": None, "speech_seconds": round(seconds, 1),
           "speaker": None, "candidates": []}
    if vector is None or not gallery.count:
        if seconds < MIN_SPEECH_S:
            out.update(status="uncertain", reason="too_short")
        return out
    v = np.asarray(vector, dtype=np.float64)
    v = v / np.linalg.norm(v)
    scores = [float((m @ v).max()) for m in gallery.vectors]
    order = sorted(range(gallery.count), key=lambda i: -scores[i])
    out["candidates"] = [{"id": gallery.ids[i], "score": round(scores[i], 3)} for i in order[:3]]
    best = scores[order[0]]
    second = scores[order[1]] if len(order) > 1 else -1.0
    match, possible = thresholds(seconds, gallery.count)
    if seconds < MIN_SPEECH_S:
        out.update(status="uncertain", reason="too_short")
    elif best >= match and best - second < MARGIN:
        out.update(status="uncertain", reason="close_candidates")
    elif best >= match:
        out.update(status="matched", speaker=out["candidates"][0])
    elif best >= possible:
        out.update(status="uncertain", reason="borderline_score")
    return out


def solo_spans(turns: list[tuple[float, float, int]]) -> dict[int, list[tuple[float, float]]]:
    """Per speaker, the parts of its turns where nobody else is active."""
    events = sorted((t, d, s) for b, e, s in turns for t, d in ((b, 1), (e, -1)))
    active: dict[int, int] = {}
    out: dict[int, list[tuple[float, float]]] = {}
    prev = None
    for t, d, s in events:
        if prev is not None and t > prev and len(active) == 1:
            (only,) = active
            spans = out.setdefault(only, [])
            if spans and spans[-1][1] == prev:
                spans[-1] = (spans[-1][0], t)
            else:
                spans.append((prev, t))
        active[s] = active.get(s, 0) + d
        if not active[s]:
            del active[s]
        prev = t
    return out


def intersect(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The parts of spans `a` that lie inside spans `b` (b sorted, non-overlapping)."""
    out = []
    for s, e in a:
        out += [(max(s, x), min(e, y)) for x, y in b if min(e, y) > max(s, x)]
    return out
