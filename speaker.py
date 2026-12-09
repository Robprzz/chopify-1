"""Active-speaker attribution for vertical framing.

Local and CPU only: mouth-region motion sampled at low resolution is correlated
with the voiced intervals of the Whisper words. There is no biometric identity:
each "slot" is one of two verified, stable on-screen positions.
"""
from dataclasses import dataclass, field
from bisect import bisect_left
import math

import numpy as np


VERSION = 1
SAMPLE_FPS = 10
DEFAULTS = {"min_dwell": 1.5, "min_turn": .8, "margin": .15, "window": .6, "bridge": .5}
# Minimum separation (normalized activity, speech minus silence) of the most active face.
SCORE_MIN = .1
# Raw mouth activity of the framed face over the other one during voice.
DOMINANCE_MIN = 1.5
PATCH = (32, 16)


def voice_intervals(words, start, end, join=.25):
    """Clip-relative voiced intervals from timed words, merging short gaps."""
    spans = []
    for word in words or ():
        try:
            a, b = float(word["start"]), float(word["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(a) and math.isfinite(b)) or b <= start or a >= end or b <= a:
            continue
        spans.append((max(a, start) - start, min(b, end) - start))
    merged = []
    for a, b in sorted(spans):
        if merged and a - merged[-1][1] <= join:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def voiced(times, intervals):
    times = np.asarray(times, dtype=float)
    mask = np.zeros(len(times), dtype=bool)
    for a, b in intervals:
        mask |= (times >= a) & (times < b)
    return mask


def regions(box, landmarks=None):
    """Mouth and upper-face reference rectangles (x0, y0, x1, y1)."""
    x, y, w, h = map(float, box)
    if landmarks is not None and len(landmarks) >= 10:
        # YuNet order: right eye, left eye, nose tip, right and left mouth corners.
        (rx, ry), (lx, ly) = landmarks[6:8], landmarks[8:10]
        cx, cy = (rx + lx) / 2, (ry + ly) / 2
        half = max(abs(lx - rx) * .8, w * .18)
        mouth = (cx - half, cy - half * .55, cx + half, cy + half * .65)
    else:
        mouth = (x + w * .25, y + h * .62, x + w * .75, y + h * .95)
    upper = (x + w * .2, y + h * .15, x + w * .8, y + h * .45)
    return mouth, upper


def _patch(gray, rect):
    height, width = gray.shape[:2]
    x0, y0, x1, y1 = (int(round(v)) for v in rect)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(width, x1), min(height, y1)
    if x1 - x0 < 4 or y1 - y0 < 3:
        return None
    import cv2
    return cv2.resize(gray[y0:y1, x0:x1], PATCH, interpolation=cv2.INTER_AREA).astype(np.float32)


def activity(previous, current, box, landmarks=None):
    """Mouth change between two grayscale frames, minus head/camera motion."""
    if previous is None:
        return None
    mouth, upper = regions(box, landmarks)
    values = []
    for rect in (mouth, upper):
        a, b = _patch(previous, rect), _patch(current, rect)
        if a is None or b is None:
            return None
        values.append(float(np.mean(np.abs(b - a))))
    return max(0., values[0] - .6 * values[1])


class Meter:
    """Accumulate per-slot activity from frames and slot boxes."""

    def __init__(self, slots=2):
        self.slots = slots
        self.times, self.previous = [], None
        self.activity = [[] for _ in range(slots)]
        self.centers = [[] for _ in range(slots)]

    def add(self, t, gray, boxes):
        """boxes: per slot (box, landmarks) or None, in frame coordinates."""
        self.times.append(round(float(t), 4))
        for slot in range(self.slots):
            item = boxes[slot] if slot < len(boxes) else None
            if item is None:
                self.activity[slot].append(None)
                self.centers[slot].append(None)
                continue
            box, landmarks = item
            value = activity(self.previous, gray, box, landmarks)
            self.activity[slot].append(None if value is None else round(value, 4))
            self.centers[slot].append(round(float(box[0]) + float(box[2]) / 2, 2))
        self.previous = gray

    def track(self, scale=1.):
        return {"version": VERSION, "fps": SAMPLE_FPS, "times": self.times, "activity": self.activity,
                "centers": [[None if c is None else round(c * scale, 2) for c in row] for row in self.centers]}


def assign(boxes, pairs, width, tolerance=.12):
    """Map detections (box, landmarks, score) to the two stable positions."""
    chosen = [None, None]
    best = [-1., -1.]
    for box, landmarks, score in boxes:
        center = (float(box[0]) + float(box[2]) / 2) / width
        slot = min((0, 1), key=lambda i: abs(center - pairs[i]))
        if abs(center - pairs[slot]) <= tolerance and score > best[slot]:
            chosen[slot], best[slot] = (box, landmarks), score
    return chosen


def _smooth(values, size):
    """Centered moving mean ignoring missing samples (NaN)."""
    valid = ~np.isnan(values)
    filled = np.where(valid, values, 0.)
    kernel = np.ones(max(1, size))
    total = np.convolve(filled, kernel, "same")
    count = np.convolve(valid.astype(float), kernel, "same")
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(count >= max(1, size / 3), total / np.maximum(count, 1), np.nan)


@dataclass
class Attribution:
    segments: list
    switches: list
    scores: list
    voice_fraction: float
    decided_fraction: float
    reliable: bool
    reason: str
    ignored: dict = field(default_factory=dict)
    dominance: float | None = None

    def metrics(self):
        return {"version": VERSION, "segments": [[round(a, 3), round(b, 3), k] for a, b, k in self.segments],
                "switches": self.switches, "face_scores": self.scores, "voice_fraction": self.voice_fraction,
                "decided_fraction": self.decided_fraction, "dominance": self.dominance,
                "reliable": self.reliable, "reason": self.reason, "ignored": self.ignored}


def normalized(track, voice, window):
    """Activity above each face's rest level, on a shared bounded scale.

    The rest level comes from silence when available (mouths closed), otherwise
    from a low percentile. Each face is scaled by its own range, floored at half
    the widest range so a silent face's noise is not inflated into speech.
    """
    fps = float(track.get("fps") or SAMPLE_FPS)
    rows, rests, ranges = [], [], []
    for row in track["activity"]:
        raw = np.array([np.nan if v is None else float(v) for v in row], dtype=float)
        present = ~np.isnan(raw)
        quiet = raw[~voice & present]
        values = raw[present]
        rest = (float(np.median(quiet)) if len(quiet) >= 8 else
                float(np.percentile(values, 20)) if len(values) else 0.)
        rows.append(raw)
        rests.append(rest)
        ranges.append(float(np.percentile(values, 90)) - rest if len(values) else 0.)
    floor = max(max(ranges, default=0.) * .5, 1e-3)
    return [_smooth((raw - rest) / max(spread, floor), int(round(window * fps)))
            for raw, rest, spread in zip(rows, rests, ranges)]


def labels(track, intervals, window=DEFAULTS["window"], margin=DEFAULTS["margin"]):
    """Per-sample speaker label (0, 1 or None) and the normalized margin."""
    times = np.asarray(track["times"], dtype=float)
    voice = voiced(times, intervals)
    scored = normalized(track, voice, window)
    scores = []
    for z in scored:
        speech, silence = z[voice & ~np.isnan(z)], z[~voice & ~np.isnan(z)]
        scores.append(None if not len(speech) else
                      round(float(np.mean(speech) - (np.mean(silence) if len(silence) else 0.)), 3))
    result, gaps = [], []
    for i in range(len(times)):
        a, b = scored[0][i], scored[1][i]
        if not voice[i] or (math.isnan(a) and math.isnan(b)):
            result.append(None)
            gaps.append(0.)
        elif math.isnan(a) or math.isnan(b):
            # One position occluded: credit the visible one only on clear activity.
            visible, value = (1, b) if math.isnan(a) else (0, a)
            result.append(visible if value >= margin * 2 else None)
            gaps.append(float(value) if value >= margin * 2 else 0.)
        else:
            gap = float(a - b)
            result.append(0 if gap >= margin else 1 if gap <= -margin else None)
            gaps.append(abs(gap))
    return times, voice, result, gaps, scores


def decide(track, intervals, duration, **options):
    """Hysteresis over per-sample labels: dwell, short turns and margin."""
    params = {**DEFAULTS, **{k: v for k, v in options.items() if v is not None}}
    times, voice, result, gaps, scores = labels(track, intervals, params["window"], params["margin"])
    step = 1 / float(track.get("fps") or SAMPLE_FPS)
    runs = []
    for t, label, gap in zip(times, result, gaps):
        if label is None:
            continue
        if runs and runs[-1]["slot"] == label and t - runs[-1]["end"] <= params["bridge"] + step / 2:
            runs[-1]["end"] = t + step
            runs[-1]["gaps"].append(gap)
        else:
            runs.append({"slot": label, "start": float(t), "end": float(t) + step, "gaps": [gap]})
    switches, segments = [], []
    current, since = None, 0.
    ignored = {"short": 0, "dwell": 0}
    for run in runs:
        length = run["end"] - run["start"]
        score = round(float(np.mean(run["gaps"])), 3)
        if length < params["min_turn"]:
            ignored["short"] += run["slot"] != current
            continue
        if current is None:
            current, since = run["slot"], 0.
            switches.append({"t": 0., "to": current, "score": score,
                             "reason": f"primer hablante (voz desde {run['start']:.2f} s)"})
            continue
        if run["slot"] == current:
            continue
        at = max(run["start"], since + params["min_dwell"])
        # A cut delayed by the dwell must still leave a full turn on screen.
        if run["end"] - at < params["min_turn"]:
            ignored["dwell"] += 1
            continue
        current, since = run["slot"], at
        switches.append({"t": round(at, 3), "to": current, "score": score,
                         "reason": f"turno de {length:.2f} s con margen {score:.2f}"
                         + (" (retrasado por permanencia mínima)" if at > run["start"] else "")})
    for index, item in enumerate(switches):
        end = switches[index + 1]["t"] if index + 1 < len(switches) else duration
        if end > item["t"]:
            segments.append((item["t"], end, item["to"]))
    voiced_count = int(voice.sum())
    decided = sum(1 for label in result if label is not None)
    voice_fraction = round(voiced_count / len(times), 3) if len(times) else 0.
    decided_fraction = round(decided / voiced_count, 3) if voiced_count else 0.
    separated = max((s for s in scores if s is not None), default=0.)
    dominance = dominant(track, times, voice, segments)
    reason = ("sin voz suficiente" if voice_fraction < .2 else
              "sin muestras de boca" if not len(times) else
              "sin hablante decidido" if not switches else
              "atribución débil" if decided_fraction < .35 or separated < SCORE_MIN else
              "la boca elegida no domina durante la voz" if dominance is not None and dominance < DOMINANCE_MIN else
              "turnos más rápidos que la permanencia mínima" if ignored["dwell"] >= max(2, len(switches)) else None)
    return Attribution(segments, switches, scores, voice_fraction, decided_fraction, reason is None,
                       reason or "hablante atribuido", ignored, dominance)


def dominant(track, times, voice, segments):
    """Raw (unnormalized) mouth activity of the framed face over the other one.

    Normalization hides absolute scale: two mouths at rest look alike after it.
    In a real dialogue the framed mouth moves several times more than the other.
    """
    active = other = 0.
    rows = track["activity"]
    for i, t in enumerate(times):
        if not voice[i]:
            continue
        slot = next((k for a, b, k in segments if a <= t < b), None)
        if slot is None or rows[slot][i] is None or rows[1 - slot][i] is None:
            continue
        active += rows[slot][i]
        other += rows[1 - slot][i]
    if not active and not other:
        return None
    return round((active + 1e-6) / (other + 1e-6), 3)


def observations(attribution, track, pairs, width):
    """Crop observations: the active slot only, with a hard cut at each switch."""
    times = track["times"]
    centers = track["centers"]
    fallback = [p * width for p in pairs]
    cuts = {round(item["t"], 3) for item in attribution.switches if item["t"] > 0}
    stamps = sorted({round(float(t), 3) for t in times} | cuts)
    result = []
    for t in stamps:
        slot = next((k for a, b, k in attribution.segments if a <= t < b), attribution.segments[-1][2])
        index = None
        if times:
            near = bisect_left(times, t)
            index = min((i for i in (near - 1, near) if 0 <= i < len(times)), key=lambda i: abs(times[i] - t))
        value = centers[slot][index] if index is not None and abs(times[index] - t) <= .15 else None
        # Positions are verified stable; a missing detection keeps the slot's position.
        if value is None or abs(value - fallback[slot]) > width * .12:
            value = fallback[slot]
        result.append((t, [value], t in cuts))
    return result
