"""Automatic content retention: trash after 5 days, purge 3 days later. No network."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

import pytest

import asset_lifecycle
import content_retention as cr
import projects
import youtube_monitor as yt
from test_dashboard import request, running_server
from test_discovery_autopilot import CHANNEL, HOT, Feed, vid
from test_studio_navigation import chromium_page  # noqa: F401

DAY = 86400


@pytest.fixture
def studio(tmp_path):
    root = tmp_path / "datos"
    with running_server(root) as (server, base):
        app = server.app
        app.autopilot_stop.set()
        app.retention.stop.set()
        app.channels.close()  # no feed polling (and no network) in these tests
        app.channels.feed = Feed()
        now = [time.time()]
        app.retention.clock = lambda: now[0]
        app.free = [500 * 1024 ** 3]
        app.retention.free_bytes = lambda: app.free[0]
        app.now, app.base = now, base
        yield app


def make_project(app, ident, days, *, clips=("a",), source=None):
    folder = app.root / ident
    projects.init_project(folder, source or f"https://www.youtube.com/watch?v={vid(1)}", {}, ident)
    state = projects.read_project(folder)
    state.update(created=app.now[0] - days * DAY, status="review", name="Proyecto " + ident[:4])
    projects.save_project(folder, state)
    (folder / "clips").mkdir()
    for name in clips:
        (folder / "clips" / f"{name}.mp4").write_bytes(b"x" * 1000)
        (folder / "clips" / f"{name}.meta.json").write_text("{}")
        os.utime(folder / "clips" / f"{name}.mp4", (app.now[0] - days * DAY,) * 2)
    (folder / "transcript.json").write_text("{}")
    return folder


def ident(n):
    return hashlib.sha256(str(n).encode()).hexdigest()[:12]


def enable(app, **days):
    preview = app.retention.preview(days.get("trash_days"), days.get("purge_days"))
    return app.retention.settings({"enabled": True, **days, "confirm": preview["token"]}), preview


def trash_ids(app):
    return {(row["project"], row["file"]) for row in asset_lifecycle.entries(app.root)}


def plan(app, project, status, file="a.mp4"):
    with app.calendar.connect(write=True) as db:
        db.execute("""INSERT INTO plans (id,project,file,integrity,platform,scheduled,zone,priority,title,
            description,hashtags,status,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (project + status, project, file, "x", "tiktok", app.now[0] + DAY, "UTC", "normal",
                    "t", "d", "[]", status, app.now[0], app.now[0]))


def test_switch_off_does_nothing(studio):
    folder = make_project(studio, ident(1), 30)
    assert studio.retention.settings()["enabled"] is False
    assert studio.retention.run() is None
    assert folder.is_dir() and trash_ids(studio) == set()
    assert request(studio.base, "/api/trash")["items"] == []


def test_activation_needs_preview_and_explicit_confirmation(studio):
    make_project(studio, ident(1), 6)
    make_project(studio, ident(2), 4)
    with pytest.raises(ValueError, match="vista previa"):
        studio.retention.settings({"enabled": True})
    preview = studio.retention.preview()
    assert preview["count"] == 1 and preview["bytes"] > 1000
    assert [item["project"] for item in preview["items"]] == [ident(1)]
    assert trash_ids(studio) == set()  # the preview is read-only
    with pytest.raises(ValueError):
        studio.retention.settings({"enabled": True, "confirm": "0" * 32})
    with pytest.raises(ValueError):  # a preview for other days does not authorize these
        studio.retention.settings({"enabled": True, "trash_days": 3, "confirm": preview["token"]})
    settings = studio.retention.settings({"enabled": True, "confirm": preview["token"]})
    assert settings["enabled"] and settings["confirmed_at"]
    # Shortening the days while active needs a new preview (no silent acceleration).
    with pytest.raises(ValueError):
        studio.retention.settings({"trash_days": 3})
    studio.retention.settings({"trash_days": 7})  # lengthening is always allowed


