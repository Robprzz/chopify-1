"""Autopilot recent window: no button, visible reasons, stable authorization, no duplicates. No network."""
import pytest

from test_discovery_autopilot import CHANNEL, COLD, HOT, OTHER, Feed, World, vid
from test_dashboard import request, running_server
from test_studio_navigation import chromium_page  # noqa: F401

WARM = ("Energía en el hogar", "Consejos generales.")  # one keyword: lower score than HOT


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def publish(world, channel, video, kind=HOT, age=60, description=None):
    """Make the monitor detect a video published `age` seconds ago (no time advance)."""
    known = [item for item in world.feed.data.get(channel, ("Canal", []))[1] if item["id"] != video]
    item = {"id": video, "title": kind[0], "description": kind[1] if description is None else description,
            "published": world.now[0] - age}
    world.feed.data[channel] = ("Canal", known + [item])
    with world.monitor.connect(write=True) as db:
        db.execute("UPDATE channels SET next_check=CASE WHEN id=? THEN 0 ELSE 9e18 END", (channel,))
    world.monitor.poll()


def reasons(world):
    return {row["video"]: row for row in world.pilot.decisions()}


def test_recent_video_enters_without_button_and_low_score_shows_why(world):
    publish(world, CHANNEL, vid(1))
    publish(world, CHANNEL, vid(2), COLD)
    world.now[0] += 600
    world.enable()  # activated after detection: recent videos still enter on their own
    assert world.pilot.evaluate() == 1
    assert world.jobs()[vid(1)]["state"] == "queued"
    why = reasons(world)[vid(2)]
    assert why["code"] == "score" and "por debajo del umbral 90" in why["reason"]
    status = world.pilot.reasons([(CHANNEL, vid(1)), (CHANNEL, vid(2))])
    assert status[(CHANNEL, vid(1))]["job"] == "queued"
    assert status[(CHANNEL, vid(2))]["reason"].startswith("Puntuación")
    assert world.pilot.step() == "started" and world.hooks.started[0][1] == vid(1)


def test_outside_window_is_not_queued_and_says_so_manual_button_still_works(world):
    world.enable()
    publish(world, CHANNEL, vid(1), age=30 * 3600)
    publish(world, CHANNEL, vid(2), age=23 * 3600)
    assert world.pilot.evaluate() == 1 and set(world.jobs()) == {vid(2)}
    assert reasons(world)[vid(1)]["code"] == "window"
    assert "24 h" in reasons(world)[vid(1)]["reason"]
    world.pilot.request(CHANNEL, vid(1))
    assert world.jobs()[vid(1)]["retroactive"] == 1 and vid(1) not in reasons(world)


def test_video_leaving_the_window_gets_the_window_reason(world):
    world.enable(daily_max=1)
    publish(world, CHANNEL, vid(1))
    publish(world, CHANNEL, vid(2), age=120)
    assert world.pilot.evaluate() == 1
    assert reasons(world)[vid(2)]["code"] == "daily_max"
    world.now[0] += 25 * 3600
    assert world.pilot.evaluate() == 0
    assert reasons(world)[vid(2)]["code"] == "window"


def test_configurable_window_hours(world):
    world.enable(window_hours=2)
    publish(world, CHANNEL, vid(1), age=3 * 3600)
    assert world.pilot.evaluate() == 0 and reasons(world)[vid(1)]["code"] == "window"
    world.pilot.settings({"window_hours": 4})
    assert world.pilot.evaluate() == 1
    with pytest.raises(ValueError):
        world.pilot.settings({"window_hours": 49})  # always shorter than the shortest retention


