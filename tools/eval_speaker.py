"""Reproducible evaluation of the active-speaker camera ("Hablante activo").

Synthetic set (default): two drawn faces at fixed positions whose mouths open
and close following a scripted dialogue, with sensor noise, head motion of the
listener, overlap, short interjections, an occluded face and silence. The face
boxes come from the known geometry (the detector is not under test); mouth
activity is measured from the decoded pixels exactly as in the render.

Real cases: ``--cases cases.json`` with the schema of
``tools/eval_speaker_cases.example.json``. Real cases use the installed
detector (YuNet beside the workdir, otherwise Haar).

    python tools/eval_speaker.py [--out report.json] [--cases cases.json --workdir DIR]
"""
import argparse
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import render_clips  # noqa: E402
import smart_camera  # noqa: E402
import speaker  # noqa: E402

W, H, FPS = 640, 360, 25
FACES = (180, 460)
FACE_W, FACE_H, FACE_Y = 110, 140, 110


def words_for(turns, seed):
    rng = random.Random(seed)
    words = []
    for a, b, _slot in turns:
        t = a
        while t < b - .12:
            length = min(rng.uniform(.18, .42), b - t)
            words.append({"word": "x", "start": round(t, 3), "end": round(t + length, 3)})
            t += length + rng.uniform(.03, .12)
    return sorted(words, key=lambda w: w["start"])