def test_ages_4_6_9_days_and_trash_of_2_and_4_days(studio):
    young, mid, old = (make_project(studio, ident(n), days) for n, days in ((1, 4), (2, 6), (3, 9)))
    enable(studio)
    assert studio.retention.run() == {"trashed": 2, "purged": 0, "failed": 0}
    assert trash_ids(studio) == {(ident(2), None), (ident(3), None)}
    assert young.is_dir() and mid.is_dir() and old.is_dir()  # in the trash, still recoverable
    rows = {row["project"]: row for row in asset_lifecycle.entries(studio.root)}
    assert rows[ident(2)]["auto"] == "retention" and "6 días" in rows[ident(2)]["reason"]
    listed = {item["project"]: item for item in request(studio.base, "/api/trash")["items"]}
    assert listed[ident(2)]["purge_at"] == pytest.approx(rows[ident(2)]["removed"] + 3 * DAY)
    # Two days in the trash: kept. Four days: permanently deleted.
    entries = asset_lifecycle.entries(studio.root)
    for row in entries:
        row["removed"] = studio.now[0] - (2 if row["project"] == ident(2) else 4) * DAY
    asset_lifecycle._write(studio.root, entries)
    result = studio.retention.run()
    assert result["purged"] == 1 and not old.exists() and mid.is_dir()
    assert trash_ids(studio) == {(ident(2), None)}
    log = studio.retention.settings()["log"]
    purge = next(entry for entry in log if entry["action"] == "purge")
    assert purge["item"] == ident(3) and purge["bytes"] >= 1000 and purge["at"] and "papelera" in purge["reason"]
    assert any(entry["action"] == "trash" and entry["item"] == ident(2) for entry in log)


def test_scheduled_publication_protects_until_cancelled(studio):
    folder = make_project(studio, ident(1), 9)
    plan(studio, ident(1), "scheduled")
    enable(studio)
    preview = studio.retention.preview()
    assert preview["count"] == 0 and "Publicación programada" in preview["skipped"][0]["reason"]
    studio.retention.run()
    assert trash_ids(studio) == set() and folder.is_dir()
    with studio.calendar.connect(write=True) as db:
        db.execute("UPDATE plans SET status='cancelled'")
    studio.retention.run()
    assert trash_ids(studio) == {(ident(1), None)}


def test_work_in_progress_is_protected(studio):
    folder = make_project(studio, ident(1), 9)
    state = projects.read_project(folder)
    state["status"] = "running"
    projects.save_project(folder, state)
    enable(studio)
    studio.retention.run()
    assert trash_ids(studio) == set()


def test_keep_marker_for_project_and_clip(studio):
    make_project(studio, ident(1), 9)
    make_project(studio, ident(2), 9, clips=("keep", "other"))
    studio.retention.keep(ident(1))
    studio.retention.keep(ident(2), "keep.mp4")
    enable(studio)
    studio.retention.run()
    assert trash_ids(studio) == {(ident(2), "other.mp4")}
    projects_listed = {p["id"]: p for p in request(studio.base, "/api/projects")["projects"]}
    assert projects_listed[ident(1)]["retention_keep"] is True
    studio.retention.keep(ident(1), value=False)
    studio.retention.run()
    assert (ident(1), None) in trash_ids(studio)


def test_files_outside_the_data_folder_are_never_touched(studio, tmp_path):
    original = tmp_path / "mis-videos" / "original.mp4"
    original.parent.mkdir()
    original.write_bytes(b"original del usuario")
    folder = make_project(studio, ident(1), 9, source=str(original))
    assert projects.read_project(folder)["source"] == str(original.resolve())
    enable(studio, trash_days=5, purge_days=3)
    studio.retention.run()
    studio.now[0] += 4 * DAY
    assert studio.retention.run()["purged"] == 1
    assert not folder.exists() and original.read_bytes() == b"original del usuario"


def test_symbolic_links_are_rejected(studio, tmp_path):
    outside = tmp_path / "fuera"
    outside.mkdir()
    (outside / "project.json").write_text(json.dumps({"id": ident(1), "created": 1, "status": "review"}))
    (outside / "precioso.mp4").write_bytes(b"no tocar")
    try:
        (studio.root / ident(1)).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symbolic links are not available")
    linked = make_project(studio, ident(3), 9)
    (linked / "enlace.mp4").symlink_to(outside / "precioso.mp4")
    inner = make_project(studio, ident(2), 9)
    enable(studio)
    preview = studio.retention.preview()
    skipped = {item["project"]: item["reason"] for item in preview["skipped"]}
    assert "Enlace" in skipped[ident(1)] and "enlace" in skipped[ident(3)]
    studio.retention.run()
    assert trash_ids(studio) == {(ident(2), None)}
    # A link that appears while the project waits in the trash blocks the permanent deletion.
    (inner / "enlace.mp4").symlink_to(outside / "precioso.mp4")
    studio.now[0] += 4 * DAY
    assert studio.retention.run()["failed"] == 1  # purge refuses the link, the project stays in the trash
    assert (ident(2), None) in trash_ids(studio) and inner.is_dir()
    assert (outside / "precioso.mp4").read_bytes() == b"no tocar"
    assert any(entry["action"] == "purge_failed" for entry in studio.retention.settings()["log"])


