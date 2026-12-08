"""Reproducible clip-boundary evaluation over tests/clip_eval/cases/*.json.

Runs each case twice through the selection path:
  before: current behaviour (boundary refinement disabled)
  after:  clip_boundaries enabled with the default (or --config) settings
and reports, per clip: start, end, duration, and whether it starts at a
phrase start, ends at a phrase close, sits in the duration range, and has no
near-duplicate. Expected moments (if listed) are matched for recall, which is
the hook for measuring problem 3 (weak fragment chosen) later.

No network, no Ollama, no media. Usage:
  python tools/eval_clips.py [--cases DIR] [--json OUT] [--config FILE]
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import clip_boundaries as cb  # noqa: E402
import score_clips  # noqa: E402

DEFAULT_CASES = ROOT / "tests" / "clip_eval" / "cases"


def build_words(case):
    if case.get("words"):
        return sorted(case["words"], key=lambda w: (w["start"], w["end"]))
    step = float(case.get("word_step", 0.4))
    length = round(step * 0.75, 3)
    t = float(case.get("word_offset", 0.0))
    words = []
    for _ in range(int(case.get("repeat", 1))):
        for line in case["script"]:
            for token in line["text"].split():
                words.append({"word": token, "start": round(t, 3), "end": round(t + length, 3)})
                t += step
            t += float(line.get("gap_after", 0.0))
    return words


def candidates_for(case, words):
    if case["candidates"] == "discover":
        sentences = score_clips.sentenceize(words)
        found, _ = score_clips.discover_candidates(
            sentences, case.get("min_len", 15), case.get("max_len", 300),
            preferred_len=case.get("preferred_len"))
        return found
    out = []
    for item in case["candidates"]:
        record = {"seed_kind": "sentence", "hook": "case", "raw_score": item["overall"]}
        record.update(item)
        record["end"] = min(float(record["end"]), words[-1]["end"] + 0.5)
        out.append(record)
    return out


def run_case(case, enabled, config):
    words = build_words(case)
    duration = words[-1]["end"] + 0.5
    candidates = candidates_for(case, words)
    judge = cb.load_config()           # the same phrase rules judge before and after
    bounds = judge.range_for(case.get("video_type"), case.get("preferred_len"))
    low, high = bounds if bounds else (0.0, float("inf"))
    if enabled:
        candidates, _ = cb.refine_candidates(
            candidates, words, config, source_duration=duration,
            video_type=case.get("video_type"), preferred_len=case.get("preferred_len"))
    segments, _ = score_clips.select_candidates(
        candidates, min_score=float(case.get("min_score", 8.0)),
        preferred_len=case.get("preferred_len"))
    index = cb.WordIndex(words, judge, duration)
    clips = []
    for seg in segments:
        k = index.first_word_at(seg["start"])
        j = index.last_word_before(seg["end"])
        cut_start = k > 0 and index.ends[k - 1] > seg["start"] + 0.05
        cut_end = j + 1 < len(words) and index.starts[j + 1] < seg["end"] - 0.05
        clips.append({
            "start": seg["start"], "end": seg["end"], "duration": seg["duration"],
            "overall": seg["overall"],
            "starts_at_phrase": bool(k < len(words) and not cut_start
                                     and index.start_kind(k) is not None),
            "ends_at_phrase": bool(j >= 0 and not cut_end and index.end_kind(j) is not None),
            "in_range": low - 1e-6 <= seg["duration"] <= high + 1e-6,
            "adjustments": seg.get("adjustments", []),
        })
    for clip in clips:
        clip["duplicate"] = any(other is not clip and cb.overlap_ratio(clip, other) > 0.5
                                for other in clips)
    matched = 0
    for exp in case.get("expected", []):
        tol = float(exp.get("tolerance", 2.0))
        if any(abs(c["start"] - exp["start"]) <= tol and abs(c["end"] - exp["end"]) <= tol
               for c in clips):
            matched += 1
    return {"range": list(bounds) if bounds else None, "clips": clips,
            "expected": len(case.get("expected", [])), "expected_matched": matched}


def summarize(result):
    clips = result["clips"]
    n = len(clips)
    return {
        "clips": n,
        "start_ok": sum(c["starts_at_phrase"] for c in clips),
        "end_ok": sum(c["ends_at_phrase"] for c in clips),
        "range_ok": sum(c["in_range"] for c in clips),
        "duplicates": sum(c["duplicate"] for c in clips),
        "expected": f'{result["expected_matched"]}/{result["expected"]}',
    }


def evaluate(cases_dir=DEFAULT_CASES, config=None):
    config = config or cb.load_config({"enabled": True})
    report = []
    for path in sorted(Path(cases_dir).glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        report.append({"case": case["name"], "source": case.get("source", "synthetic"),
                       "before": run_case(case, False, config),
                       "after": run_case(case, True, config)})
    return report


def _fmt_clip(c):
    flags = "".join(("S" if c["starts_at_phrase"] else "s", "E" if c["ends_at_phrase"] else "e",
                     "R" if c["in_range"] else "r", "d" if c["duplicate"] else "D"))
    return f'    {c["start"]:8.2f} -> {c["end"]:8.2f}  ({c["duration"]:6.1f} s)  score {c["overall"]:.2f}  [{flags}]'


def print_report(report, verbose=True):
    print("flags: S/s start at phrase, E/e end at phrase, R/r duration in range, D/d no duplicate/duplicate")
    totals = {"before": [0, 0, 0, 0, 0], "after": [0, 0, 0, 0, 0]}
    for item in report:
        print(f'\n== {item["case"]} ({item["source"]})  range {item["after"]["range"]}')
        for side in ("before", "after"):
            s = summarize(item[side])
            t = totals[side]
            for i, key in enumerate(("clips", "start_ok", "end_ok", "range_ok", "duplicates")):
                t[i] += s[key]
            print(f'  {side:6}: clips={s["clips"]} start_ok={s["start_ok"]} end_ok={s["end_ok"]} '
                  f'range_ok={s["range_ok"]} duplicates={s["duplicates"]} expected={s["expected"]}')
            if verbose:
                for clip in item[side]["clips"][:6]:
                    print(_fmt_clip(clip))
                    if side == "after":
                        for note in clip["adjustments"]:
                            print(f"        - {note}")
                if len(item[side]["clips"]) > 6:
                    print(f'    ... {len(item[side]["clips"]) - 6} more')
    print("\nTOTAL   clips start_ok end_ok range_ok duplicates")
    for side, t in totals.items():
        print(f"{side:7} {t[0]:5} {t[1]:8} {t[2]:6} {t[3]:8} {t[4]:10}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--json", help="also write the full report here")
    parser.add_argument("--config", help="JSON file overriding BoundaryConfig fields")
    parser.add_argument("--quiet", action="store_true", help="summary lines only")
    args = parser.parse_args(argv)
    overrides = {"enabled": True}
    if args.config:
        overrides.update(json.loads(Path(args.config).read_text(encoding="utf-8")))
    report = evaluate(args.cases, cb.load_config(overrides))
    print_report(report, verbose=not args.quiet)
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
