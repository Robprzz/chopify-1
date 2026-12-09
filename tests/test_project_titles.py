"""Video titles as project names: creation, lazy backfill, safety and presentation. No network."""
import json
import sqlite3
import threading
import time

import pytest

import project_titles
import projects
from test_dashboard import request, running_server, server  # noqa: F401

URL = "https://www.youtube.com/watch?v=abcdefghijk"
VIDEO = "abcdefghijk"


def make(tmp_path, ident="aaaaaaaaaaaa", source=URL, **extra):
    state = projects.init_project(tmp_path / ident, source, {"device": "auto"}, ident)
    state.update(extra)
    projects.save_project(tmp_path / ident, state)
    return state


# --- Sanitizing -------------------------------------------------------------------------------

def test_title_is_cleaned_as_untrusted_text():
    raw = "  <img src=x onerror=alert(1)>\x00\x07 Hola\n\tmundo\u202e\u200b  "
    assert project_titles.clean_title(raw) == "<img src=x onerror=alert(1)> Hola mundo"
    long = "Título " * 100
    cleaned = project_titles.clean_title(long)
    assert len(cleaned) == project_titles.MAX_TITLE and cleaned.endswith("…")
    # yt-dlp falls back to the URL as "title" when it cannot read metadata: that is not a title.
    assert project_titles.clean_title(URL, URL) == ""
    assert project_titles.clean_title("https://other.example/x") == ""
    assert project_titles.clean_title(None) == "" and project_titles.clean_title("\x00 \n") == ""
    # Emoji sequences survive.
    assert project_titles.clean_title("Familia 👨\u200d👩\u200d👧") == "Familia 👨\u200d👩\u200d👧"


def test_display_name_priority_and_local_files(tmp_path):
    state = {"source": URL}
    assert project_titles.display_name(state) == "www.youtube.com/watch?v=abcdefghijk"
    state["title"] = "Entrevista completa"
    assert project_titles.display_name(state) == "Entrevista completa"
    state["name"] = "Mi corte"
    assert project_titles.display_name(state) == "Mi corte"
    # Accepting the old rename prompt default stored the link: that is not a manual name.
    state["name"] = "www.youtube.com/watch?v=abcdefghijk"
    assert project_titles.display_name(state) == "Entrevista completa"
    assert project_titles.display_name({"source": r"C:\Videos\clase 1.mp4"}) == "clase 1.mp4"
    assert project_titles.display_name({"source": str(tmp_path / "dir" / "a.mkv")}) == "a.mkv"


# --- Creation and metadata ----------------------------------------------------------------------

def test_new_project_keeps_title_separate_from_manual_name(tmp_path):
    state = projects.init_project(tmp_path / "p", URL, {}, "bbbbbbbbbbbb", title="<b>Directo</b>\x1b")
    assert state["title"] == "<b>Directo</b>" and state["title_origin"] == "discovery"
    assert "name" not in state and project_titles.display_name(state) == "<b>Directo</b>"
    # The folder and id never derive from the title.
    assert (tmp_path / "p" / "project.json").is_file() and state["id"] == "bbbbbbbbbbbb"


@pytest.mark.parametrize("manual", [None, "Nombre a mano"])
def test_metadata_read_fills_title_and_never_overwrites_manual_name(tmp_path, monkeypatch, manual):
    extra = {"name": manual} if manual else {}
    make(tmp_path, **extra)
    monkeypatch.setattr(projects.ingest, "probe_source", lambda source, **kw: {
        "source": source, "url": True, "title": "Título real\u0000", "duration": 30, "estimated_size": 10})
    monkeypatch.setattr(projects.ingest, "check_disk", lambda *args: None)

    def stop(*args, **kwargs):
        raise RuntimeError("detenido tras leer metadatos")
    monkeypatch.setattr(projects.dt, "resolve_source", stop)
    with pytest.raises(RuntimeError):
        projects.run_project(tmp_path / "aaaaaaaaaaaa", action="prepare")
    saved = projects.read_project(tmp_path / "aaaaaaaaaaaa")
    assert saved["title"] == "Título real" and saved["title_origin"] == "metadata"
    assert saved.get("name") == manual
    assert project_titles.display_name(saved) == (manual or "Título real")
    assert saved["id"] == "aaaaaaaaaaaa" and saved["source"] == URL


