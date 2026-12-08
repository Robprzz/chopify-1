"""Phrase-aware clip boundaries, duration ranges and overlap suppression.

Runs between discovery and selection. Pure Python, no network, no LLM.
It only moves clip times and drops or trims candidates; it never changes
the 0-10 score scale or the min_score threshold.

Configuration (all optional):
  ANQORA_CLIP_BOUNDARIES=0|off|false   disable (exact pre-existing behaviour)
  ANQORA_CLIP_BOUNDARIES_CONFIG=path   JSON object overriding BoundaryConfig fields

Every change is recorded as a readable string in the candidate's
``adjustments`` list, which select_candidates copies into segments.json.
"""
from dataclasses import dataclass, field, asdict
import bisect
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

ENV_SWITCH = "ANQORA_CLIP_BOUNDARIES"
ENV_CONFIG = "ANQORA_CLIP_BOUNDARIES_CONFIG"

# Mirrors video_types.FORMATS min_len/max_len. Kept here so this module does
# not import render_clips (video_types imports it) during scoring.
TYPE_DURATION_RANGES = {
    "podcast": (45.0, 180.0), "interview": (45.0, 180.0),
    "gaming": (15.0, 60.0), "livestream": (15.0, 90.0),
    "movie": (60.0, 300.0), "tutorial": (30.0, 180.0),
    "music": (15.0, 90.0), "unknown": (30.0, 120.0),
}

_TERMINAL = re.compile(r"[.!?…][\"')\]]?$")
_ABBREVIATIONS = {"sr.", "sra.", "srta.", "dr.", "dra.", "ud.", "uds.", "núm.",
                  "pág.", "prof.", "mr.", "mrs.", "ms.", "etc.", "vs.", "e.g.", "i.e."}
# Words that continue a previous clause. "so"/"entonces" are deliberately
# absent: they are normal spoken openers.
_CONTINUATIONS = {"and", "but", "or", "because", "which", "nor",
                  "y", "e", "pero", "o", "u", "porque", "que", "aunque", "sino"}
_UNFINISHED_END = {"the", "a", "an", "and", "or", "but", "because", "although",
                   "unless", "of", "to", "with", "el", "la", "del", "los", "las",
                   "de", "porque", "aunque", "pero", "mientras", "que", "y", "en", "un", "una"}


@dataclass
class BoundaryConfig:
    enabled: bool = True
    snap_tolerance: float = 4.0     # max seconds an endpoint may move
    pause_min: float = 0.45         # word gap that counts as a phrase boundary
    strong_pause: float = 1.2       # gap that counts as a sentence boundary
    lead_pad: float = 0.20          # silence kept before the first word
    tail_pad: float = 0.40          # silence kept after the last word
    pad_margin: float = 0.05        # never pad closer than this to a neighbour word
    use_type_ranges: bool = True
    duration_range: tuple = None    # global (low, high); None = no global range
    type_ranges: dict = field(default_factory=lambda: dict(TYPE_DURATION_RANGES))
    fix_duration: bool = True       # trim/extend to a phrase end before dropping
    overlap_threshold: float = 0.5  # overlap / shorter clip above this = duplicate

    def fingerprint(self):
        data = asdict(self)
        data["duration_range"] = list(self.duration_range) if self.duration_range else None
        data["type_ranges"] = {k: list(v) for k, v in sorted(self.type_ranges.items())}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]

    def range_for(self, video_type=None, preferred_len=None, length_bounds=None):
        """Duration range for refinement, or None when nothing is known.

        Order: ``length_bounds`` (the min_len/max_len discovery ran with; in
        the project pipeline they already come from the video type's format
        unless the user set them), then the type table, then the global
        ``duration_range``. With none of them, duration is not enforced, so a
        candidates.json from before this change is never cut to a guess.
        """
        asked_low, asked_high = length_bounds or (None, None)
        if asked_low is not None and asked_high is not None:
            low, high = float(asked_low), float(asked_high)
        elif self.use_type_ranges and video_type in self.type_ranges:
            low, high = self.type_ranges[video_type]
        elif self.duration_range:
            low, high = self.duration_range
        else:
            return None
        if preferred_len is not None:
            low = min(low, 0.75 * float(preferred_len))
            high = max(high, 1.25 * float(preferred_len))
        return float(low), float(high)


