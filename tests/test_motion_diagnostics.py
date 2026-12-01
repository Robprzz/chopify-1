"""Diagnostic logging for the vertical motion control (no threshold changes)."""
import json
import shutil
import subprocess

import pytest

import render_clips
import smart_camera

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def make_source(path, picture, duration):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", picture, "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={duration}", "-t", str(duration),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True)
    return path


def test_format_spans_has_no_paths_and_durations():
    assert render_clips.format_spans([]) == "ninguno"
    assert render_clips.format_spans([[1, 2.3]]) == "1.000-2.300s (1.300s)"
    report = render_clips.motion_report([[1, 2.3]], [(1, 2.3)], [])
    assert "excess: 1.000-2.300s" in report and "source_spans (fuente): ninguno" in report


def test_motion_error_logs_intervals_and_keeps_fallback(tmp_path, monkeypatch, capsys):
    path = make_source(tmp_path / "source.mp4", "testsrc2=size=640x360:rate=30", 3)
    observations = [(i / 5, [170 + 15 * i], False) for i in range(15)]
    monkeypatch.setattr(render_clips, "detect_track", lambda *_: observations)
    calls = []

    def freeze(file, *args):
        calls.append(str(file))
        return [] if str(file) == str(path) else [(1, 2.3)]
    monkeypatch.setattr(smart_camera, "freeze_spans", freeze)
    with pytest.raises(smart_camera.MotionError) as caught:
        render_clips.render({"start": 0, "end": 3}, [], path, 640, 360, tmp_path, "9:16",
                            out_dir=tmp_path / "render", camera_mode="smart", timeout=45)
    assert caught.value.intervals == [[1, 2.3]]
    err = capsys.readouterr().err
    # once for smart, once for the stable fallback
    assert err.count("Control de movimiento (diagnóstico):") == 2
    assert "excess: 1.000-2.300s (1.300s)" in err
    assert "spans (salida): 1.000-2.300s (1.300s)" in err
    assert "source_spans (fuente): ninguno" in err
    assert str(tmp_path) not in err
    assert len(calls) == 3  # smart output, source (cached afterwards), stable output


def run_case(tmp_path, monkeypatch, name, picture, source_override=None):
    """Render 9:16 stable/contain (podcast-like canvas) and record every freeze analysis."""
    duration = 12
    path = make_source(tmp_path / f"{name}.mp4", picture, duration)
    real = smart_camera.freeze_spans
    seen = {}

    def recording(file, *args):
        is_source = str(file) == str(path)
        target = source_override if (is_source and source_override) else file
        spans = real(target, *args)
        seen["source_spans" if is_source else "spans"] = spans
        return spans
    monkeypatch.setattr(smart_camera, "freeze_spans", recording)
    error = None
    try:
        out = render_clips.render({"start": 0, "end": duration}, [], path, 640, 360, tmp_path, "9:16",
                                  out_dir=tmp_path / name, camera_mode="stable", fit="contain", timeout=90)
        motion = json.loads(out.with_suffix(".meta.json").read_text())["motion"]
        seen.setdefault("spans", motion.get("freeze_spans"))
    except smart_camera.MotionError as exc:
        error = exc
    seen["excess"] = smart_camera.excess_freezes(seen.get("spans") or [], seen.get("source_spans") or [])
    print(f"CASE {name}: {json.dumps(seen)} error={error!r}")
    return seen, error


def test_case_a_fully_static_photo_is_not_flagged(tmp_path, monkeypatch):
    seen, error = run_case(tmp_path, monkeypatch, "static",
                           "color=c=0x406080:size=640x360:rate=30")
    assert error is None, seen
    assert seen["excess"] == []


def subtle_picture(size, speed):
    """Still gradient "photo" with a small white box sliding `speed` px/frame in a corner."""
    x0, x1 = f"20+mod(T*{speed * 30}\\,200)", f"{20 + size}+mod(T*{speed * 30}\\,200)"
    return (f"nullsrc=s=640x360:r=30,geq=lum='if(between(X\\,{x0}\\,{x1})"
            f"*between(Y\\,240\\,{240 + size})\\,235\\,16+180*X/W)':cb=128:cr=128")


@pytest.mark.parametrize("size,flagged", [(80, False), (40, True)])
def test_case_b_static_photo_with_small_subtle_motion(tmp_path, monkeypatch, size, flagged):
    """Characterisation of CURRENT behaviour, not a target.

    The 640x360 source shows motion (no source freezes) in both variants. In the 9:16
    contain canvas the picture is ~1/3 of the frame, and with a 40x40 box the whole output
    reads as frozen, so the control raises "pausas no explicadas". This documents the
    finding that supports the dilution hypothesis; the control is intentionally unchanged.
    """
    seen, error = run_case(tmp_path, monkeypatch, f"subtle{size}", subtle_picture(size, 2))
    assert seen["source_spans"] == []
    assert (error is not None) is flagged, seen
    if flagged:
        assert isinstance(error, smart_camera.MotionError)
        assert seen["excess"] == [[0.0, 12.0]]


def test_case_c_real_output_freeze_not_in_source_is_flagged(tmp_path, monkeypatch):
    # The rendered input holds a frame from 3 s to 7 s; source analysis is pointed at a
    # continuously moving twin, so the control sees an output freeze the source lacks.
    moving = make_source(tmp_path / "moving.mp4", "testsrc2=size=640x360:rate=30", 12)
    frozen = "testsrc2=size=640x360:rate=30,trim=0:12,loop=loop=120:size=1:start=90,setpts=N/30/TB"
    seen, error = run_case(tmp_path, monkeypatch, "frozen", frozen, source_override=moving)
    assert isinstance(error, smart_camera.MotionError), seen
    assert seen["excess"]
    assert any(a <= 4 and b >= 6 for a, b in seen["excess"])