def test_failed_metadata_read_keeps_link(tmp_path, monkeypatch):
    make(tmp_path)
    # ingest._probe_url returns title=url when yt-dlp fails.
    monkeypatch.setattr(projects.ingest, "probe_source", lambda source, **kw: {
        "source": source, "url": True, "title": source, "duration": None})
    monkeypatch.setattr(projects.ingest, "check_disk", lambda *args: None)
    monkeypatch.setattr(projects.dt, "resolve_source", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        projects.run_project(tmp_path / "aaaaaaaaaaaa", action="prepare")
    saved = projects.read_project(tmp_path / "aaaaaaaaaaaa")
    assert "title" not in saved
    assert project_titles.display_name(saved) == "www.youtube.com/watch?v=abcdefghijk"


# --- Lazy backfill ------------------------------------------------------------------------------

def writer(root):
    def write(ident, update):
        state = projects.read_project(root / ident)
        if not update(state):
            return False
        projects.save_project(root / ident, state)
        return True
    return write


def test_old_project_backfills_from_stored_metadata_without_network(tmp_path):
    make(tmp_path, source_meta={"title": "Desde metadatos guardados", "url": True})
    probes = []
    fill = project_titles.Backfill(writer(tmp_path), probe=probes.append, network=True)
    state = fill.resolve("aaaaaaaaaaaa", projects.read_project(tmp_path / "aaaaaaaaaaaa"))
    assert state["title"] == "Desde metadatos guardados"
    assert projects.read_project(tmp_path / "aaaaaaaaaaaa")["title"] == "Desde metadatos guardados"
    assert probes == []


def test_old_project_backfills_from_discovery_before_network(tmp_path):
    make(tmp_path, name="Manual")
    fill = project_titles.Backfill(writer(tmp_path), local=lambda state: "De Discovery",
                                   probe=lambda url: pytest.fail("no network"), network=True)
    fill.resolve("aaaaaaaaaaaa", projects.read_project(tmp_path / "aaaaaaaaaaaa"))
    saved = projects.read_project(tmp_path / "aaaaaaaaaaaa")
    assert saved["title"] == "De Discovery" and saved["name"] == "Manual"
    assert project_titles.display_name(saved) == "Manual"


def test_network_backfill_is_background_bounded_and_concurrency_limited(tmp_path):
    for index in range(5):
        make(tmp_path, ident=f"{index:012x}", source=f"https://youtu.be/abcdefghij{index}")
    active, peak, gate = [0], [0], threading.Event()
    lock = threading.Lock()

    def probe(url):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        gate.wait(5)
        with lock:
            active[0] -= 1
        return "" if url.endswith("0") else f"Video {url[-1]}"

    fill = project_titles.Backfill(writer(tmp_path), probe=probe, workers=2, network=True)
    started = time.monotonic()
    for index in range(5):
        ident = f"{index:012x}"
        state = fill.resolve(ident, projects.read_project(tmp_path / ident))
        assert "title" not in state  # listing returns immediately, link still shown
    assert time.monotonic() - started < 1
    gate.set()
    fill.wait()
    assert peak[0] <= 2
    assert projects.read_project(tmp_path / f"{3:012x}")["title"] == "Video 3"
    failed = projects.read_project(tmp_path / f"{0:012x}")
    assert "title" not in failed and failed["title_lookup"]["attempts"] == 1
    assert project_titles.display_name(failed) == "youtu.be/abcdefghij0"


def test_retries_are_bounded_with_backoff(tmp_path):
    now = [1_000_000.0]
    make(tmp_path)
    calls = []
    fill = project_titles.Backfill(writer(tmp_path), probe=lambda url: calls.append(url) or "",
                                   clock=lambda: now[0], network=True)
    for _ in range(10):
        fill.resolve("aaaaaaaaaaaa", projects.read_project(tmp_path / "aaaaaaaaaaaa"))
        fill.wait()
        fill.resolve("aaaaaaaaaaaa", projects.read_project(tmp_path / "aaaaaaaaaaaa"))  # inside backoff
        fill.wait()
        now[0] += 24 * 3600
    assert len(calls) == project_titles.LOOKUP_ATTEMPTS


def test_non_youtube_and_local_sources_never_hit_network(tmp_path):
    video = tmp_path / "clase.mp4"
    video.write_bytes(b"0")
    make(tmp_path, ident="aaaaaaaaaaaa", source=str(video))
    make(tmp_path, ident="bbbbbbbbbbbb", source="https://example.com/v.mp4")
    fill = project_titles.Backfill(writer(tmp_path), probe=lambda url: pytest.fail("no network"), network=True)
    for ident in ("aaaaaaaaaaaa", "bbbbbbbbbbbb"):
        fill.resolve(ident, projects.read_project(tmp_path / ident))
    fill.wait()
    assert project_titles.display_name(projects.read_project(tmp_path / "aaaaaaaaaaaa")) == "clase.mp4"


def test_probe_title_simulated_yt_dlp(tmp_path):
    class Result:
        stdout = json.dumps({"title": "Simulado\x07 <script>"})
    seen = {}

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, timeout=kwargs["timeout"])
        return Result()
    assert project_titles.probe_title(URL, run=run) == "Simulado <script>"
    assert "--no-cookies" in seen["cmd"] and seen["timeout"] == project_titles.LOOKUP_TIMEOUT

    def timeout(cmd, **kwargs):
        raise project_titles.subprocess.TimeoutExpired(cmd, 1)
    assert project_titles.probe_title(URL, run=timeout) == ""