def load_config(overrides=None):
    """Defaults, then the JSON file named by the env var, then ``overrides``."""
    values = {}
    path = os.environ.get(ENV_CONFIG)
    if path:
        try:
            loaded = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                values.update(loaded)
        except (OSError, ValueError):
            pass
    if isinstance(overrides, dict):
        values.update(overrides)
    switch = os.environ.get(ENV_SWITCH, "").strip().lower()
    if switch in ("0", "off", "false", "no"):
        values["enabled"] = False
    known = BoundaryConfig.__dataclass_fields__
    config = BoundaryConfig(**{k: v for k, v in values.items() if k in known})
    if config.duration_range:
        config.duration_range = tuple(float(x) for x in config.duration_range)
    config.type_ranges = {str(k): (float(v[0]), float(v[1]))
                          for k, v in dict(config.type_ranges).items()}
    return config


# ------------------------------------------------------------------ words

def _token(word):
    return unicodedata.normalize("NFC", str(word.get("word", "")).strip()).casefold()


def _bare(word):
    return re.sub(r"[^\w']", "", _token(word))


def _ends_sentence(word):
    token = _token(word)
    return bool(_TERMINAL.search(token)) and token not in _ABBREVIATIONS


def _starts_lower(word):
    text = str(word.get("word", "")).strip()
    for char in text:
        if char.isalpha():
            return char.islower()
    return False


class WordIndex:
    """Precomputed phrase boundaries over a sorted word list."""

    def __init__(self, words, config, source_duration=None):
        self.words = sorted((w for w in words or []
                             if isinstance(w, dict) and "start" in w and "end" in w),
                            key=lambda w: (float(w["start"]), float(w["end"])))
        self.cfg = config
        self.starts = [float(w["start"]) for w in self.words]
        self.ends = [float(w["end"]) for w in self.words]
        last = self.ends[-1] if self.ends else 0.0
        self.duration = max(float(source_duration or 0.0), last)

    def __bool__(self):
        return bool(self.words)

    def gap_before(self, k):
        return float("inf") if k == 0 else self.starts[k] - self.ends[k - 1]

    def gap_after(self, k):
        return (float("inf") if k >= len(self.words) - 1
                else self.starts[k + 1] - self.ends[k])

    def start_kind(self, k):
        """'sentence', 'pause', or None (not a phrase start)."""
        gap = self.gap_before(k)
        word = self.words[k]
        previous_terminal = k > 0 and _ends_sentence(self.words[k - 1])
        if gap < self.cfg.pause_min:
            # Whisper often puts a period at a segment break mid-sentence;
            # a lowercase or conjunction opener means the thought continues.
            if _bare(word) in _CONTINUATIONS or _starts_lower(word):
                return None
        if k == 0 or gap >= self.cfg.strong_pause:
            return "sentence"
        if previous_terminal:
            return "sentence"
        if gap >= self.cfg.pause_min:
            return "pause"
        return None

    def end_kind(self, k):
        word = self.words[k]
        if _bare(word) in _UNFINISHED_END or _token(word).endswith(("-", "–", "—")):
            return None
        gap = self.gap_after(k)
        if k == len(self.words) - 1 or gap >= self.cfg.strong_pause:
            return "sentence"
        if _ends_sentence(word):
            following = self.words[k + 1]
            if gap < self.cfg.pause_min and (_starts_lower(following)
                                             or _bare(following) in _CONTINUATIONS):
                return None
            return "sentence"
        if gap >= self.cfg.pause_min:
            return "pause"
        return None

    def first_word_at(self, t):
        """Index of the first word that is not cut by a start at ``t``."""
        return bisect.bisect_left(self.starts, t - 0.05)

    def last_word_before(self, t):
        return bisect.bisect_right(self.ends, t + 0.05) - 1

    def pad_start(self, k):
        room = self.gap_before(k) - self.cfg.pad_margin
        pad = max(0.0, min(self.cfg.lead_pad, room))
        return max(0.0, self.starts[k] - pad)

    def pad_end(self, k):
        room = self.gap_after(k) - self.cfg.pad_margin
        pad = max(0.0, min(self.cfg.tail_pad, room))
        end = self.ends[k] + pad
        return min(end, self.duration) if self.duration else end