def test_failed_purge_stays_in_trash_and_is_retried_next_cycle(studio, monkeypatch):
    folder = make_project(studio, ident(1), 9)
    enable(studio)
    studio.retention.run()
    studio.now[0] += 4 * DAY
    real = asset_lifecycle.studio_fs.replace
    calls = {"n": 0}

    def locked(source, destination, **kwargs):
        if Path(source) == folder:
            calls["n"] += 1
            raise PermissionError("El archivo está en uso por otro proceso")
        return real(source, destination, **kwargs)

    monkeypatch.setattr(asset_lifecycle.studio_fs, "replace", locked)
    assert studio.retention.run()["failed"] == 1
    assert calls["n"] == 1  # one attempt per cycle, no loop
    assert folder.is_dir() and trash_ids(studio) == {(ident(1), None)}
    assert studio.retention.run()["failed"] == 1 and calls["n"] == 2
    failures = [entry for entry in studio.retention.settings()["log"] if entry["action"] == "purge_failed"]
    assert len(failures) == 1 and "siguiente ciclo" in failures[0]["reason"]  # logged once
    monkeypatch.setattr(asset_lifecycle.studio_fs, "replace", real)
    assert studio.retention.run()["purged"] == 1 and not folder.exists()


def test_restore_resets_age_and_keep_from_trash(studio):
    make_project(studio, ident(1), 9)
    make_project(studio, ident(2), 9)
    enable(studio)
    studio.retention.run()
    rows = {row["project"]: row["id"] for row in asset_lifecycle.entries(studio.root)}
    request(studio.base, "/api/trash/restore", {"id": rows[ident(1)]}, token=studio.token)
    request(studio.base, "/api/trash/keep", {"id": rows[ident(2)]}, token=studio.token)
    assert trash_ids(studio) == set()
    studio.retention.run()
    assert trash_ids(studio) == set()  # age restarted; the other one is kept
    studio.now[0] += 6 * DAY
    studio.retention.run()
    assert trash_ids(studio) == {(ident(1), None)}
    assert ident(2) in studio.retention.kept()


def test_configuration_and_credentials_are_never_touched(studio, tmp_path):
    root = studio.root
    studio.watermark.directory.mkdir(exist_ok=True)
    config = {
        root / ".export-template.json": b'{"signature": true}',
        root / "brands" / "marca.json": b'{"name": "marca"}',
        studio.watermark.directory / "logo.png": b"\x89PNG marca",
    }
    for path, data in config.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (1, 1))
    vault = tmp_path / "instalacion" / "protected"  # an installation folder lives outside the data folder
    vault.mkdir(parents=True)
    (vault / "application.bin").write_bytes(b"secreto")
    (vault.parent / "settings.json").write_text("{}")
    studio.channels.action("add", {"source": CHANNEL, "mode": "discover", "interval": 180})
    current = studio.automation_settings.read()
    studio.automation_settings.save(current["settings"], current["revision"])
    studio.editorial._migrate()
    studio.production.store.migrate()

    def tables():
        snap = {}
        for db_path, names in ((root / ".youtube-monitor.sqlite", ("channels", "discovery_rules", "discovery_topics",
                                                                    "discovery_autopilot")),
                               (root / ".chopify-publishing.sqlite3", ("calendar_settings", "publishing_assist")),
                               (root / ".chopify-automation.sqlite3", ("automation_settings", "editorial_config",
                                                                       "production_config"))):
            with sqlite3.connect(db_path) as db:
                for name in names:
                    snap[name] = db.execute(f"SELECT * FROM {name}").fetchall()
        return snap

    before = tables()
    make_project(studio, ident(1), 30)
    enable(studio)
    for _ in range(3):
        studio.now[0] += 10 * DAY
        studio.retention.run()
    assert not (root / ident(1)).exists()
    for path, data in config.items():
        assert path.read_bytes() == data
    assert (vault / "application.bin").read_bytes() == b"secreto"
    assert (vault.parent / "settings.json").is_file()
    assert tables() == before
    assert (root / ".anqora-trash.json").is_file() and (root / cr.STATE).is_file()
    classified = " ".join(cr.CONFIGURATION)
    for name in ("channels", "discovery_rules", "brands/", ".chopify-watermark/", ".export-template.json",
                 "secure_vault", ".anqora-trash.json"):
        assert name in classified


