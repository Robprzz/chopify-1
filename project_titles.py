"""Human-readable project titles derived from video metadata.

A project keeps two independent fields in project.json:

* ``name``  – set only by the user through "Renombrar". Never written here.
* ``title`` – the video title taken from Content Discovery or yt-dlp metadata
  (additive field, with ``title_origin``). Filled lazily and never used as a path.

``display_name`` picks the manual name, then the title, then a readable fallback
(the URL without scheme, or the local file name without its folder).
Titles are untrusted text: control and bidi characters are stripped, whitespace is
collapsed and the length is capped. HTML escaping happens where text is rendered.
"""
import json
import re
import subprocess
import sys
import threading
import time
import unicodedata
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

MAX_TITLE = 200
LOOKUP_TIMEOUT = 45
LOOKUP_ATTEMPTS = 3
LOOKUP_BACKOFF = 15 * 60
LOOKUP_WORKERS = 2
FALLBACK_URL_LENGTH = 65
# Network lookups (yt-dlp) for projects without a stored title. Tests turn this off.
NETWORK = True
_SPACES = re.compile(r"\s+")


def _is_url(value):
    return isinstance(value, str) and urlsplit(value.strip()).scheme in {"http", "https"}


def clean_title(value, source=None):
    """Return a safe single-line title, or "" when nothing usable remains."""
    if not isinstance(value, str):
        return ""
    text = "".join(" " if char.isspace() else char for char in value
                   if char.isspace() or char == "\u200d" or unicodedata.category(char)[0] != "C")
    text = _SPACES.sub(" ", text).strip()
    text = shorten(text, MAX_TITLE)
    if not text or _is_url(text):
        return ""
    if isinstance(source, str) and text == source.strip():
        return ""
    return text


