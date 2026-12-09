"""Active-speaker camera: attribution, hysteresis, crop plan and real exports."""
import functools
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import render_clips
import smart_camera
import speaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import eval_speaker  # noqa: E402

FPS = speaker.SAMPLE_FPS


def track_from(turns, duration, occluded=(), rest=.3, talk=6.):
    """Synthetic activity: an oscillating value while a slot talks, low noise otherwise."""
    times = [round(i / FPS, 3) for i in range(int(duration * FPS))]
    rows = [[], []]
    for i, t in enumerate(times):
        for slot in (0, 1):
            if any(a <= t < b and k == slot for a, b, k in occluded):
                rows[slot].append(None)
            elif any(a <= t < b and k == slot for a, b, k in turns):
                rows[slot].append(talk * (.4 + .6 * (i % 3 != 0)))
            else:
                rows[slot].append(rest * (1 + (i * (slot + 3)) % 5 / 10))
    return {"fps": FPS, "times": times, "activity": rows,
            "centers": [[200.] * len(times), [440.] * len(times)]}


def voice(turns):
    return [(a, b) for a, b, _ in turns]


def decide(turns, duration, **options):
    return speaker.decide(track_from(turns, duration, options.pop("occluded", ())),
                          voice(options.pop("voiced", turns)), duration, **options)


def test_alternating_speakers_cut_at_turn_onsets():
    turns = [(.3, 4, 0), (4.2, 8.5, 1), (8.7, 12, 0)]
    result = decide(turns, 12)
    assert result.reliable
    assert [s["to"] for s in result.switches] == [0, 1, 0]
    assert result.switches[1]["t"] == pytest.approx(4.2, abs=.35)
    assert result.switches[2]["t"] == pytest.approx(8.7, abs=.35)
    assert all("reason" in s and "score" in s for s in result.switches)
    # Segments tile the whole clip without gaps.
    assert result.segments[0][0] == 0 and result.segments[-1][1] == 12
    assert all(a[1] == b[0] for a, b in zip(result.segments, result.segments[1:]))


def test_overlap_keeps_current_speaker_until_clear_turn():
    turns = [(.3, 5, 0), (4.2, 9.5, 1), (9.0, 14, 0)]
    result = decide(turns, 14)
    assert [s["to"] for s in result.switches] == [0, 1, 0]
    # No switch inside the overlap before the first speaker stops.
    assert result.switches[1]["t"] >= 4.6
    assert result.switches[2]["t"] >= 9.2


def test_short_interjection_is_ignored():
    turns = [(.3, 6, 0), (3.0, 3.5, 1), (6.3, 12, 1)]
    result = decide(turns, 12)
    assert [s["to"] for s in result.switches] == [0, 1]
    assert result.switches[1]["t"] == pytest.approx(6.3, abs=.35)


def test_minimum_dwell_is_configurable():
    turns = [(.3, 1.2, 0), (1.3, 2.5, 1), (2.6, 6, 0)]
    default = decide(turns, 6)
    relaxed = decide(turns, 6, min_dwell=.5)
    gaps = [b["t"] - a["t"] for a, b in zip(default.switches, default.switches[1:])]
    assert all(g >= 1.5 - 1e-6 for g in gaps)
    assert "permanencia mínima" in default.switches[-1]["reason"]
    assert relaxed.switches[-1]["t"] < default.switches[-1]["t"]


def test_single_face_and_no_voice():
    single = decide([(.3, 9.7, 1)], 10)
    assert single.reliable and [s["to"] for s in single.switches] == [1]
    silent = speaker.decide(track_from([], 8), [], 8)
    assert not silent.reliable and silent.reason == "sin voz suficiente" and not silent.segments


def test_voice_without_matching_mouths_is_rejected():
    # Voice present but both mouths at rest: voice-over or off-screen speaker.
    result = speaker.decide(track_from([], 10), [(.3, 9.7)], 10)
    assert not result.reliable


def test_occluded_face_never_receives_the_cut():
    turns = [(.3, 5, 0), (5.3, 10, 1)]
    result = decide(turns, 10, occluded=[(5, 10, 1)])
    assert all(s["to"] == 0 for s in result.switches)


