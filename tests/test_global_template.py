"""Global "Plantilla activada" switch: every Projects export follows it unless the project opts out."""
import shutil
from pathlib import Path

import pytest

import dashboard
import export_settings
import projects
import render_clips
import signature
from test_dashboard import request, running_server
from test_signature import prepared
from test_studio_navigation import chromium_page  # noqa: F401
from test_watermark import gray_source

FRAME = {"template": signature.TEMPLATE_ID, "watermark": False}
FFMPEG = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                            reason="Requires FFmpeg and FFprobe")


def horizontal(**extra):
    return projects.validate_options({"aspect": "16:9", **extra})


def test_new_workspace_defaults_to_enabled_without_writing_a_file(tmp_path):
    store = export_settings.Store(tmp_path)
    assert store.read()["enabled"] is True and store.read()["signature"] is True
    assert store.read()["aspect"] == "9:16"
    assert not store.path.exists()


def test_active_template_moves_a_16_9_project_to_signature_9_16(tmp_path):
    store = export_settings.Store(tmp_path)
    effective, inherited, warning, decision = store.resolve_explained(horizontal(), projects=True)
    assert inherited and effective["aspect"] == "9:16" and effective["signature"] == FRAME
    assert warning is None
    assert decision == {"applied": True, "reason": "plantilla global activa", "aspect": "9:16",
                        "signature": True, "watermark": False}


def test_saved_template_with_16_9_and_signature_exports_9_16_for_projects_only(tmp_path):
    store = export_settings.Store(tmp_path)
    store.save({"enabled": True, "aspect": "16:9", "signature": True})
    effective, _, warning, decision = store.resolve_explained(horizontal(), projects=True)
    assert effective["aspect"] == "9:16" and effective["signature"] == FRAME
    assert "requiere 9:16" in warning and "exporta este proyecto en 9:16" in warning
    assert decision["reason"] == "plantilla global activa · formato cambiado a 9:16 por Signature"
    # Other callers (Live Clipping, explicit reexport formats) keep the previous behaviour.
    live, _, live_warning = store.resolve(horizontal())
    assert live["aspect"] == "16:9" and live["signature"] is None and "sin sus franjas" in live_warning
    chosen, _, _ = store.resolve(horizontal(), aspect="16:9", projects=True)
    assert chosen["aspect"] == "16:9" and chosen["signature"] is None


def test_saved_template_without_signature_keeps_its_format(tmp_path):
    store = export_settings.Store(tmp_path)
    store.save({"enabled": True, "aspect": "16:9", "signature": False})
    effective, _, _, decision = store.resolve_explained(horizontal(), projects=True)
    assert effective["aspect"] == "16:9" and effective["signature"] is None and decision["applied"]


def test_template_override_project_keeps_its_own_settings(tmp_path):
    store = export_settings.Store(tmp_path)
    effective, inherited, _, decision = store.resolve_explained(
        horizontal(template_override=True, use_watermark=True), projects=True)
    assert not inherited and effective["aspect"] == "16:9" and effective["signature"] is None
    assert effective["use_watermark"] is True
    assert decision["applied"] is False and decision["reason"] == "proyecto con excepción (ajustes propios)"


@pytest.mark.parametrize("mark", [True, False])
def test_watermark_follows_the_global_setting_independently(tmp_path, mark):
    store = export_settings.Store(tmp_path)
    store.save({"enabled": True, "watermark": mark})
    for project_mark in (True, False):
        effective, _, _, decision = store.resolve_explained(horizontal(use_watermark=project_mark), projects=True)
        assert effective["use_watermark"] is mark and effective["signature"] == {**FRAME, "watermark": mark}
        assert effective["aspect"] == "9:16" and decision["watermark"] is mark


def test_old_saved_template_is_not_migrated(tmp_path):
    store = export_settings.Store(tmp_path)
    # A file written before this change: enabled=False was the default then.
    store.save({**export_settings.DEFAULTS, "enabled": False})
    before = store.path.read_bytes()
    assert store.read()["enabled"] is False
    effective, inherited, _, decision = store.resolve_explained(horizontal(), projects=True)
    assert not inherited and effective["aspect"] == "16:9" and effective["signature"] is None
    assert decision["applied"] is False and decision["reason"] == "plantilla global desactivada"
    assert store.path.read_bytes() == before


