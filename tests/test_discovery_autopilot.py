"""Content Discovery autopilot: rules, sequential queue and new-clip defaults. No network."""
import sqlite3

import pytest

import content_discovery as cd
import discovery_autopilot as dap
import export_settings
import projects
import signature
import youtube_monitor as yt
from test_dashboard import request, running_server
from test_studio_navigation import chromium_page  # noqa: F401

CHANNEL = "UC" + "a" * 22
OTHER = "UC" + "b" * 22
NOW = 1_795_608_000
GB = 1024 ** 3
HOT = ("Energía solar y baterías", "Instalación de energía solar con baterías nuevas.")
COLD = ("Receta de cocina", "Un guiso tradicional.")


def vid(n):
    return f"video{n:06}"


class Feed:
    resolve = staticmethod(yt.locator)

    def __init__(self):
        self.data = {}

    def latest(self, ident):
        return self.data.get(ident, ("Canal", []))


class Hooks:
    def __init__(self):
        self.started, self.retried, self.cancelled = [], [], []
        self.status, self.free = {}, 100 * GB
        self.meta = {"duration": 600.0, "live_status": "not_live"}
        self.idle = True

    def kwargs(self):
        return dict(probe=self.probe, free_bytes=lambda: self.free, idle=lambda: self.idle,
                    start=lambda channel, video, ident, why: self.started.append((channel, video, ident, why)),
                    status=lambda ident: self.status.get(ident, "running"),
                    retry=self.retried.append, cancel=self.cancelled.append)

    def probe(self, url):
        if isinstance(self.meta, Exception):
            raise self.meta
        return self.meta


class World:
    def __init__(self, root):
        self.root, self.now, self.feed, self.hooks = root, [NOW], Feed(), Hooks()
        self.monitor = yt.Monitor(root, lambda *a: ("ready", None), lambda: True, self.feed,
                                  lambda: self.now[0], start=False)
        self.discovery = cd.Discovery(self.monitor, root)
        self.pilot = dap.Autopilot(self.discovery, **self.hooks.kwargs())
        rules = self.discovery.rules()
        self.discovery.rules({"weights": rules["weights"], "revision": rules["revision"],
                              "topics": [{"name": "Energía", "keywords": ["energía", "solar", "baterías"]}]})
        for channel in (CHANNEL, OTHER):
            self.monitor.action("add", {"source": channel, "mode": "discover", "interval": 180})

    def detect(self, channel, videos, kind=HOT):
        """Advance time and let the monitor detect the given videos (Solo descubrir)."""
        self.now[0] += 3 * 3600
        known = self.feed.data.get(channel, ("Canal", []))[1]
        items = known + [{"id": v, "title": kind[0], "description": kind[1], "published": self.now[0] - 60}
                         for v in videos]
        self.feed.data[channel] = ("Canal", items)
        with self.monitor.connect(write=True) as db:
            db.execute("UPDATE channels SET next_check=0 WHERE id=?", (channel,))
        self.monitor.poll()

    def enable(self, **extra):
        self.pilot.settings({"enabled": True, **extra})
        self.pilot.channel({"id": CHANNEL, "enabled": True, "note": "Contrato de licencia 2026-11"})

    def jobs(self):
        return {job["video"]: job for job in self.pilot.jobs()}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_defaults_are_off_and_discover_only_is_untouched(world):
    settings = world.pilot.settings()
    assert settings["enabled"] is False and settings["threshold"] == 90 and settings["daily_max"] == 3
    assert settings["min_free_gb"] == 20
    world.detect(CHANNEL, [vid(1)])
    assert world.pilot.tick() is None
    assert world.pilot.jobs() == [] and world.hooks.started == []
    with world.monitor.connect() as db:
        row = db.execute("SELECT state,project FROM videos WHERE id=?", (vid(1),)).fetchone()
    assert tuple(row) == ("discovered", None)


def test_above_threshold_is_queued_with_visible_justification_below_is_not(world):
    world.enable()
    world.detect(CHANNEL, [vid(1)])
    world.detect(CHANNEL, [vid(2)], COLD)
    assert world.pilot.evaluate() == 1
    job = world.jobs()[vid(1)]
    assert job["state"] == "queued" and vid(2) not in world.jobs()
    why = job["justification"]
    assert why["score"] >= 90 and why["threshold"] == 90
    assert why["authorization"]["note"] == "Contrato de licencia 2026-11" and why["authorization"]["authorized_at"]
    item = next(i for i in world.discovery.browse({"channel": CHANNEL})["items"] if i["id"] == vid(1))
    assert item["state"] == "approved" and "Piloto automático" in item["notes"]
    assert f"umbral 90" in item["notes"] and "Contrato de licencia 2026-11" in item["notes"]
    assert item["rights"] == "pending"  # per-video "cleared" is not required by the pilot