def test_order_is_score_then_date(world):
    world.enable(daily_max=1, threshold=50)
    publish(world, CHANNEL, vid(1), WARM, age=60)        # newer, lower score
    publish(world, CHANNEL, vid(2), HOT, age=7200)       # older, higher score
    assert world.pilot.evaluate() == 1 and set(world.jobs()) == {vid(2)}
    assert reasons(world)[vid(1)]["code"] == "daily_max"
    # Equal scores: the newest first.
    world.pilot.settings({"daily_max": 2})
    publish(world, CHANNEL, vid(3), WARM, age=30)
    assert world.pilot.evaluate() == 1 and vid(3) in world.jobs() and vid(1) not in world.jobs()


def test_daily_max_reason(world):
    world.enable(daily_max=2)
    for n in range(4):
        publish(world, CHANNEL, vid(n), age=60 + n)
    assert world.pilot.evaluate() == 2
    assert [row["code"] for row in reasons(world).values()] == ["daily_max", "daily_max"]
    assert "máximo diario de 2" in next(iter(reasons(world).values()))["reason"]


def test_channel_without_authorization_reason(world):
    world.pilot.settings({"enabled": True})
    publish(world, OTHER, vid(1))
    assert world.pilot.evaluate() == 0
    assert reasons(world)[vid(1)]["code"] == "unauthorized"
    assert "autorización" in reasons(world)[vid(1)]["reason"]


def test_restricted_and_linked_reasons(world):
    world.enable()
    publish(world, CHANNEL, vid(1))
    publish(world, CHANNEL, vid(2))
    world.discovery.review({"action": "edit", "channel": CHANNEL, "video": vid(1), "revision": 0,
                            "request_id": "1" * 32, "rights": "restricted"})
    with world.monitor.connect(write=True) as db:
        db.execute("UPDATE videos SET project='abcdabcdabcd' WHERE id=?", (vid(2),))
    assert world.pilot.evaluate() == 0
    assert reasons(world)[vid(1)]["code"] == "restricted"
    assert reasons(world)[vid(2)]["code"] == "linked"


def test_live_duration_and_disk_reasons_are_visible_on_the_job(world):
    world.enable(max_duration=900)
    publish(world, CHANNEL, vid(1))
    world.pilot.evaluate()
    world.hooks.free = 1024 ** 3
    assert world.pilot.step() == "disk"
    assert "Espacio insuficiente" in world.pilot.reasons([(CHANNEL, vid(1))])[(CHANNEL, vid(1))]["reason"]
    world.hooks.free = 100 * 1024 ** 3
    world.hooks.meta = {"duration": 1200.0, "live_status": "not_live"}
    assert world.pilot.step() == "skipped"
    status = world.pilot.reasons([(CHANNEL, vid(1))])[(CHANNEL, vid(1))]
    assert status["job"] == "skipped" and "supera 900" in status["reason"]


def test_editing_the_note_does_not_reset_eligibility(world):
    world.enable()
    first = {c["id"]: c for c in world.pilot.channels()}[CHANNEL]["pilot_authorized_at"]
    world.now[0] += 3600
    world.pilot.channel({"id": CHANNEL, "enabled": True, "note": "Contrato de licencia 2026-11, anexo B"})
    channel = {c["id"]: c for c in world.pilot.channels()}[CHANNEL]
    assert channel["pilot_authorized_at"] == first
    assert channel["pilot_note"] == "Contrato de licencia 2026-11, anexo B"
    publish(world, CHANNEL, vid(1), age=1800)  # published before the edit, after authorization
    assert world.pilot.evaluate() == 1
    # Switching the channel off and on again is a new authorization.
    world.pilot.channel({"id": CHANNEL, "enabled": False})
    world.now[0] += 60
    world.pilot.channel({"id": CHANNEL, "enabled": True, "note": "Nueva licencia"})
    assert {c["id"]: c for c in world.pilot.channels()}[CHANNEL]["pilot_authorized_at"] == world.now[0]


def test_reevaluates_videos_without_data_while_in_window(world):
    world.enable()
    publish(world, CHANNEL, vid(1), ("Novedades", ""), description="")
    assert world.pilot.evaluate() == 0 and reasons(world)[vid(1)]["code"] == "score"
    world.now[0] += 600
    publish(world, CHANNEL, vid(1), ("Novedades", ""), age=660, description=HOT[0] + " " + HOT[1])
    assert world.pilot.evaluate() == 1 and vid(1) not in reasons(world)