# --- Studio API ---------------------------------------------------------------------------------

def test_api_returns_title_and_display_name_and_backfills_safely(server, tmp_path):
    httpd, base = server
    make(tmp_path, ident="aaaaaaaaaaaa", source_meta={"title": "Guardado <i>x</i>"})
    make(tmp_path, ident="bbbbbbbbbbbb", name="Manual")
    listed = {p["id"]: p for p in request(base, "/api/projects")["projects"]}
    assert listed["aaaaaaaaaaaa"]["title"] == "Guardado <i>x</i>"
    assert listed["aaaaaaaaaaaa"]["display_name"] == "Guardado <i>x</i>"
    assert listed["aaaaaaaaaaaa"]["source"] == URL
    assert listed["bbbbbbbbbbbb"]["display_name"] == "Manual" and listed["bbbbbbbbbbbb"]["title"] is None
    assert projects.read_project(tmp_path / "aaaaaaaaaaaa")["title"] == "Guardado <i>x</i>"
    detail = request(base, "/api/projects/aaaaaaaaaaaa")["project"]
    assert detail["display_name"] == "Guardado <i>x</i>"
    # Renaming keeps the title and returns the presentation fields.
    renamed = request(base, "/api/projects/aaaaaaaaaaaa/manage", {"action": "rename", "name": "Corte"},
                      token=httpd.app.token)
    assert renamed["display_name"] == "Corte" and renamed["title"] == "Guardado <i>x</i>"
    assert sorted(p.name for p in tmp_path.iterdir() if (p / "project.json").exists()) == [
        "aaaaaaaaaaaa", "bbbbbbbbbbbb"]


def test_busy_project_is_not_written(server, tmp_path, monkeypatch):
    httpd, base = server
    make(tmp_path, source_meta={"title": "Guardado"})
    monkeypatch.setattr(httpd.app, "busy", lambda ident: True)
    before = (tmp_path / "aaaaaaaaaaaa" / "project.json").read_bytes()
    assert request(base, "/api/projects")["projects"][0]["display_name"] == "Guardado"
    assert (tmp_path / "aaaaaaaaaaaa" / "project.json").read_bytes() == before


def test_manual_url_import_reuses_discovery_title_and_exports_use_it(server, tmp_path):
    httpd, base = server
    app = httpd.app
    _insert_video(app, VIDEO, "Título de Discovery")
    project, reused = app.import_project(URL, {"device": "auto"}, None)
    assert not reused and project["title"] == "Título de Discovery" and "name" not in project
    clips = tmp_path / project["id"] / "clips"
    clips.mkdir()
    (clips / "clip_01.mp4").write_bytes(b"0")
    names = {item["project"]: item["project_name"] for item in app.tiktok.exports()}
    assert names[project["id"]] == "Título de Discovery"


def _insert_video(app, video, title):
    """Insert a Content Discovery row using whatever NOT NULL columns the schema requires."""
    with app.channels.connect():
        pass  # creates the schema
    db = sqlite3.connect(app.channels.path)
    try:
        db.execute("PRAGMA foreign_keys=OFF")
        info = db.execute("PRAGMA table_info(videos)").fetchall()
        values = {"channel": "UC" + "a" * 22, "id": video, "title": title, "published": 1.0,
                  "state": "pending", "description": "", "detected_at": 1.0}
        for _, name, kind, notnull, default, _ in info:
            if notnull and default is None and name not in values:
                values[name] = 0 if "INT" in kind.upper() or "REAL" in kind.upper() else ""
        columns = [name for name in values if name in {row[1] for row in info}]
        db.execute(f"INSERT INTO videos({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
                   [values[name] for name in columns])
        db.commit()
    finally:
        db.close()