def test_clip_edges():
    # A turn that starts too close to the end cannot fill the minimum turn.
    late = decide([(.3, 9.5, 0), (9.6, 10, 1)], 10)
    assert [s["to"] for s in late.switches] == [0]
    # Words outside the clip are clipped to it.
    words = [{"start": 9.5, "end": 10.4}, {"start": 10.5, "end": 11}, {"start": 14.8, "end": 15.6}]
    assert speaker.voice_intervals(words, 10, 15) == [(0., 1.), (4.8, 5.)]
    assert speaker.voice_intervals([{"start": "x"}, {"end": 1}], 0, 5) == []


def test_crop_plan_jumps_at_switches_and_holds_within_turns(tmp_path):
    turns = [(.3, 4, 0), (4.2, 8, 1)]
    track = track_from(turns, 8)
    result = speaker.decide(track, voice(turns), 8)
    observations = speaker.observations(result, track, (200 / 640, 440 / 640), 640)
    framing = smart_camera.plan(observations, 640, 202, 8)
    switch = result.switches[1]["t"]
    before = [x for t, x, _, _ in framing.points if t < switch]
    after = [x for t, x, _, _ in framing.points if t >= switch]
    assert max(before) - min(before) < 2 and max(after) - min(after) < 2
    assert abs(after[0] - before[-1]) > 200
    assert any(cut for t, _, cut, _ in framing.points if t == switch)
    smart_camera.write_commands(framing.points, 640, 202, tmp_path / "crop.cmd", 8)
    lines = (tmp_path / "crop.cmd").read_text().splitlines()
    assert not any("[expr]" in line for line in lines)


# Real exports -------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                  reason="FFmpeg and FFprobe are required")
DIALOGUE = {"name": "render", "duration": 6, "turns": [[0.3, 2.8, 0], [3.0, 5.8, 1]], "ticker": True}


@pytest.fixture
def dialogue(tmp_path, monkeypatch):
    path = tmp_path / "dialogue.mp4"
    detect = eval_speaker.synthesize(path, DIALOGUE)
    words = eval_speaker.words_for(DIALOGUE["turns"], "render")
    pairs = [(i / 5, list(eval_speaker.FACES), False) for i in range(30)]
    monkeypatch.setattr(render_clips, "detect_track", lambda *_: pairs)
    monkeypatch.setattr(render_clips, "detect_speakers",
                        functools.partial(render_clips.detect_speakers.__wrapped__
                                          if hasattr(render_clips.detect_speakers, "__wrapped__")
                                          else render_clips.detect_speakers, detect=detect))
    return path, words


def export(path, words, tmp_path, name, mode, **kwargs):
    return render_clips.render({"start": 0, "end": 6}, words, path, 640, 360, tmp_path / "work", "9:16",
                               out_dir=tmp_path / name, camera_mode=mode, timeout=90, export_profile="fast",
                               **kwargs)


@pytest.fixture(autouse=True)
def workdir(tmp_path):
    (tmp_path / "work").mkdir()