_RANK = {"sentence": 0, "pause": 1}
_LABEL = {"sentence": "comienzo de frase", "pause": "pausa"}
_END_LABEL = {"sentence": "cierre de frase", "pause": "pausa"}


def _snap_start(index, start, notes):
    cfg = index.cfg
    k0 = index.first_word_at(start)
    if k0 >= len(index.words):
        return None
    cut_word = k0 > 0 and index.ends[k0 - 1] > start + 0.05
    kind = index.start_kind(k0)
    if kind is not None and not cut_word:
        return k0
    lo = bisect.bisect_left(index.starts, start - cfg.snap_tolerance)
    hi = bisect.bisect_right(index.starts, start + cfg.snap_tolerance)
    options = []
    for k in range(lo, hi):
        found = index.start_kind(k)
        if found is None:
            continue
        shift = index.starts[k] - start
        # Moving earlier adds context; moving later drops it. Prefer earlier.
        cost = abs(shift) * (1.0 if shift <= 0 else 1.5)
        options.append((_RANK[found], cost, k, found))
    if not options:
        notes.append(f"sin comienzo de frase a ±{cfg.snap_tolerance:g} s; inicio sin mover")
        return k0
    _, _, k, found = min(options)
    shift = index.starts[k] - index.starts[k0]
    if k != k0:
        direction = "atrás" if shift < 0 else "adelante"
        notes.append(f"inicio movido {abs(shift):.1f} s {direction} al {_LABEL[found]}")
    return k


def _snap_end(index, end, first, notes):
    cfg = index.cfg
    j0 = index.last_word_before(end)
    if j0 < first:
        return None
    cut_word = j0 + 1 < len(index.words) and index.starts[j0 + 1] < end - 0.05
    kind = index.end_kind(j0)
    if kind is not None and not cut_word:
        return j0
    lo = max(first, bisect.bisect_left(index.ends, end - cfg.snap_tolerance))
    hi = bisect.bisect_right(index.ends, end + cfg.snap_tolerance)
    options = []
    for j in range(lo, hi):
        found = index.end_kind(j)
        if found is None:
            continue
        shift = index.ends[j] - end
        # Moving later finishes the thought; moving earlier may cut it.
        cost = abs(shift) * (1.0 if shift >= 0 else 1.25)
        options.append((_RANK[found], cost, j, found))
    if not options:
        notes.append(f"sin cierre de frase a ±{cfg.snap_tolerance:g} s; final sin mover")
        return j0
    _, _, j, found = min(options)
    shift = index.ends[j] - index.ends[j0]
    if j != j0:
        direction = "adelante" if shift > 0 else "atrás"
        notes.append(f"final movido {abs(shift):.1f} s {direction} al {_END_LABEL[found]}")
    return j


def _fit_duration(index, k, j, low, high, notes):
    """Trim or extend the end to a phrase end inside [low, high]."""
    start = index.pad_start(k)
    duration = index.pad_end(j) - start
    if low - 1e-9 <= duration <= high + 1e-9:
        return j
    if not index.cfg.fix_duration:
        return None
    limit = bisect.bisect_right(index.starts, start + high + 1.0)
    ends = [m for m in range(k, limit) if index.end_kind(m) is not None]
    inside = [m for m in ends if low - 1e-9 <= index.pad_end(m) - start <= high + 1e-9]
    if not inside:
        return None
    if duration < low:
        chosen = inside[0]                      # shortest extension
        notes.append(f"duración {duration:.1f} s < {low:g} s: final extendido "
                     f"{index.ends[chosen] - index.ends[j]:.1f} s hasta el siguiente cierre")
    else:
        chosen = inside[-1]                     # smallest trim
        notes.append(f"duración {duration:.1f} s > {high:g} s: final recortado "
                     f"{index.ends[j] - index.ends[chosen]:.1f} s a un cierre anterior")
    return chosen