def test_autopilot_project_inherits_the_active_template(tmp_path):
    channel = {"maximum": 3, "preferred": None, "category": "auto", "template": "inherit"}
    folder = tmp_path / "pilot0000000"
    state = projects.init_project(folder, "https://www.youtube.com/watch?v=abcdefghijk",
                                  dashboard.Studio._monitor_options(channel), folder.name,
                                  monitored={"channel": "UC" + "a" * 22, "video": "abcdefghijk"})
    # The pilot creates 16:9 projects for "inherit" channels: Signature only arrives through the template.
    assert state["options"]["aspect"] == "16:9" and state["options"]["signature"] is None
    store = export_settings.Store(tmp_path)
    effective, _, _, decision = store.resolve_explained(state["options"], projects=True)
    assert effective["aspect"] == "9:16" and effective["signature"] == FRAME and decision["applied"]
    store.save({"enabled": False})
    effective, _, _, decision = store.resolve_explained(state["options"], projects=True)
    assert effective["aspect"] == "16:9" and effective["signature"] is None and not decision["applied"]


@FFMPEG
def test_real_project_render_records_the_template_decision(tmp_path, monkeypatch):
    path = prepared(tmp_path, gray_source(tmp_path))
    assert projects.read_project(path)["options"]["aspect"] == "16:9"
    monkeypatch.chdir(tmp_path)
    state = projects.run_project(path, action="render")
    clip = Path(state["last_outputs"][0])
    assert render_clips.ffprobe_dims(clip) == (1080, 1920)
    meta = projects.read_json(clip.with_suffix(".meta.json"))
    assert meta["subtitles"]["template"]["reason"] == "plantilla global activa"
    assert meta["subtitles"]["render_options"]["signature"]["template"] == signature.TEMPLATE_ID
    assert state["template_decision"]["applied"] is True

    state["options"]["template_override"] = True
    projects.save_project(path, state)
    state = projects.run_project(path, action="render")
    clip = Path(state["last_outputs"][0])
    assert render_clips.ffprobe_dims(clip) == (1920, 1080)
    meta = projects.read_json(clip.with_suffix(".meta.json"))
    assert meta["subtitles"]["template"]["reason"] == "proyecto con excepción (ajustes propios)"
    assert "signature" not in meta["subtitles"]["render_options"]


def test_project_detail_reports_the_projects_decision(tmp_path):
    path = prepared(tmp_path, gray_source(tmp_path))
    with running_server(tmp_path) as (_server, base):
        effective = request(base, "/api/projects/" + path.name)["effective_export"]
    assert effective["aspect"] == "9:16" and effective["signature"] and effective["inherited"]
    assert effective["template_reason"] == "plantilla global activa"


def test_chromium_template_switch_shows_state_and_saves_only_enabled(tmp_path, chromium_page):
    page, expect = chromium_page
    store = export_settings.Store(tmp_path)
    store.save({"enabled": False, "aspect": "1:1", "signature": True, "style": "default"})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    with running_server(tmp_path) as (server, base):
        server.app.channels.close()
        page.goto(base)
        page.locator("#show-settings").click()
        page.locator("#show-watermark").click()
        form = page.locator("#export-template-form")
        switch = form.get_by_role("switch", name="Plantilla activada")
        expect(switch).to_be_visible()
        expect(switch).not_to_be_checked()
        expect(page.locator("#export-template-state")).to_have_text("Estado actual: desactivada")
        expect(page.locator("#export-template-notice")).to_be_visible()
        expect(page.locator("#export-template-notice")).to_contain_text("desactivada")
        # An unsaved edit elsewhere in the form is not committed by the switch.
        form.locator('[name=aspect]').select_option("16:9")
        switch.check()
        expect(page.locator("#export-template-state")).to_have_text("Estado actual: activada")
        expect(page.locator("#export-template-notice")).to_be_hidden()
        expect(page.locator("#export-template-status")).to_have_text("Plantilla activada.")
        saved = store.read()
        assert saved["enabled"] is True and saved["aspect"] == "1:1" and saved["signature"] is True
        expect(page.locator("#export-template-warning")).to_contain_text("requiere 9:16")
        switch.uncheck()
        expect(page.locator("#export-template-state")).to_have_text("Estado actual: desactivada")
        expect(page.locator("#export-template-notice")).to_be_visible()
        assert store.read()["enabled"] is False
        page.reload()
        page.locator("#show-settings").click()
        page.locator("#show-watermark").click()
        expect(form.get_by_role("switch", name="Plantilla activada")).not_to_be_checked()
    assert not errors