@needs_ffmpeg
def test_speaker_export_cuts_between_faces_and_passes_motion_control(dialogue, tmp_path, capsys):
    path, words = dialogue
    out = export(path, words, tmp_path, "speaker", "speaker")
    motion = smart_camera.saved_motion(out)
    assert motion["applied"] == "speaker" and "fallback" not in motion
    assert not motion["unexplained_freezes"]
    switches = motion["speaker"]["switches"]
    assert [s["to"] for s in switches] == [0, 1]
    assert switches[1]["t"] == pytest.approx(3.0, abs=.4)
    assert "Hablante activo: " in capsys.readouterr().out
    # The output really jumps: the mean column luminance changes once, sharply.
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-an", "-vf", "scale=8:16,format=gray",
                          "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    frames = [raw[i:i + 128] for i in range(0, len(raw), 128)]
    deltas = [sum(abs(a - b) for a, b in zip(x, y)) / 128 for x, y in zip(frames, frames[1:])]
    jump = max(range(len(deltas)), key=deltas.__getitem__)
    assert abs((jump + 1) / motion["actual_fps"] - switches[1]["t"]) < .1
    assert deltas[jump] > 4 * sorted(deltas)[len(deltas) // 2]


@needs_ffmpeg
def test_auto_prefers_speaker_only_with_voice(dialogue, tmp_path):
    path, words = dialogue
    assert smart_camera.saved_motion(export(path, words, tmp_path, "auto", "auto"))["applied"] == "speaker"
    silent = smart_camera.saved_motion(export(path, [], tmp_path, "silent", "auto"))
    assert silent["applied"] == "split" and "voz insuficiente" in silent["speaker"]["reason"]


@needs_ffmpeg
def test_disabled_flow_keeps_previous_behaviour(dialogue, tmp_path):
    path, words = dialogue
    for mode in ("auto", "speaker"):
        motion = smart_camera.saved_motion(export(path, words, tmp_path, f"live-{mode}", mode, allow_speaker=False))
        assert motion["applied"] == "split" and "speaker" not in motion and motion["requested"] == "auto"


@needs_ffmpeg
def test_failed_verification_falls_back_to_stable_with_logged_reason(dialogue, tmp_path, monkeypatch, capsys):
    path, words = dialogue
    calls = []

    def freeze(file, *args, **kwargs):
        calls.append(kwargs)
        return [(1, 2.4)] if len(calls) == 1 else []
    monkeypatch.setattr(smart_camera, "freeze_spans", freeze)
    motion = smart_camera.saved_motion(export(path, words, tmp_path, "fallback", "speaker"))
    assert motion["applied"] == "stable"
    assert motion["fallback"]["intervals"] == [[1, 2.4]]
    assert "Hablante activo: verificación fallida" in capsys.readouterr().err
    # The source reference was read through the speaker crop, then afresh for stable.
    assert calls[1].get("prefix", "").startswith("sendcmd=f=_crop.cmd,crop=")
    assert "prefix" not in calls[-1] or not calls[-1]["prefix"]


@needs_ffmpeg
def test_explicit_speaker_without_two_faces_uses_stable_with_reason(tmp_path, monkeypatch):
    path = tmp_path / "one.mp4"
    eval_speaker.synthesize(path, {"duration": 2, "turns": [[0, 2, 0]], "ticker": True})
    monkeypatch.setattr(render_clips, "detect_track", lambda *_: [(i / 5, [180], False) for i in range(10)])
    out = render_clips.render({"start": 0, "end": 2}, [{"word": "hola", "start": 0, "end": 1.5}], path, 640, 360, tmp_path / "work",
                              "9:16", out_dir=tmp_path / "one", camera_mode="speaker", timeout=60,
                              export_profile="fast")
    motion = smart_camera.saved_motion(out)
    assert motion["applied"] == "stable"
    assert motion["fallback"]["reason"] == "Hablante activo: no se verificaron dos rostros estables"


@needs_ffmpeg
def test_crop_aware_reference_explains_static_crop(tmp_path):
    # Left half static, right half moving: the full frame never freezes, the left crop does.
    path = tmp_path / "half.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=320x360:r=25:d=3",
                    "-f", "lavfi", "-i", "testsrc2=s=320x360:r=25:d=3", "-filter_complex", "[0][1]hstack",
                    "-c:v", "libx264", "-preset", "ultrafast", str(path)], check=True)
    (tmp_path / "_crop.cmd").write_text("0.000000 [enter] crop x 0.000000;\n")
    assert smart_camera.freeze_spans(path, 0, 3, 30) == []
    spans = smart_camera.freeze_spans(path, 0, 3, 30, prefix="sendcmd=f=_crop.cmd,crop=200:360:0:0,", cwd=tmp_path)
    assert spans and spans[0][1] - spans[0][0] > 2
    assert smart_camera.excess_freezes(spans, spans) == []


def test_modes_and_metadata_are_additive():
    assert smart_camera.MODES[:4] == ("auto", "smart", "split", "stable") and "speaker" in smart_camera.MODES
    metrics = decide([(.3, 4, 0), (4.2, 8, 1)], 8).metrics()
    assert json.loads(json.dumps(metrics))["switches"][1]["to"] == 1