def refine_candidate(index, candidate, low, high):
    """Return (record or None, drop_reason)."""
    record = dict(candidate)
    notes = list(record.get("adjustments") or [])
    start, end = float(record["start"]), float(record["end"])
    k = _snap_start(index, start, notes)
    if k is None:
        return None, "sin palabras después del inicio"
    j = _snap_end(index, end, k, notes)
    if j is None or j < k:
        return None, "sin palabras dentro del clip"
    fitted = _fit_duration(index, k, j, low, high, notes)
    if fitted is None:
        duration = index.pad_end(j) - index.pad_start(k)
        return None, f"duración {duration:.1f} s fuera de {low:g}-{high:g} s"
    j = fitted
    new_start, new_end = index.pad_start(k), index.pad_end(j)
    lead = index.starts[k] - new_start
    tail = new_end - index.ends[j]
    if lead < index.cfg.lead_pad - 1e-6 or tail < index.cfg.tail_pad - 1e-6:
        notes.append(f"colchón de silencio {lead:.2f} s antes / {tail:.2f} s después"
                     " (limitado por palabras vecinas o bordes del audio)")
    else:
        notes.append(f"colchón de silencio {lead:.2f} s antes / {tail:.2f} s después")
    record["start"] = round(new_start, 2)
    record["end"] = round(new_end, 2)
    record["duration"] = round(record["end"] - record["start"], 2)
    record["text"] = " ".join(str(w["word"]).strip() for w in index.words[k:j + 1])
    record["adjustments"] = notes
    return record, None


def overlap_ratio(first, second):
    overlap = max(0.0, min(first["end"], second["end"]) - max(first["start"], second["start"]))
    shorter = min(first["end"] - first["start"], second["end"] - second["start"])
    return overlap / shorter if shorter > 0 else 0.0


def suppress_overlaps(records, threshold):
    """Greedy non-maximum suppression: keep the higher score, drop the rest."""
    ranked = sorted(records, key=lambda r: (-float(r.get("overall", 0.0)),
                                            r["start"], r["end"]))
    kept, dropped = [], []
    for record in ranked:
        clash = next((other for other in kept
                      if overlap_ratio(record, other) > threshold + 1e-9), None)
        if clash is None:
            kept.append(record)
        else:
            dropped.append((record, f"solapa {overlap_ratio(record, clash):.0%} con "
                                    f"{clash['start']:.1f}-{clash['end']:.1f} s de mayor puntuación"))
    for record in kept:
        same_moment = sum(1 for other, _ in dropped
                          if overlap_ratio(record, other) > threshold + 1e-9)
        if same_moment:
            record["adjustments"] = list(record.get("adjustments") or []) + [
                f"{same_moment} candidato(s) casi duplicado(s) descartado(s)"]
    kept.sort(key=lambda r: (r["start"], r["end"]))
    return kept, dropped


def refine_candidates(candidates, words, config=None, *, source_duration=None,
                      video_type=None, preferred_len=None, length_bounds=None):
    """Snap, fit and deduplicate candidates. Returns (records, stats)."""
    config = config or load_config()
    if not config.enabled:
        return list(candidates), {"enabled": False}
    bounds = config.range_for(video_type, preferred_len, length_bounds)
    low, high = bounds if bounds else (0.0, float("inf"))
    index = WordIndex(words, config, source_duration)
    refined, drops = [], []
    for candidate in candidates:
        if index and candidate.get("seed_kind", "sentence") == "sentence":
            record, reason = refine_candidate(index, candidate, low, high)
            if record is None:
                drops.append(reason)
                continue
            refined.append(record)
        else:
            refined.append(dict(candidate))
    kept, overlapped = suppress_overlaps(refined, config.overlap_threshold)
    stats = {
        "enabled": True,
        "config": config.fingerprint(),
        "duration_range": list(bounds) if bounds else None,
        "video_type": video_type or "unknown",
        "input": len(candidates),
        "kept": len(kept),
        "dropped_duration": sum(1 for r in drops if r.startswith("duración")),
        "dropped_other": sum(1 for r in drops if not r.startswith("duración")),
        "dropped_overlap": len(overlapped),
    }
    return kept, stats