def test_one_evaluation_per_cycle_and_no_duplicates(world):
    world.enable(daily_max=10)
    for n in range(3):
        publish(world, CHANNEL, vid(n), age=60 + n)
    publish(world, CHANNEL, vid(9), COLD)
    assert world.pilot.evaluate() == 3
    stamp = reasons(world)[vid(9)]["evaluated_at"]
    for _ in range(3):
        world.now[0] += 5
        assert world.pilot.evaluate() == 0
    assert len(world.pilot.jobs()) == 3 and reasons(world)[vid(9)]["evaluated_at"] == stamp
    with pytest.raises(ValueError, match="vínculo"):
        world.pilot.request(CHANNEL, vid(0))
    world.pilot.step()
    assert len(world.hooks.started) == 1


def test_switched_off_pilot_records_nothing(world):
    publish(world, CHANNEL, vid(1))
    assert world.pilot.evaluate() == 0 and world.pilot.decisions() == []


def test_http_browse_carries_the_pilot_reason(tmp_path):
    with running_server(tmp_path) as (server, base):
        app = server.app
        app.autopilot_stop.set()
        app.channels.close()
        feed = Feed()
        app.channels.feed = feed
        app.channels.action("add", {"source": CHANNEL, "mode": "discover", "interval": 180})
        import time
        feed.data[CHANNEL] = ("Canal", [{"id": vid(1), "title": COLD[0], "description": COLD[1],
                                         "published": int(time.time()) - 60}])
        app.channels.poll()
        app.autopilot.settings({"enabled": True})
        app.autopilot.evaluate()
        items = request(base, "/api/content-discovery?state=inbox")["items"]
        assert items[0]["pilot"]["code"] == "unauthorized"
        snapshot = request(base, "/api/content-discovery/autopilot")
        assert snapshot["decisions"][0]["video"] == vid(1)


def test_native_ui_shows_why_it_did_not_enter(tmp_path, chromium_page):
    import time
    page, expect = chromium_page
    with running_server(tmp_path) as (server, base):
        app = server.app
        app.autopilot_stop.set()
        app.channels.close()
        feed = Feed()
        app.channels.feed = feed
        app.channels.action("add", {"source": CHANNEL, "mode": "discover", "interval": 180})
        rules = app.discovery.rules()
        app.discovery.rules({"weights": rules["weights"], "revision": rules["revision"],
                             "topics": [{"name": "Energía", "keywords": ["energía", "solar", "baterías"]}]})
        feed.data[CHANNEL] = ("Canal piloto", [{"id": vid(1), "title": COLD[0], "description": COLD[1],
                                                "published": int(time.time()) - 60}])
        app.channels.poll()
        app.autopilot.settings({"enabled": True, "window_hours": 12})
        app.autopilot.channel({"id": CHANNEL, "enabled": True, "note": "Licencia firmada 2026-12"})
        assert app.autopilot.evaluate() == 0
        page.goto(base)
        page.get_by_role("button", name="Content Discovery", exact=True).click()
        card = page.locator(".discovery-video").first
        expect(card).to_contain_text("Por qué no entró al piloto: Puntuación")
        card.get_by_role("button", name="Vista previa y revisión").click()
        expect(page.locator("#discovery-pilot-reason")).to_contain_text("por debajo del umbral 90")
        page.locator("#discovery-close-review").click()
        page.get_by_role("tab", name="Fuentes").click()
        page.get_by_text("Piloto automático", exact=True).click()
        expect(page.locator("#discovery-autopilot-form").get_by_label("Ventana de recientes (horas)")).to_have_value("12")
        expect(page.locator("#discovery-autopilot-decisions")).to_contain_text("por debajo del umbral 90")
        assert not list(tmp_path.glob("*/project.json"))