def shorten(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def fallback_name(source):
    """What the UI showed before titles existed: URL without scheme, or file name."""
    source = str(source or "").strip()
    if _is_url(source):
        return re.sub(r"^https?://", "", source)[:FALLBACK_URL_LENGTH]
    return re.split(r"[\\/]", source.rstrip("\\/"))[-1] or source


def is_manual_name(state):
    """A rename counts unless it merely repeats the link (the old rename prompt default)."""
    name = state.get("name")
    if not isinstance(name, str) or not name.strip():
        return False
    name, source = name.strip(), str(state.get("source") or "").strip()
    if name == source or (_is_url(source) and name == fallback_name(source)):
        return False
    return True


def display_name(state):
    if is_manual_name(state):
        return state["name"].strip()
    return clean_title(state.get("title"), state.get("source")) or fallback_name(state.get("source"))


def stored_title(state):
    """A title already on disk: the explicit field, then saved yt-dlp/Instagram metadata."""
    source = state.get("source")
    title = clean_title(state.get("title"), source)
    if title:
        return title, state.get("title_origin") or "metadata"
    meta = state.get("source_meta")
    if _is_url(source) and isinstance(meta, dict):
        title = clean_title(meta.get("title"), source)
        if title:
            return title, "metadata"
    return "", None


def apply_title(state, title, origin):
    """Set the metadata title only when none exists. Returns True when state changed."""
    title = clean_title(title, state.get("source"))
    if not title or clean_title(state.get("title"), state.get("source")):
        return False
    state["title"] = title
    state["title_origin"] = origin
    state.pop("title_lookup", None)
    return True


def public(state):
    """Copy of a project state for the API with the presentation fields added."""
    return {**state, "title": clean_title(state.get("title"), state.get("source")) or None,
            "display_name": display_name(state)}


def youtube_video(source):
    if not _is_url(source):
        return None
    try:
        import youtube_monitor
        return youtube_monitor.video_id(urlsplit(source.strip()))
    except (ImportError, ValueError):
        return None


def needs_lookup(state, now=None):
    """Only YouTube URLs without a title, a bounded number of times, with backoff."""
    if stored_title(state)[0] or not youtube_video(state.get("source")):
        return False
    lookup = state.get("title_lookup") if isinstance(state.get("title_lookup"), dict) else {}
    attempts = lookup.get("attempts") if type(lookup.get("attempts")) is int else 0
    last = lookup.get("last") if isinstance(lookup.get("last"), (int, float)) else 0
    return attempts < LOOKUP_ATTEMPTS and (now or time.time()) - last >= LOOKUP_BACKOFF * max(1, attempts)


def probe_title(url, timeout=LOOKUP_TIMEOUT, run=subprocess.run):
    """Ask yt-dlp for the public title only. Returns "" on any failure."""
    try:
        result = run([sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cookies",
                      "--no-cookies-from-browser", "--socket-timeout", "20", "--retries", "1",
                      "--skip-download", "--no-playlist", "--no-warnings", "--dump-single-json", url],
                     capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                     check=True, **_hidden_window())
        data = json.loads(result.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return ""
    return clean_title(data.get("title") if isinstance(data, dict) else None, url)


def _hidden_window():
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


class Backfill:
    """Fill missing titles without blocking requests.

    ``local(state)`` returns a title already known elsewhere (Content Discovery).
    ``write(project_id, update)`` applies ``update(state) -> bool`` safely (the
    Studio skips busy projects). Network lookups run on at most ``workers`` daemon
    threads, each with a timeout, and are retried a bounded number of times.
    """

    def __init__(self, write, local=None, probe=None, workers=LOOKUP_WORKERS, clock=time.time, network=None):
        self.write, self.local, self.probe, self.clock = write, local, probe, clock
        self.network = network
        self.workers = max(1, int(workers))
        self.queue = deque()
        self.queued = set()
        self.lock = threading.Lock()
        self.threads = []
        self.stopped = False

    def resolve(self, project_id, state):
        """Called while listing: local data now, network later. Never raises."""
        try:
            if clean_title(state.get("title"), state.get("source")):
                return state
            title, origin = stored_title(state)
            if not title and self.local:
                title, origin = self.local(state) or "", "discovery"
            if title:
                # Persist when the project is idle; show it now either way.
                self.write(project_id, lambda current: apply_title(current, title, origin))
                apply_title(state, title, origin)
                return state
            network = NETWORK if self.network is None else self.network
            if network and needs_lookup(state, self.clock()):
                self.schedule(project_id, state["source"])
        except Exception:  # noqa: BLE001 - presentation must never break the listing
            pass
        return state

    def schedule(self, project_id, url):
        with self.lock:
            if self.stopped or project_id in self.queued:
                return
            self.queued.add(project_id)
            self.queue.append((project_id, url))
            self.threads = [thread for thread in self.threads if thread.is_alive()]
            if len(self.threads) < self.workers:
                thread = threading.Thread(target=self._work, name="studio-titles", daemon=True)
                self.threads.append(thread)
                thread.start()

    def stop(self):
        with self.lock:
            self.stopped = True
            self.queue.clear()

    def wait(self, timeout=5):
        for thread in list(self.threads):
            thread.join(timeout)

    def _work(self):
        while True:
            with self.lock:
                if self.stopped or not self.queue:
                    return
                project_id, url = self.queue.popleft()
            try:
                title = (self.probe or probe_title)(url)
                now = self.clock()

                def update(state, title=title, now=now, url=url):
                    if state.get("source") != url:
                        return False
                    if title:
                        return apply_title(state, title, "metadata")
                    lookup = state.get("title_lookup") if isinstance(state.get("title_lookup"), dict) else {}
                    attempts = lookup.get("attempts") if type(lookup.get("attempts")) is int else 0
                    state["title_lookup"] = {"attempts": attempts + 1, "last": now}
                    return True

                self.write(project_id, update)
            except Exception:  # noqa: BLE001 - a failed lookup keeps showing the link
                pass
            finally:
                with self.lock:
                    self.queued.discard(project_id)