def synthesize(path, case, seed=7):
    """Write a 640×360 H.264 file with two animated faces; return the oracle detector."""
    rng = np.random.default_rng(seed)
    duration, turns = case["duration"], case["turns"]
    absent = case.get("absent", [])
    nods = case.get("nods", True)
    texture = [rng.integers(-14, 14, (FACE_H, FACE_W)).astype(np.int16) for _ in FACES]
    background = np.tile(np.linspace(40, 120, W, dtype=np.int16), (H, 1))
    phases = [rng.uniform(0, 6.28, 4) for _ in FACES]
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", f"{duration:.3f}",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-shortest", str(path)]
    child = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for index in range(int(round(duration * FPS))):
        t = index / FPS
        frame = background.copy()
        for slot, cx in enumerate(FACES):
            if any(a <= t < b and k == slot for a, b, k in absent):
                frame[FACE_Y - 10:FACE_Y + FACE_H + 10, cx - FACE_W // 2 - 10:cx + FACE_W // 2 + 10] = 25
                continue
            talking = any(a <= t < b and k == slot for a, b, k in turns)
            p = phases[slot]
            # Head motion: everyone sways a little; the listener nods more.
            dy = 2 * math.sin(2 * math.pi * .4 * t + p[0])
            dx = 1.5 * math.sin(2 * math.pi * .25 * t + p[1])
            if nods and not talking:
                dy += 4 * max(0., math.sin(2 * math.pi * .9 * t + p[2]))
            x0, y0 = int(round(cx - FACE_W / 2 + dx)), int(round(FACE_Y + dy))
            patch = np.full((FACE_H, FACE_W), 170, dtype=np.int16) + texture[slot]
            yy, xx = np.ogrid[:FACE_H, :FACE_W]
            inside = ((xx - FACE_W / 2) / (FACE_W / 2)) ** 2 + ((yy - FACE_H / 2) / (FACE_H / 2)) ** 2 <= 1
            for ex in (FACE_W * .32, FACE_W * .68):
                patch[((xx - ex) ** 2 + (yy - FACE_H * .38) ** 2) <= 36] = 40
            opening = 0.
            if talking:
                # Syllable rate 3.4–5 Hz: the phase integrates the instantaneous frequency.
                syllable = .5 + .5 * math.sin(2 * math.pi * (4.2 * t - .8 * math.cos(t + p[3])) + p[3])
                opening = syllable ** 1.5
            mouth_h = 2.5 + 15 * opening
            mouth = ((xx - FACE_W / 2) / 20) ** 2 + ((yy - FACE_H * .74) / mouth_h) ** 2 <= 1
            patch[mouth] = 35
            region = frame[y0:y0 + FACE_H, x0:x0 + FACE_W]
            region[inside] = patch[inside]
        if case.get("ticker"):
            # A moving block keeps whole-frame motion visible after downscaling.
            left = int(t * 200) % (W - 160)
            frame[0:100, left:left + 160] = 230
        noisy = np.clip(frame + rng.normal(0, 2.2, frame.shape), 0, 255).astype(np.uint8)
        child.stdin.write(noisy.tobytes())
    child.stdin.close()
    if child.wait() != 0:
        raise RuntimeError("FFmpeg no pudo crear el video sintético.")

    jitter = random.Random(seed)

    def detect(_frame, t):
        boxes = []
        for slot, cx in enumerate(FACES):
            if any(a <= t < b and k == slot for a, b, k in absent):
                continue
            boxes.append(((cx - FACE_W / 2 + jitter.uniform(-3, 3), FACE_Y + jitter.uniform(-3, 3),
                           FACE_W, FACE_H), None, .9))
        return boxes
    return detect


def held_truth(turns, duration, step=.05):
    """Ground truth sampled: single speaker, or held previous speaker in silence/overlap."""
    samples, current = [], None
    first = min(turns, key=lambda x: x[0])[2] if turns else None
    for i in range(int(duration / step)):
        t = i * step
        active = {k for a, b, k in turns if a <= t < b}
        if len(active) == 1:
            current = next(iter(active))
        samples.append((t, active, current if current is not None else first))
    return samples


def score(attribution, turns, duration):
    truth = held_truth(turns, duration)

    def active_at(t):
        return next((k for a, b, k in attribution.segments if a <= t < b), None)
    single = [(t, next(iter(active))) for t, active, _ in truth if len(active) == 1]
    voiced = sum(active_at(t) == k for t, k in single) / len(single) if single else None
    total = sum(active_at(t) == held for t, _, held in truth) / len(truth) if truth else None
    switches = [item for item in attribution.switches if item["t"] > 0]
    spurious = 0
    for item in switches:
        window = [held for t, _, held in truth if item["t"] <= t < item["t"] + 1.5]
        if not window or sum(held == item["to"] for held in window) < len(window) / 2:
            spurious += 1
    return {"correct_voiced_pct": None if voiced is None else round(100 * voiced, 1),
            "correct_total_pct": None if total is None else round(100 * total, 1),
            "switches": len(switches), "spurious_switches": spurious}


SYNTHETIC = [
    {"name": "alternancia", "duration": 16, "turns": [[0.3, 4, 0], [4.2, 8.5, 1], [8.7, 12, 0], [12.2, 16, 1]]},
    {"name": "solapamiento", "duration": 14,
     "turns": [[0.3, 5, 0], [4.2, 9.5, 1], [9.0, 14, 0]]},
    {"name": "interjeccion_corta", "duration": 12,
     "turns": [[0.3, 6, 0], [3.0, 3.45, 1], [4.6, 4.95, 1], [6.3, 12, 1]]},
    {"name": "rostro_ausente", "duration": 14,
     "turns": [[0.3, 5, 0], [5.3, 10, 1], [10.2, 14, 0]], "absent": [[6, 9, 1]]},
    {"name": "rostro_ausente_mientras_otro_habla", "duration": 12,
     "turns": [[0.3, 6, 0], [6.3, 12, 1]], "absent": [[1, 5, 1]]},
    {"name": "un_solo_hablante", "duration": 10, "turns": [[0.3, 9.7, 1]]},
    {"name": "turnos_rapidos_1s", "duration": 10,
     "turns": [[0.3, 1.3, 0], [1.4, 2.4, 1], [2.5, 3.5, 0], [3.6, 4.6, 1], [4.7, 5.7, 0], [5.8, 6.8, 1],
               [6.9, 7.9, 0], [8.0, 9.8, 1]]},
    {"name": "sin_voz", "duration": 8, "turns": []},
    # Slot 2 is off screen: voice-over while both visible mouths stay closed.
    {"name": "voz_en_off", "duration": 10, "turns": [[0.3, 4.5, 2], [4.8, 9.7, 2]]},
    {"name": "sin_cabeceo_oyente", "duration": 12, "nods": False,
     "turns": [[0.3, 4, 0], [4.2, 8, 1], [8.2, 12, 0]]},
]


def run_synthetic(directory, seed=7):
    results = []
    for case in SYNTHETIC:
        path = Path(directory) / f"{case['name']}.mp4"
        detect = synthesize(path, case, seed)
        words = words_for(case["turns"], f"{case['name']}-{seed}" if seed != 7 else case["name"])
        pairs = tuple(x / W for x in FACES)
        began = time.monotonic()
        track = render_clips.detect_speakers(path, 0, case["duration"], W, directory, pairs, 60, detect=detect)
        analysis = time.monotonic() - began
        attribution = speaker.decide(track, speaker.voice_intervals(words, 0, case["duration"]), case["duration"])
        crop = render_clips.crop_for(W, H, 1080, 1920)[0]
        framing = (smart_camera.plan(speaker.observations(attribution, track, pairs, W), W, crop, case["duration"])
                   if attribution.reliable else None)
        results.append({"case": case["name"], "duration": case["duration"], "reliable": attribution.reliable,
                        "reason": attribution.reason, **score(attribution, case["turns"], case["duration"]),
                        "face_scores": attribution.scores, "dominance": attribution.dominance,
                        "ignored": attribution.ignored,
                        "switch_log": attribution.switches,
                        "crop_peak_speed": framing.peak_speed if framing else None,
                        "analysis_seconds": round(analysis, 3),
                        "analysis_seconds_per_minute": round(analysis * 60 / case["duration"], 2)})
    return results


def run_real(cases_path, workdir):
    cases = json.loads(Path(cases_path).read_text(encoding="utf-8"))
    results = []
    for case in cases:
        video, start, duration = case["video"], float(case.get("start", 0)), float(case["duration"])
        words = case["words"]
        if isinstance(words, str):
            words = json.loads(Path(words).read_text(encoding="utf-8"))
        width = render_clips.ffprobe_dims(video)[0]
        pairs = case.get("pairs")
        if not pairs:
            plan = smart_camera.plan(render_clips.detect_track(video, start, duration, width, workdir, False),
                                     width, width // 3, duration)
            pairs = plan.pairs
        if not pairs:
            results.append({"case": case["name"], "reliable": False, "reason": "sin dos rostros estables"})
            continue
        track = render_clips.detect_speakers(video, start, duration, width, workdir, tuple(pairs), 600)
        attribution = speaker.decide(track, speaker.voice_intervals(words, start, start + duration), duration)
        results.append({"case": case["name"], "reliable": attribution.reliable, "reason": attribution.reason,
                        **score(attribution, case.get("turns", []), duration), "detector": track.get("detector"),
                        "switch_log": attribution.switches, "analysis_seconds": track.get("seconds")})
    return results


def table(results):
    lines = ["| Caso | Fiable | % voz correcto | % total correcto | Cambios | Espurios | Análisis s/min |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for r in results:
        lines.append(f"| {r['case']} | {'sí' if r['reliable'] else 'no: ' + r['reason']} | "
                     f"{r.get('correct_voiced_pct')} | {r.get('correct_total_pct')} | {r.get('switches')} | "
                     f"{r.get('spurious_switches')} | {r.get('analysis_seconds_per_minute', '')} |")
    return "\n".join(lines)


def summary(name, items):
    def values(key):
        return [item[key] for item in items if item.get(key) is not None]
    voiced = values("correct_voiced_pct")
    return {"case": name, "runs": len(items), "reliable_runs": sum(item["reliable"] for item in items),
            "correct_voiced_mean": round(sum(voiced) / len(voiced), 1) if voiced else None,
            "correct_voiced_min": min(voiced) if voiced else None,
            "switches": values("switches"), "spurious_total": sum(values("spurious_switches")),
            "reasons": sorted({item["reason"] for item in items})}


def summary_table(results, seeds):
    lines = [f"Semillas: {', '.join(map(str, seeds))}",
             "| Caso | Fiable (corridas) | % voz correcto media / mín | Cambios por corrida | Espurios totales | Razones |",
             "| --- | ---: | ---: | --- | ---: | --- |"]
    for r in results:
        lines.append(f"| {r['case']} | {r['reliable_runs']}/{r['runs']} | {r['correct_voiced_mean']} / "
                     f"{r['correct_voiced_min']} | {r['switches']} | {r['spurious_total']} | {'; '.join(r['reasons'])} |")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--cases")
    ap.add_argument("--workdir", default=".")
    ap.add_argument("--seed", type=int, default=7, help="semilla del video sintético")
    ap.add_argument("--seeds", type=int, nargs="+", help="varias semillas: resumen por caso")
    args = ap.parse_args()
    if args.cases:
        results = run_real(args.cases, args.workdir)
    elif args.seeds:
        runs = {}
        for seed in args.seeds:
            with tempfile.TemporaryDirectory(prefix="anqora-speaker-eval-") as directory:
                work = Path(directory) / "work"
                work.mkdir()
                for item in run_synthetic(work, seed):
                    runs.setdefault(item["case"], []).append(item)
        results = [summary(name, items) for name, items in runs.items()]
        print(summary_table(results, args.seeds))
        if args.out:
            Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        return
    else:
        with tempfile.TemporaryDirectory(prefix="anqora-speaker-eval-") as directory:
            work = Path(directory) / "work"
            work.mkdir()
            results = run_synthetic(work, args.seed)
    print(table(results))
    if args.out:
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