def test_threshold_is_configurable(world):
    world.enable(threshold=40)
    world.detect(CHANNEL, [vid(2)], COLD)
    assert world.pilot.evaluate() == 1


def test_channel_without_authorization_is_not_processed(world):
    world.pilot.settings({"enabled": True})
    with pytest.raises(ValueError, match="autorización"):
        world.pilot.channel({"id": OTHER, "enabled": True, "note": "  "})
    world.detect(OTHER, [vid(1)])
    assert world.pilot.evaluate() == 0
    channels = {c["id"]: c for c in world.pilot.channels()}
    assert channels[OTHER]["pilot"] == 0 and channels[OTHER]["pilot_authorized_at"] is None


def test_restricted_video_stays_blocked(world):
    world.enable()
    world.pilot.settings({"enabled": False})
    world.detect(CHANNEL, [vid(1)])
    world.discovery.review({"action": "edit", "channel": CHANNEL, "video": vid(1), "revision": 0,
                            "request_id": "0" * 32, "rights": "restricted"})
    world.pilot.settings({"enabled": True})
    with pytest.raises(ValueError, match="restringidos"):
        world.pilot.request(CHANNEL, vid(1))
    assert world.pilot.jobs() == []


def test_daily_cap_and_next_day(world):
    world.enable()
    world.detect(CHANNEL, [vid(n) for n in range(5)])
    assert world.pilot.evaluate() == 3
    assert world.pilot.evaluate() == 0
    reasons = {d["video"]: d["code"] for d in world.pilot.decisions()}
    assert sorted(reasons.values()) == ["daily_max", "daily_max"]
    world.now[0] += 12 * 3600  # next UTC day, still inside the 24 h window
    world.now[0] = (world.now[0] // 86400 + 1) * 86400 + 60
    world.pilot.settings({"window_hours": 48})
    assert world.pilot.evaluate() == 2


def test_insufficient_disk_starts_nothing_and_reports(world):
    world.enable()
    world.detect(CHANNEL, [vid(1)])
    world.pilot.evaluate()
    world.hooks.free = 5 * GB
    assert world.pilot.step() == "disk"
    assert world.hooks.started == []
    assert "Espacio insuficiente" in world.jobs()[vid(1)]["error"]
    assert "Espacio insuficiente" in world.pilot.settings()["status"]
    world.hooks.free = 50 * GB
    assert world.pilot.step() == "started"


def test_duplicates_are_never_reprocessed(world, tmp_path):
    world.enable()
    world.detect(CHANNEL, [vid(1), vid(2)])
    with world.monitor.connect(write=True) as db:
        db.execute("UPDATE videos SET project='abcdabcdabcd' WHERE id=?", (vid(1),))
    folder = tmp_path / yt.project_id(CHANNEL, vid(2))
    projects.init_project(folder, "https://www.youtube.com/watch?v=" + vid(2), {}, folder.name)
    assert world.pilot.evaluate() == 0
    world.detect(CHANNEL, [vid(3)])
    assert world.pilot.evaluate() == 1 and world.pilot.evaluate() == 0
    with pytest.raises(ValueError, match="vínculo"):
        world.pilot.request(CHANNEL, vid(3))


def test_switches_off(world):
    world.enable()
    world.pilot.channel({"id": CHANNEL, "enabled": False})
    world.detect(CHANNEL, [vid(1)])
    assert world.pilot.evaluate() == 0
    world.pilot.channel({"id": CHANNEL, "enabled": True, "note": "Contrato de licencia 2026-11"})
    world.pilot.settings({"enabled": False})
    world.detect(CHANNEL, [vid(2)])
    assert world.pilot.evaluate() == 0 and world.pilot.step() is None


def test_older_than_window_only_by_explicit_request(world):
    world.detect(CHANNEL, [vid(1)])
    world.now[0] += 25 * 3600  # vid(1) is now older than the 24 h window
    world.enable()
    world.detect(CHANNEL, [vid(2)])
    assert world.pilot.evaluate() == 1 and set(world.jobs()) == {vid(2)}
    world.pilot.request(CHANNEL, vid(1))
    assert world.jobs()[vid(1)]["retroactive"] == 1
    assert "solicitado explícitamente" in " ".join(world.jobs()[vid(1)]["justification"]["rules"])


def test_sequential_queue_one_project_at_a_time(world):
    world.enable()
    world.detect(CHANNEL, [vid(1), vid(2)])
    world.pilot.evaluate()
    assert world.pilot.step() == "started"
    first = world.hooks.started[0]
    assert first[2] == yt.project_id(CHANNEL, first[1])
    assert world.pilot.step() == "running" and len(world.hooks.started) == 1
    world.hooks.status[first[2]] = "review"
    assert world.pilot.step() == "ready"
    assert world.pilot.step() == "started" and len(world.hooks.started) == 2
    with world.monitor.connect() as db:
        assert db.execute("SELECT project FROM videos WHERE id=?", (first[1],)).fetchone()[0] == first[2]
    world.hooks.idle = False
    assert world.jobs()[first[1]]["state"] == "ready"


def test_busy_studio_waits(world):
    world.enable()
    world.detect(CHANNEL, [vid(1)])
    world.pilot.evaluate()
    world.hooks.idle = False
    assert world.pilot.step() == "busy" and world.hooks.started == []


def test_live_premiere_and_long_videos_are_excluded(world):
    world.enable(max_duration=900)
    world.detect(CHANNEL, [vid(1), vid(2), vid(3)])
    world.pilot.evaluate()
    world.hooks.meta = {"duration": None, "live_status": "is_upcoming"}
    assert world.pilot.step() == "skipped"
    world.hooks.meta = {"duration": 3000.0, "live_status": "was_live"}
    assert world.pilot.step() == "skipped"
    world.hooks.meta = {"duration": 1200.0, "live_status": "not_live"}
    assert world.pilot.step() == "skipped"
    errors = [job["error"] for job in world.pilot.jobs()]
    assert any("estreno" in e for e in errors) and any("directo" in e for e in errors)
    assert any("supera 900" in e for e in errors) and world.hooks.started == []


def test_failure_retries_are_bounded(world):
    world.enable()
    world.detect(CHANNEL, [vid(1)])
    world.pilot.evaluate()
    assert world.pilot.step() == "started"
    ident = world.hooks.started[0][2]
    world.hooks.status[ident] = "failed"
    outcomes = []
    for _ in range(10):
        outcomes.append(world.pilot.step())
        world.now[0] += 3600
        world.hooks.status[ident] = "failed"
        if world.pilot.resubmit() == "resubmitted":
            outcomes.append("resubmitted")
    job = world.jobs()[vid(1)]
    assert job["state"] == "failed" and job["attempts"] == dap.ATTEMPTS
    assert len(world.hooks.retried) == dap.ATTEMPTS - 1
    assert "Falló la descarga" in job["error"]


def test_probe_failure_is_bounded_and_visible(world):
    world.enable()
    world.detect(CHANNEL, [vid(1)])
    world.pilot.evaluate()
    world.hooks.meta = OSError("sin red")
    for _ in range(10):
        world.pilot.step()
        world.now[0] += 3600
    job = world.jobs()[vid(1)]
    assert job["state"] == "failed" and job["attempts"] == dap.ATTEMPTS and world.hooks.started == []


def test_cancel_queued_and_running(world):
    world.enable()
    world.detect(CHANNEL, [vid(1), vid(2)])
    world.pilot.evaluate()
    world.pilot.step()
    running = world.hooks.started[0]
    queued = vid(2) if running[1] == vid(1) else vid(1)
    world.pilot.cancel(CHANNEL, running[1])
    world.pilot.cancel(CHANNEL, queued)
    assert world.hooks.cancelled == [running[2]]
    assert {job["state"] for job in world.pilot.jobs()} == {"cancelled"}
    with pytest.raises(ValueError):
        world.pilot.cancel(CHANNEL, queued)
    assert world.pilot.step() is None and len(world.hooks.started) == 1


def test_migration_is_additive_and_idempotent(world, tmp_path):
    before = world.discovery.sources()
    again = dap.Autopilot(cd.Discovery(world.monitor, tmp_path), **world.hooks.kwargs())
    assert world.discovery.sources() == before and again.settings()["enabled"] is False
    with sqlite3.connect(tmp_path / ".youtube-monitor.sqlite") as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(channels)")}
    assert {"pilot", "pilot_note", "pilot_authorized_at", "mode", "authorized"} <= columns


# ---- new-clip defaults ------------------------------------------------------------------

def test_signature_on_by_default_for_new_vertical_projects_and_can_be_turned_off(tmp_path):
    vertical = projects.create_project(tmp_path, "https://www.youtube.com/watch?v=" + vid(1), {"aspect": "9:16"})
    assert vertical["options"]["signature"] == {"template": signature.TEMPLATE_ID, "watermark": False}
    # Per project/clip: an explicit null in the settings keeps it off.
    off = projects.validate_options({**vertical["options"], "signature": None})
    assert off["signature"] is None
    # Horizontal projects stay without bands (Signature requires 9:16).
    horizontal = projects.create_project(tmp_path, "https://www.youtube.com/watch?v=" + vid(2), {})
    assert horizontal["options"]["signature"] is None and horizontal["options"]["aspect"] == "16:9"
    # Global switch.
    store = export_settings.Store(tmp_path)
    assert store.read()["signature"] is True
    store.save({**store.read(), "signature": False})
    later = projects.create_project(tmp_path, "https://www.youtube.com/watch?v=" + vid(3), {"aspect": "9:16"})
    assert later["options"]["signature"] is None


def test_existing_projects_keep_their_saved_options(tmp_path):
    folder = tmp_path / "abcdabcdabcd"
    state = projects.init_project(folder, "https://www.youtube.com/watch?v=" + vid(1),
                                  {"aspect": "9:16", "use_watermark": True, "signature": None}, folder.name)
    state["options"]["signature"] = None
    projects.save_project(folder, state)
    assert projects.read_project(folder)["options"]["use_watermark"] is True


def test_watermark_off_by_default_and_reactivable(tmp_path):
    project = projects.create_project(tmp_path, "https://www.youtube.com/watch?v=" + vid(1), {})
    assert project["options"]["use_watermark"] is False
    assert export_settings.DEFAULTS["watermark"] is False
    assert projects.validate_options({**project["options"], "use_watermark": True})["use_watermark"] is True
    store = export_settings.Store(tmp_path)
    assert store.save({**store.read(), "watermark": True})["watermark"] is True


def test_http_autopilot_endpoints(tmp_path):
    with running_server(tmp_path) as (httpd, base):
        token = httpd.app.token if hasattr(httpd.app, "token") else None
        snapshot = request(base, "/api/content-discovery/autopilot")
        assert snapshot["settings"]["enabled"] is False and snapshot["jobs"] == []
        updated = request(base, "/api/content-discovery/autopilot/settings", {"threshold": 85}, token=token)
        assert updated["settings"]["threshold"] == 85 and updated["settings"]["enabled"] is False


def test_native_ui_autopilot_panel_status_and_cancel(tmp_path, chromium_page):
    import time
    page, expect = chromium_page
    with running_server(tmp_path) as (server, base):
        app = server.app
        app.autopilot_stop.set()  # drive the queue by hand; no project is ever started here
        app.channels.close()
        feed = Feed()
        app.channels.feed = feed
        app.channels.action("add", {"source": CHANNEL, "mode": "discover", "interval": 180})
        rules = app.discovery.rules()
        app.discovery.rules({"weights": rules["weights"], "revision": rules["revision"],
                             "topics": [{"name": "Energía", "keywords": ["energía", "solar", "baterías"]}]})
        feed.data[CHANNEL] = ("Canal piloto", [{"id": vid(1), "title": HOT[0], "description": HOT[1],
                                                "published": int(time.time()) - 60}])
        app.channels.poll()
        page.goto(base)
        page.get_by_role("button", name="Content Discovery", exact=True).click()
        page.get_by_role("tab", name="Fuentes").click()
        page.get_by_text("Piloto automático", exact=True).click()
        expect(page.locator("#discovery-autopilot-status")).to_have_text("Piloto desactivado.")
        panel = page.locator("#discovery-autopilot-form")
        expect(panel.get_by_label("Umbral de puntuación")).to_have_value("90")
        panel.get_by_label("Activar piloto automático").check()
        panel.get_by_role("button", name="Guardar piloto").click()
        expect(page.locator("#discovery-autopilot-status")).to_contain_text("Activo desde")
        channel = page.locator(f'[data-pilot-channel="{CHANNEL}"]')
        channel.get_by_label("Piloto activo en este canal").check()
        channel.get_by_role("button", name="Guardar canal").click()
        expect(page.locator("#discovery-feedback")).to_contain_text("autorización")
        channel = page.locator(f'[data-pilot-channel="{CHANNEL}"]')
        channel.get_by_label("Piloto activo en este canal").check()
        channel.get_by_label("Nota de autorización (obligatoria)").fill("Licencia firmada 2026-12")
        channel.get_by_role("button", name="Guardar canal").click()
        expect(page.locator("#discovery-feedback")).to_have_text("Piloto actualizado.")
        # Published within the window: it is queued without pressing anything.
        assert app.autopilot.evaluate() == 1
        page.get_by_role("tab", name="Descubrir").click()
        page.get_by_role("tab", name="Fuentes").click()  # the panel stays open across tabs
        jobs = page.locator("#discovery-autopilot-jobs")
        expect(jobs).to_contain_text("En cola")
        jobs.get_by_role("button", name="Cancelar").click()
        expect(jobs).to_contain_text("Cancelado")
        assert not list(tmp_path.glob("*/project.json"))