def test_pilot_and_monitor_create_projects_with_title(tmp_path, monkeypatch):
    with running_server(tmp_path) as (httpd, base):
        app = httpd.app
        channel = "UC" + "b" * 22
        app.channels.action("add", {"source": channel, "authorized": True, "reason": "Propio",
                                    "preferred": 60, "maximum": 2, "template": "inherit", "render": True})
        monkeypatch.setattr(app, "enqueue", lambda *args: None)
        item = {"id": "zzzzzzzzzzz", "channel": channel, "published": 5, "reason": "Propio",
                "state": "pending", "title": "Monitor <b>nuevo</b>\x00"}
        assert app._monitor_project(item, "cccccccccccc")[0] == "queued"
        saved = request(base, "/api/projects/cccccccccccc")["project"]
        assert saved["title"] == "Monitor <b>nuevo</b>" and saved["display_name"] == "Monitor <b>nuevo</b>"

        _insert_video(app, "yyyyyyyyyyy", "Piloto: título")
        with app.channels.connect(write=True) as db:
            db.execute("UPDATE videos SET channel=? WHERE id=?", (channel, "yyyyyyyyyyy"))
        app._pilot_project(channel, "yyyyyyyyyyy", "dddddddddddd", {"score": 9})
        pilot = projects.read_project(tmp_path / "dddddddddddd")
        assert pilot["title"] == "Piloto: título" and pilot["title_origin"] == "discovery"
        assert pilot["source"] == "https://www.youtube.com/watch?v=yyyyyyyyyyy"


# --- Chromium: Projects list and detail ----------------------------------------------------------

from test_studio_navigation import chromium_page  # noqa: E402,F401


def test_projects_list_and_detail_show_titles_in_chromium(server, tmp_path, chromium_page):
    httpd, base = server
    hostile = "<img src=x onerror=window.__xss=1> " + "Título larguísimo " * 20
    make(tmp_path, ident="aaaaaaaaaaaa", title=project_titles.clean_title(hostile), title_origin="metadata")
    make(tmp_path, ident="bbbbbbbbbbbb", source="https://www.youtube.com/watch?v=bbbbbbbbbbb")
    local = tmp_path / "media" / "clase final.mp4"
    local.parent.mkdir()
    local.write_bytes(b"0")
    make(tmp_path, ident="cccccccccccc", source=str(local))
    make(tmp_path, ident="dddddddddddd", name="Nombre manual", title="Título del video")
    page, expect = chromium_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1100, "height": 900})
    page.goto(base)
    page.locator("#show-projects").click()
    entries = page.locator(".project-entry")
    expect(entries).to_have_count(4)
    names = page.locator(".project-entry .project-name")
    texts = names.all_inner_texts()
    long_title = project_titles.clean_title(hostile)
    assert long_title in texts
    assert "www.youtube.com/watch?v=bbbbbbbbbbb" in texts
    assert "clase final.mp4" in texts and str(local) not in " ".join(texts)
    assert "Nombre manual" in texts and "Título del video" not in texts
    assert page.evaluate("window.__xss") is None
    assert page.locator(".project-entry img").count() == 0
    hostile_name = names.filter(has_text="Título larguísimo")
    assert hostile_name.get_attribute("title") == long_title
    assert hostile_name.evaluate("el => getComputedStyle(el).textOverflow") == "ellipsis"
    assert hostile_name.evaluate("el => el.scrollWidth > el.clientWidth")
    # A long title must not widen the list (actions stay visible).
    assert page.evaluate("""() => [...document.querySelectorAll('.project-entry')].every(entry =>
        entry.getBoundingClientRect().right <= document.querySelector('#projects').getBoundingClientRect().right + 1)""")
    link = page.locator(".project-entry .project-source-link").first
    expect(link).to_have_text("Abrir en YouTube")
    assert link.get_attribute("href").startswith("https://www.youtube.com/watch?v=")
    assert link.get_attribute("rel") == "noopener noreferrer"

    page.locator('.project-entry button[data-id="aaaaaaaaaaaa"]').click()
    heading = page.locator("#project-title")
    expect(heading).to_have_text(long_title)
    assert heading.get_attribute("title") == long_title
    expect(page.locator("#project-source a")).to_have_text("Abrir en YouTube")
    assert page.locator("#project-source a").get_attribute("title") == URL
    assert page.evaluate("window.__xss") is None

    page.locator("#show-projects").click()
    page.locator('.project-entry button[data-id="cccccccccccc"]').click()
    expect(heading).to_have_text("clase final.mp4")
    expect(page.locator("#project-source")).to_have_text("clase final.mp4")
    assert not errors, errors


def test_telegram_summary_names_the_video_not_the_host(tmp_path):
    import types

    import telegram_gateway
    make(tmp_path, title="Entrevista <b>larga</b> " + "x" * 200)
    gateway = object.__new__(telegram_gateway.Gateway)
    gateway.app = types.SimpleNamespace(root=tmp_path)
    row = {"report": json.dumps({"duration": 30.0, "speech_coverage": 0.9}), "remote_review": None,
           "project": "aaaaaaaaaaaa", "finished": None, "detection": 8.0, "editorial": 7.0, "priority": 7.5,
           "filename": "clip_01.mp4"}
    text = gateway._summary(row, {"title": "Clip", "description": "Desc", "hashtags": ["#a"]})
    assert "www.youtube.com" not in text
    assert "Entrevista <b>larga</b> xxx" in text and "…" in text
