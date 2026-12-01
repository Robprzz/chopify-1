"""Retrying file replace for transient Windows locks (WinError 5)."""
import json
import os
import shutil
import subprocess

import pytest

import studio_fs
import studio_json


def flaky_replace(monkeypatch, failures, error=PermissionError):
    """Make os.replace fail `failures` times before delegating to the real one."""
    real = os.replace
    calls = []

    def fake(src, dst, *args, **kwargs):
        calls.append((src, dst))
        if len(calls) <= failures:
            raise error(13, "Access is denied", str(dst))
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(studio_fs.os, "replace", fake)
    return calls


def test_retries_then_succeeds(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.json"
    src.write_text("new")
    dst.write_text("old")
    calls = flaky_replace(monkeypatch, 3)
    sleeps = []
    studio_fs.replace(src, dst, sleep=sleeps.append)
    assert dst.read_text() == "new" and not src.exists()
    assert len(calls) == 4
    assert sleeps == [0.05, 0.1, 0.2]


def test_reraises_after_last_attempt_and_keeps_destination(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.json"
    src.write_text("new")
    dst.write_text("old")
    calls = flaky_replace(monkeypatch, 100)
    sleeps = []
    with pytest.raises(PermissionError):
        studio_fs.replace(src, dst, attempts=4, sleep=sleeps.append)
    assert len(calls) == 4 and len(sleeps) == 3
    assert dst.read_text() == "old" and src.read_text() == "new"


def test_default_total_wait_is_short():
    delay, total = studio_fs.FIRST_DELAY, 0.0
    for _ in range(studio_fs.ATTEMPTS - 1):
        total += delay
        delay = min(delay * 2, studio_fs.MAX_DELAY)
    assert total <= 2.5


def test_other_errors_are_not_retried(tmp_path):
    sleeps = []
    with pytest.raises(FileNotFoundError):
        studio_fs.replace(tmp_path / "missing", tmp_path / "x", sleep=sleeps.append)
    assert sleeps == []


def test_studio_json_write_survives_transient_lock(tmp_path, monkeypatch):
    target = tmp_path / "project.json"
    target.write_text(json.dumps({"v": 1}))
    calls = flaky_replace(monkeypatch, 2)
    monkeypatch.setattr(studio_fs.time, "sleep", lambda s: None)
    monkeypatch.setattr(studio_fs.replace, "__kwdefaults__",
                        {**studio_fs.replace.__kwdefaults__, "sleep": lambda s: None})
    studio_json.write(target, {"v": 2})
    assert json.loads(target.read_text()) == {"v": 2}
    assert len(calls) == 3
    assert [p.name for p in tmp_path.iterdir()] == ["project.json"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_render_promote_survives_transient_lock_on_final_mp4(tmp_path, monkeypatch):
    import render_clips
    source = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=12:duration=3", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(source)], check=True)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    real = os.replace
    failed = []

    def locked_once(src, dst, *args, **kwargs):
        # simulate a reader (antivirus, <video> tag) holding the final MP4 briefly
        if str(dst).endswith(".mp4") and str(dst).startswith(str(out_dir)) and not failed:
            failed.append(dst)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(studio_fs.os, "replace", locked_once)
    monkeypatch.setattr(studio_fs.replace, "__kwdefaults__",
                        {**studio_fs.replace.__kwdefaults__, "sleep": lambda s: None})
    words = [{"word": "Hello", "start": 0.5, "end": 1.0}, {"word": "world", "start": 1.1, "end": 2.0}]
    out = render_clips.render({"id": "001", "start": 0.5, "end": 2.5, "hook": "lock"},
                              words, source, 640, 360, tmp_path, "9:16", out_dir=out_dir, preview=False)
    assert failed, "the simulated lock was never hit"
    assert out.is_file() and out.stat().st_size > 0
    for sidecar in (".srt", ".png", ".meta.json"):
        assert out.with_suffix(sidecar).is_file()
    meta = json.loads(out.with_suffix(".meta.json").read_text())
    from subtitle_quality import artifact_hash
    if meta.get("media_hash"):
        assert meta["media_hash"] == artifact_hash(out)
    assert not list(out_dir.rglob("*.tmp"))