def test_cleaned_video_is_never_processed_again(studio):
    app = studio
    feed = app.channels.feed
    app.channels.clock = lambda: app.now[0]
    app.channels.action("add", {"source": CHANNEL, "mode": "discover", "interval": 180})
    rules = app.discovery.rules()
    app.discovery.rules({"weights": rules["weights"], "revision": rules["revision"],
                         "topics": [{"name": "Energía", "keywords": ["energía", "solar", "baterías"]}]})
    feed.data[CHANNEL] = ("Canal", [{"id": vid(1), "title": HOT[0], "description": HOT[1],
                                     "published": app.now[0] - 60}])
    app.channels.poll()
    app.autopilot.settings({"enabled": True})
    app.autopilot.channel({"id": CHANNEL, "enabled": True, "note": "Licencia"})
    assert app.autopilot.evaluate() == 1
    project = yt.project_id(CHANNEL, vid(1))
    with app.channels.connect(write=True) as db:
        db.execute("UPDATE videos SET project=? WHERE id=?", (project, vid(1)))
        db.execute("UPDATE discovery_autopilot_jobs SET state='ready',project=?", (project,))
    make_project(app, project, 0)
    enable(app)
    for _ in range(3):  # 5 days to the trash, 3 more to the purge, then the database sweep
        app.now[0] += 4 * DAY
        app.retention.run()
    assert not (app.root / project).exists()
    with app.channels.connect() as db:
        row = db.execute("SELECT * FROM videos WHERE id=?", (vid(1),)).fetchone()
        assert row["title"] == "" and row["description"] == "" and row["retained_at"]
        assert row["project"] == project and row["channel"] == CHANNEL
        for table in ("discovery_evaluations", "discovery_reviews", "discovery_autopilot_jobs"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    # The video is still in the public feed: it is not new again, not shown and not queued.
    with app.channels.connect(write=True) as db:
        db.execute("UPDATE channels SET next_check=0")
    app.channels.poll()
    assert app.autopilot.evaluate() == 0 and app.autopilot.jobs() == []
    assert app.discovery.browse({})["items"] == []
    with app.channels.connect() as db:
        assert db.execute("SELECT title FROM videos WHERE id=?", (vid(1),)).fetchone()[0] == ""
    with pytest.raises(ValueError, match="vínculo"):
        app.autopilot.request(CHANNEL, vid(1))


def test_minimal_video_rows_go_once_they_cannot_reappear_in_the_feed(studio):
    app = studio
    app.channels.action("add", {"source": CHANNEL, "mode": "discover", "interval": 180})
    with app.channels.connect(write=True) as db:
        for n in range(cr.FEED_DEPTH + 1):
            db.execute("""INSERT INTO videos (channel,id,title,published,state,detected_at)
                          VALUES (?,?,?,?,?,?)""", (CHANNEL, vid(n), "t", n, "discovered", app.now[0] - 9 * DAY))
    enable(app)
    app.retention.run()
    with app.channels.connect() as db:
        ids = {row[0] for row in db.execute("SELECT id FROM videos")}
    assert vid(0) not in ids and len(ids) == cr.FEED_DEPTH
    app.autopilot.settings({"enabled": True})
    app.autopilot.channel({"id": CHANNEL, "enabled": True, "note": "Licencia"})
    with pytest.raises(ValueError, match="vínculo"):  # reduced rows never enter, not even on request
        app.autopilot.request(CHANNEL, vid(5))


def test_publishing_rows_of_deleted_content_are_cleaned(studio):
    make_project(studio, ident(1), 9)
    plan(studio, ident(1), "published")
    with studio.calendar.connect(write=True) as db:
        db.execute("INSERT INTO clip_copy (project,file,platform,copy,created) VALUES (?,?,?,?,?)",
                   (ident(1), "a.mp4", "tiktok", "texto", 1))
    enable(studio)
    studio.retention.run()
    studio.now[0] += 4 * DAY
    studio.retention.run()
    with studio.calendar.connect() as db:
        assert db.execute("SELECT count(*) FROM plans").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM clip_copy").fetchone()[0] == 0


def test_low_disk_warning(studio):
    studio.free[0] = 2 * 1024 ** 3
    settings = request(studio.base, "/api/retention")
    assert settings["low_disk"] is True and settings["enabled"] is False


def test_native_ui_retention_panel_and_trash(studio, chromium_page):
    page, expect = chromium_page
    make_project(studio, ident(1), 9)
    make_project(studio, ident(2), 1)
    page.goto(studio.base)
    page.get_by_role("button", name="Configuración").click()
    page.locator("#show-trash").click()
    panel = page.locator("#retention-panel")
    expect(panel.get_by_label("Retención automática")).not_to_be_checked()
    panel.get_by_role("button", name="Vista previa").click()
    expect(page.locator("#retention-preview")).to_contain_text("1 elementos pasarían a la papelera")
    expect(page.locator("#retention-preview")).to_contain_text(ident(1))
    panel.get_by_role("button", name="Confirmar y activar").click()
    page.locator("#delete-confirmation").get_by_role("button", name="Sí, eliminar").click()
    expect(page.locator("#retention-status")).to_contain_text("Activa")
    studio.retention.run()
    page.locator("#retention-refresh").click()
    expect(page.locator("#retention-log")).to_contain_text(ident(1))
    trash = page.locator("#asset-trash-list")
    expect(trash).to_contain_text("Borrado definitivo")
    trash.get_by_role("button", name="Conservar").click()
    expect(trash).to_contain_text("La papelera está vacía")
    assert ident(1) in studio.retention.kept() and trash_ids(studio) == set()
    page.get_by_role("button", name="Proyectos", exact=True).click()
    entry = page.locator(".project-entry", has_text="Proyecto " + ident(2)[:4])
    entry.get_by_role("button", name="Conservar", exact=True).click()
    expect(entry.get_by_role("button", name="Quitar «Conservar»")).to_be_visible()
    assert ident(2) in studio.retention.kept()


def test_migrations_are_additive(tmp_path):
    """An existing monitor database and trash index keep every row and field."""
    root = tmp_path / "datos"
    root.mkdir()
    with sqlite3.connect(root / ".youtube-monitor.sqlite") as db:
        db.execute("""CREATE TABLE channels (id TEXT PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL,
            authorized INTEGER NOT NULL, reason TEXT NOT NULL, interval INTEGER NOT NULL, maximum INTEGER NOT NULL,
            preferred INTEGER NOT NULL, template TEXT NOT NULL, category TEXT NOT NULL, render INTEGER NOT NULL,
            baseline REAL, checked REAL, next_check REAL NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
            error TEXT)""")
        db.execute("""CREATE TABLE videos (channel TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL,
            published REAL NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, project TEXT,
            next_try REAL NOT NULL DEFAULT 0, error TEXT, PRIMARY KEY (channel, id))""")
        db.execute("INSERT INTO channels VALUES (?,?,1,1,'r',15,3,60,'inherit','auto',0,1,1,0,0,NULL)",
                   (CHANNEL, "Canal"))
        db.execute("INSERT INTO videos VALUES (?,?,?,?,?,0,NULL,0,NULL)", (CHANNEL, vid(1), "Título", 5, "ready"))
    legacy = [{"id": "a" * 32, "project": ident(1), "file": None, "title": "Antiguo", "removed": 1.0}]
    (root / ".anqora-trash.json").write_text(json.dumps(legacy))
    with running_server(root) as (server, base):
        server.app.channels.close()
        with server.app.channels.connect() as db:
            row = dict(db.execute("SELECT * FROM videos").fetchone())
        assert row["title"] == "Título" and row["state"] == "ready" and row["retained_at"] is None
        assert asset_lifecycle.entries(root) == legacy
        listed = request(base, "/api/trash")["items"]
        assert listed[0]["purge_at"] is None and listed[0]["title"] == "Antiguo"
        with server.app.channels.connect() as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"discovery_autopilot_decisions", "discovery_autopilot_jobs"} <= tables
