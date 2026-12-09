"""Opt-in automatic retention of stored content: trash after N days, purge after M more days.

Content (subject to retention) is what Studio produces or collects: projects and Live sessions with
every file inside them, internal repair caches, publication history records and the database rows
that describe them. Configuration (settings, monitored channels and their rules, Discovery rules,
templates, brands, watermark, credentials, the vault and the trash index itself) is never touched.

Safety rules:
* nothing happens while the switch is off (the default), and the first activation needs a preview
  that the user confirms explicitly;
* only folders inside the Studio data folder are considered, never through links or reparse points;
  purges reuse ``Studio.purge_assets`` and therefore every check of ``asset_lifecycle.purge``;
* content with a scheduled publication, a pending draft or work in progress is skipped
  (``Studio.check_trash_schedule`` with drafts) and becomes eligible again once that resolves;
* a "keep" marker per project, Live session or clip exempts it;
* failures leave the item in the trash and are retried in the next cycle (no tight loops).
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import threading
import time

import asset_lifecycle
from live_production import ACTIVE as LIVE_ACTIVE
import studio_json

STATE = ".anqora-retention.json"
DEFAULTS = {"enabled": False, "trash_days": 5, "purge_days": 3}
# trash_days >= 3 keeps retention far above the autopilot's recent window (at most 48 h).
LIMITS = {"trash_days": (3, 365), "purge_days": (1, 30)}
DAY = 86400
CYCLE = 3600                       # seconds between background cycles
LOG_LIMIT = 1000
LOW_DISK = 10 * 1024 ** 3          # warn below 10 GB free
FEED_DEPTH = 40                    # the monitor reads at most 40 feed entries per channel
UNIT = re.compile(r"(?:live/)?[a-f0-9]{12}\Z")
TIKTOK_DONE = {"PUBLISH_COMPLETE", "FAILED", "INIT_REJECTED", "LOCAL_ERROR"}
MONITOR_ACTIVE = ("pending", "queued", "deferred")
PILOT_DONE = ("ready", "failed", "skipped", "cancelled")
CACHES = (".production-repairs", ".subtitle-repairs")

# Exact classification reported to the user and checked by the tests.
CONTENT = [
    "<datos>/<proyecto>/ (project.json, fuente descargada, transcript.json, análisis, cachés, job.log, clips/)",
    "<datos>/<proyecto>/clips/* (MP4, PNG, SRT, ASS, .meta.json, portadas y marcas)",
    "<datos>/live/<sesión>/ (live_session.json, buffer, clips/, records/, capturas)",
    "<datos>/.production-repairs/*, <datos>/.subtitle-repairs/* (cachés de reparación)",
    "<datos>/.tiktok-publications/*.json terminados (historial de envíos)",
    ".youtube-monitor.sqlite: videos (se reduce a canal+id mientras puede reaparecer en el feed), "
    "discovery_evaluations, discovery_reviews, discovery_actions, discovery_autopilot_jobs terminados, "
    "discovery_autopilot_decisions",
    ".chopify-publishing.sqlite3: plans vencidos (cancelled/published) y sus calendar_events, inbox_schedule, "
    "delivery_attempts; clip_copy, clip_art, clip_renders, publishing_prepared de lo eliminado; growth_samples",
    ".chopify-automation.sqlite3: production_jobs/events/evidence/reviews/opportunity y editorial_jobs "
    "terminados de lo eliminado",
    "live/production.sqlite: jobs terminados de sesiones eliminadas",
    "telegram.sqlite (instalación): tabla log",
]
CONFIGURATION = [
    "Ajustes de instalación (settings.json) y registros de la instalación (fuera de la carpeta de datos)",
    "Bóveda protegida y tokens (protected/, secure_vault), Telegram config/outbox",
    ".youtube-monitor.sqlite: channels (incluye piloto y autorización), discovery_rules, discovery_topics, "
    "discovery_autopilot",
    ".chopify-publishing.sqlite3: calendar_settings, publishing_assist",
    ".chopify-automation.sqlite3: automation_settings, editorial_config, production_config",
    ".export-template.json (plantilla global), brands/ (marcas y preajustes), .chopify-watermark/ (PNG)",
    ".anqora-trash.json (índice de la papelera) y .anqora-retention.json (esta configuración y su registro)",
]


def _within(root, path):
    """Refuse links, reparse points and anything outside the data folder (reuses the trash check)."""
    return asset_lifecycle._safe_path(root, path)


def _size(root, path):
    total = 0
    if path.is_file():
        return path.stat().st_size
    for base, _, names in os.walk(path):
        for name in names:
            total += _within(root, Path(base) / name).stat().st_size
    return total


class Retention:
    def __init__(self, app, clock=time.time, free_bytes=None):
        self.app, self.root, self.clock = app, Path(app.root).resolve(), clock
        self.free_bytes = free_bytes or (lambda: shutil.disk_usage(self.root).free)
        self.lock = threading.RLock()
        self.preview_token = None
        self.stop = threading.Event()
        self.thread = None

    # ---- state ---------------------------------------------------------------------------
    @property
    def path(self):
        path = self.root / STATE
        if path.is_symlink():
            raise ValueError("El estado de retención debe estar en la carpeta de datos.")
        return path

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        data.setdefault("settings", dict(DEFAULTS))
        data["settings"] = {**DEFAULTS, **data["settings"]}
        for key, value in (("keep", []), ("reset", {}), ("failures", {}), ("log", [])):
            data.setdefault(key, value)
        data.setdefault("confirmed_at", None)
        data.setdefault("last_run", None)
        return data

    def _write(self, data):
        data["log"] = data["log"][-LOG_LIMIT:]
        studio_json.write(self.path, data)

    def _log(self, data, action, item, reason, released=0):
        data["log"].append({"at": self.clock(), "action": action, "item": item, "reason": reason,
                            "bytes": released})

    def settings(self, payload=None):
        if payload is None:  # reads never wait for a running cycle (the state file is replaced atomically)
            return self._public(self._read())
        with self.lock:
            data = self._read()
            if not isinstance(payload, dict) or payload.keys() - {*DEFAULTS, "confirm"}:
                raise ValueError("Configuración de retención no válida.")
            value = {**data["settings"], **{k: v for k, v in payload.items() if k != "confirm"}}
            if type(value["enabled"]) is not bool:
                raise ValueError("El interruptor de retención debe ser verdadero o falso.")
            for key, (low, high) in LIMITS.items():
                if type(value[key]) is not int or not low <= value[key] <= high:
                    raise ValueError(f"Revisa el intervalo de valores para {key}.")
            old = data["settings"]
            # Switching on, or shortening the days while on, needs a preview of those exact values.
            if value["enabled"] and (not old["enabled"] or value["trash_days"] < old["trash_days"]
                                     or value["purge_days"] < old["purge_days"]):
                token, days = self.preview_token or (None, None)
                if (payload.get("confirm") is None or payload.get("confirm") != token
                        or days != (value["trash_days"], value["purge_days"])):
                    raise ValueError("Revisa la vista previa con estos valores y confirma la activación.")
                data["confirmed_at"] = self.clock()
                self.preview_token = None
                self._log(data, "enable", "retención", f"Activada tras la vista previa: papelera a los "
                          f"{value['trash_days']} días, borrado {value['purge_days']} días después.")
            elif old["enabled"] and not value["enabled"]:
                self._log(data, "disable", "retención", "Desactivada por el usuario.")
            data["settings"] = value
            self._write(data)
            return self._public(data)

    def _public(self, data):
        free = None
        try:
            free = self.free_bytes()
        except OSError:
            pass
        return {**data["settings"], "confirmed_at": data["confirmed_at"], "last_run": data["last_run"],
                "free_bytes": free, "low_disk": free is not None and free < LOW_DISK,
                "keep": data["keep"], "log": list(reversed(data["log"][-100:])),
                "content": CONTENT, "configuration": CONFIGURATION}

    # ---- keep markers and age reset ------------------------------------------------------
    @staticmethod
    def _key(project, filename=None):
        if not isinstance(project, str) or not UNIT.fullmatch(project):
            raise ValueError("Identificador de proyecto no válido.")
        if filename is not None and (not isinstance(filename, str) or not filename.endswith(".mp4")
                                     or Path(filename).name != filename or "\\" in filename):
            raise ValueError("Nombre de clip inválido.")
        return project if filename is None else project + "/" + filename

    def keep(self, project, filename=None, value=True):
        key = self._key(project, filename)
        if type(value) is not bool:
            raise ValueError("Indica si se conserva.")
        with self.lock:
            data = self._read()
            kept = [item for item in data["keep"] if item != key]
            data["keep"] = kept + ([key] if value else [])
            self._log(data, "keep" if value else "unkeep", key, "Marcado por el usuario")
            self._write(data)
            return data["keep"]

    def kept(self):
        return set(self._read()["keep"])

    def restored(self, row):
        """Restoring from the trash restarts the age of the element."""
        key = self._key(row["project"], row["file"])
        with self.lock:
            data = self._read()
            data["reset"][key] = self.clock()
            data["failures"].pop(row["id"], None)
            self._log(data, "restore", key, "Restaurado desde la papelera; la antigüedad se reinicia")
            self._write(data)

    def restore_and_keep(self, ident):
        row = asset_lifecycle.restore(self.root, ident)
        self.restored(row)
        self.keep(row["project"], row["file"], True)
        return row

    def purge_at(self, row, data=None):
        data = data or self._read()
        if not data["settings"]["enabled"]:
            return None
        return row["removed"] + data["settings"]["purge_days"] * DAY

    # ---- discovery of units --------------------------------------------------------------
    def _units(self):
        """Projects and Live sessions directly inside the data folder (no links followed)."""
        for manifest in sorted(self.root.glob("*/project.json")):
            yield manifest.parent.name, manifest.parent, manifest
        live = self.root / "live"
        if live.is_dir() and not live.is_symlink():
            for manifest in sorted(live.glob("*/live_session.json")):
                yield "live/" + manifest.parent.name, manifest.parent, manifest

    def _created(self, unit, manifest):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            created = data.get("created") if not unit.startswith("live/") else data.get("started_at")
            if isinstance(created, (int, float)) and not isinstance(created, bool) and created > 0:
                return float(created), data
        except (OSError, ValueError):
            data = {}
        return manifest.stat().st_mtime, data

    def _protection(self, db, unit, filename=None):
        """Why a unit or clip must not be trashed now (None when it may)."""
        app = self.app
        if unit.startswith("live/"):
            ident = unit[5:]
            session = app.live_sessions.get(ident)
            if session and (session.status in {"starting", "running"} or session.exporting()
                            or (session.buffer and session.buffer.alive)) or app.live_production.busy(ident):
                return "Captura o producción Live en curso."
        else:
            if app.busy(unit):
                return "Trabajo en curso."
            try:
                status = json.loads((self.root / unit / "project.json").read_text(encoding="utf-8-sig"))["status"]
            except (OSError, ValueError, KeyError, TypeError):
                status = None
            if status in {"queued", "running"}:
                return "Trabajo en curso."
            with app.channels.connect() as monitor:
                if monitor.execute("""SELECT 1 FROM discovery_autopilot_jobs WHERE project=?
                        AND state IN ('queued','running','retrying')""", (unit,)).fetchone():
                    return "Trabajo del piloto en curso."
        try:
            app.check_trash_schedule(db, unit, filename, include_drafts=True)
        except ValueError:
            return "Publicación programada o borrador pendiente."
        if self._tiktok_pending(unit, filename):
            return "Envío a TikTok sin terminar."
        return None

    def _tiktok_pending(self, unit, filename=None):
        history = self.root / ".tiktok-publications"
        if not history.is_dir() or history.is_symlink():
            return False
        for path in history.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (record.get("project") == unit and (filename is None or record.get("filename") == filename)
                    and record.get("status") not in TIKTOK_DONE):
                return True
        return False

    def plan(self, settings=None):
        """What a cycle would do now: [(kind, unit, file, title, bytes, reason)], [(unit, reason)] skipped."""
        data = self._read()
        settings = settings or data["settings"]
        now = self.clock()
        kept, reset = set(data["keep"]), data["reset"]
        trash = asset_lifecycle.entries(self.root)
        actions, skipped = [], []
        with self.app.calendar.connect() as db:
            for unit, folder, manifest in self._units():
                try:
                    if folder.is_symlink() or folder.resolve() != folder:
                        skipped.append((unit, "Enlace o ruta fuera de la carpeta de datos."))
                        continue
                    _within(self.root, folder)
                    if unit in kept or asset_lifecycle.hidden(self.root, unit, records=trash):
                        continue
                    created, info = self._created(unit, manifest)
                    age = now - max(created, reset.get(unit, 0))
                    if age < settings["trash_days"] * DAY:
                        continue
                    blocked = self._protection(db, unit)
                    if blocked:
                        skipped.append((unit, blocked))
                        continue
                    title = (info.get("name") or info.get("title") or "") if isinstance(info, dict) else ""
                    label = ("Sesión Live · " + unit[5:]) if unit.startswith("live/") else f"Proyecto {unit}"
                    title = f"{label} · {title}" if title else label
                    reason = f"Creado hace {int(age // DAY)} días (límite {settings['trash_days']})."
                    clips_kept = [key for key in kept if key.startswith(unit + "/")]
                    if not clips_kept:
                        actions.append(("trash", unit, None, title, _size(self.root, folder), reason))
                        continue
                    # Keep marked clips: send only the other clips of this unit to the trash.
                    clips = folder / "clips"
                    if not clips.is_dir() or clips.is_symlink():
                        continue
                    for media in sorted(clips.glob("*.mp4")):
                        key = unit + "/" + media.name
                        if key in kept or asset_lifecycle.hidden(self.root, unit, media.name, records=trash):
                            continue
                        _within(self.root, media)
                        clip_age = now - max(media.stat().st_mtime, reset.get(key, 0))
                        if clip_age < settings["trash_days"] * DAY:
                            continue
                        if self._protection(db, unit, media.name):
                            skipped.append((key, "Publicación programada o borrador pendiente."))
                            continue
                        actions.append(("trash", unit, media.name, media.stem, media.stat().st_size,
                                        f"Clip creado hace {int(clip_age // DAY)} días (límite {settings['trash_days']})."))
                except (OSError, ValueError) as exc:
                    skipped.append((unit, str(exc) or "Ruta no válida."))
        for row in trash:
            if self._key(row["project"], row["file"]) in kept:
                continue
            if now - row["removed"] >= settings["purge_days"] * DAY:
                actions.append(("purge", row["project"], row["file"], row["title"], None,
                                f"En la papelera desde hace {int((now - row['removed']) // DAY)} días "
                                f"(límite {settings['purge_days']})."))
        return actions, skipped

    def preview(self, trash_days=None, purge_days=None):
        """Read-only listing used before activation (and at any time). Returns a confirmation token."""
        with self.lock:
            settings = dict(self._read()["settings"])
            for key, value in (("trash_days", trash_days), ("purge_days", purge_days)):
                if value is not None:
                    low, high = LIMITS[key]
                    if type(value) is not int or not low <= value <= high:
                        raise ValueError(f"Revisa el intervalo de valores para {key}.")
                    settings[key] = value
            actions, skipped = self.plan(settings)
            items = [{"action": kind, "project": unit, "file": file, "title": title, "bytes": size, "reason": reason}
                     for kind, unit, file, title, size, reason in actions]
            moving = [item for item in items if item["action"] == "trash"]
            token = hashlib.sha256(studio_json.dumps([self.clock(), os.urandom(8).hex(), items])
                                   .encode()).hexdigest()[:32]
            self.preview_token = (token, (settings["trash_days"], settings["purge_days"]))
            return {"token": token, "count": len(moving), "bytes": sum(item["bytes"] or 0 for item in moving),
                    "purge_count": len(items) - len(moving), "items": items,
                    "skipped": [{"project": unit, "reason": reason} for unit, reason in skipped],
                    "settings": settings}

    # ---- cycle -------------------------------------------------------------------------
    def run(self):
        """One retention cycle. Does nothing while the switch is off."""
        with self.lock:
            data = self._read()
            if not data["settings"]["enabled"] or data["confirmed_at"] is None:
                return None
            actions, _ = self.plan()
            moved = purged = failed = 0
            for kind, unit, file, title, size, reason in actions:
                if kind == "trash":
                    moved += self._trash(data, unit, file, title, size, reason)
            for kind, unit, file, title, size, reason in actions:
                if kind == "purge":
                    outcome = self._purge(data, unit, file, title, reason)
                    purged += outcome is True
                    failed += outcome is False
            self._sweep(data)
            data["last_run"] = self.clock()
            self._write(data)
            return {"trashed": moved, "purged": purged, "failed": failed}

    def _trash(self, data, unit, file, title, size, reason):
        app = self.app
        try:
            with app.lock, app.tiktok.lock, app.calendar.connect(write=True) as db:
                if app.tiktok.sending or self._protection(db, unit, file):
                    return 0
                asset_lifecycle.send_many(self.root, [(unit, file, title)],
                                          extra={"auto": "retention", "reason": reason})
        except (OSError, ValueError, sqlite3.Error) as exc:
            self._log(data, "trash_failed", self._key(unit, file), str(exc))
            return 0
        self._log(data, "trash", self._key(unit, file), reason, size or 0)
        return 1

    def _purge(self, data, unit, file, title, reason):
        row = next((item for item in asset_lifecycle.entries(self.root)
                    if item["project"] == unit and item["file"] == file), None)
        if row is None:
            return None
        key = self._key(unit, file)
        try:
            result = self.app.purge_assets([row["id"]], True)
        except (OSError, ValueError, sqlite3.Error) as exc:
            failure = data["failures"].get(row["id"], {"attempts": 0})
            failure = {"attempts": failure["attempts"] + 1, "error": str(exc) or "Error de archivo.",
                       "at": self.clock()}
            if failure["attempts"] == 1 or failure["error"] != data["failures"].get(row["id"], {}).get("error"):
                self._log(data, "purge_failed", key,
                          f"{failure['error']} Queda en la papelera; se reintenta en el siguiente ciclo.")
            data["failures"][row["id"]] = failure
            return False
        data["failures"].pop(row["id"], None)
        released = sum(item["bytes"] for item in result["items"])
        self._log(data, "purge", key, reason + ("" if result.get("released", True)
                                               else " Archivos pendientes de limpieza local."), released)
        data["reset"].pop(key, None)
        if file is None:
            data["keep"] = [item for item in data["keep"] if not item.startswith(unit + "/")]
        return True

    # ---- databases, caches and history ---------------------------------------------------
    def _gone(self, unit):
        """A unit is gone when its folder is missing and it is not waiting in the trash."""
        if not isinstance(unit, str) or not UNIT.fullmatch(unit):
            return False
        return not (self.root / unit).exists() and not asset_lifecycle.hidden(self.root, unit)

    def _sweep(self, data):
        limit = self.clock() - (data["settings"]["trash_days"] + data["settings"]["purge_days"]) * DAY
        for name, step in (("monitor", self._sweep_monitor), ("publishing", self._sweep_publishing),
                           ("production", self._sweep_production), ("live", self._sweep_live),
                           ("telegram", self._sweep_telegram), ("caches", self._sweep_caches),
                           ("tiktok", self._sweep_tiktok)):
            try:
                counts = step(limit)
            except (OSError, ValueError, sqlite3.Error) as exc:
                self._log(data, "rows_failed", name, str(exc) or "Error local; se reintenta en el siguiente ciclo.")
                continue
            for table, count in (counts or {}).items():
                if count:
                    self._log(data, "rows", f"{name}:{table}", f"{count} registros con más de "
                              f"{data['settings']['trash_days'] + data['settings']['purge_days']} días o de "
                              "contenido ya eliminado")

    def _sweep_monitor(self, limit):
        """Discovery rows older than the retention; the video row shrinks to channel and id.

        The minimal row stays while the video could still appear in the channel feed, so the monitor
        never sees it as new again (and the autopilot window is far shorter than the retention).
        """
        counts = {}
        with self.app.channels.connect(write=True) as db:
            old = """SELECT channel,id FROM videos WHERE coalesce(detected_at,published)<? AND state NOT IN
                     ('pending','queued','deferred') AND lease_until<=? AND retained_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM discovery_autopilot_jobs j WHERE j.channel=videos.channel
                       AND j.video=videos.id AND j.state NOT IN ('ready','failed','skipped','cancelled'))"""
            rows = db.execute(old, (limit, self.clock())).fetchall()
            for table, column in (("discovery_evaluations", "video"), ("discovery_reviews", "video"),
                                  ("discovery_actions", "video"), ("discovery_autopilot_decisions", "video"),
                                  ("discovery_autopilot_jobs", "video")):
                total = 0
                for row in rows:
                    total += db.execute(f"DELETE FROM {table} WHERE channel=? AND {column}=?",
                                        (row["channel"], row["id"])).rowcount
                counts[table] = total
            for row in rows:
                db.execute("""UPDATE videos SET title='',description='',error=NULL,retained_at=?
                              WHERE channel=? AND id=?""", (self.clock(), row["channel"], row["id"]))
            counts["videos (reducidos a canal e id)"] = len(rows)
            # Minimal rows go once FEED_DEPTH newer videos of the same channel are known.
            counts["videos"] = db.execute(f"""DELETE FROM videos WHERE retained_at IS NOT NULL AND (
                SELECT count(*) FROM videos n WHERE n.channel=videos.channel AND n.published>videos.published
                ) >= {FEED_DEPTH}""").rowcount
        return counts

    def _sweep_publishing(self, limit):
        counts = {}
        with self.app.calendar.connect(write=True) as db:
            plans = [row[0] for row in db.execute(
                """SELECT p.id FROM plans p WHERE p.status IN ('cancelled','published') AND p.updated<?
                   AND NOT EXISTS (SELECT 1 FROM inbox_schedule s WHERE s.plan=p.id
                     AND s.state IN ('pending','claimed','uncertain'))""", (limit,))]
            gone = {row[0] for row in db.execute("SELECT DISTINCT project FROM plans") if self._gone(row[0])}
            plans += [row[0] for row in db.execute(
                f"""SELECT p.id FROM plans p WHERE p.status IN ('cancelled','published') AND p.project IN
                    ({','.join('?' * len(gone))}) AND NOT EXISTS (SELECT 1 FROM inbox_schedule s WHERE s.plan=p.id
                     AND s.state IN ('pending','claimed','uncertain'))""", tuple(gone))] if gone else []
            plans = list(dict.fromkeys(plans))
            for table, column in (("calendar_events", "plan"), ("delivery_attempts", "plan"),
                                  ("inbox_schedule", "plan"), ("plans", "id")):
                counts[table] = sum(db.execute(f"DELETE FROM {table} WHERE {column}=?", (ident,)).rowcount
                                    for ident in plans)
            for table in ("clip_copy", "clip_art", "publishing_prepared"):
                projects = {row[0] for row in db.execute(f"SELECT DISTINCT project FROM {table}")}
                counts[table] = sum(db.execute(f"DELETE FROM {table} WHERE project=?", (project,)).rowcount
                                    for project in projects if self._gone(project))
            stale = []
            for key, record in db.execute("SELECT key,record FROM clip_renders"):
                try:
                    path = Path(json.loads(record)["path"])
                    unit = path.parent.parent.relative_to(self.root).as_posix()
                except (ValueError, KeyError, TypeError):
                    continue
                if self._gone(unit):
                    stale.append(key)
            counts["clip_renders"] = sum(db.execute("DELETE FROM clip_renders WHERE key=?", (key,)).rowcount
                                         for key in stale)
            counts["growth_samples"] = db.execute(
                "DELETE FROM growth_samples WHERE imported_at<?",
                (datetime.fromtimestamp(limit, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),)).rowcount
        return counts

    def _sweep_production(self, limit):
        counts = {}
        with self.app.production.store.connect(write=True) as db:
            jobs = [row["id"] for row in db.execute(
                "SELECT id,project FROM production_jobs WHERE finished IS NOT NULL") if self._gone(row["project"])]
            for table in ("production_events", "production_evidence", "production_reviews", "production_opportunity"):
                counts[table] = sum(db.execute(f"DELETE FROM {table} WHERE job_id=?", (job,)).rowcount
                                    for job in jobs)
            counts["production_jobs"] = sum(db.execute("DELETE FROM production_jobs WHERE id=?", (job,)).rowcount
                                            for job in jobs)
            editorial = [row[0] for row in db.execute(
                """SELECT id,json_extract(settings,'$.production[0]') FROM editorial_jobs
                   WHERE state IN ('done','failed','cancelled')""") if self._gone(row[1])]
            counts["editorial_jobs"] = sum(db.execute(
                """DELETE FROM editorial_jobs WHERE id=? AND id NOT IN (SELECT editorial_id FROM production_jobs
                   WHERE editorial_id IS NOT NULL) AND id NOT IN (SELECT previous_id FROM editorial_jobs
                   WHERE previous_id IS NOT NULL)""", (ident,)).rowcount for ident in editorial)
        return counts

    def _sweep_live(self, limit):
        marks = ",".join("?" * len(LIVE_ACTIVE))
        with self.app.live_production.connect(write=True) as db:
            sessions = {row[0] for row in db.execute(
                f"SELECT DISTINCT session FROM jobs WHERE state NOT IN ({marks})", LIVE_ACTIVE)}
            gone = [session for session in sessions if self._gone("live/" + session)]
            total = sum(db.execute(f"DELETE FROM jobs WHERE session=? AND state NOT IN ({marks})",
                                   (session, *LIVE_ACTIVE)).rowcount for session in gone)
        return {"jobs": total}

    def _sweep_telegram(self, limit):
        store = getattr(getattr(self.app, "telegram", None), "store", None)
        if store is None:
            return {}
        with store.connect(write=True) as db:
            return {"log": db.execute("DELETE FROM log WHERE stamp<?", (limit,)).rowcount}

    def _sweep_caches(self, limit):
        if any(self.app.activity().values()):
            return {}
        removed = 0
        for name in CACHES:
            base = self.root / name
            if not base.is_dir() or base.is_symlink():
                continue
            _within(self.root, base)
            for entry in base.iterdir():
                _within(self.root, entry)
                if entry.stat().st_mtime >= limit:
                    continue
                if entry.is_dir():
                    for walk, directories, names in os.walk(entry):
                        for item in [*directories, *names]:
                            _within(self.root, Path(walk) / item)
                    shutil.rmtree(entry)  # does not follow links or junctions
                else:
                    entry.unlink()
                removed += 1
        return {"cachés": removed}

    def _sweep_tiktok(self, limit):
        history = self.root / ".tiktok-publications"
        if not history.is_dir() or history.is_symlink() or self.app.tiktok.sending:
            return {}
        removed = 0
        for path in history.glob("*.json"):
            _within(self.root, path)
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if record.get("status") in TIKTOK_DONE and (record.get("updated") or 0) < limit:
                path.unlink()
                removed += 1
        return {"historial": removed}

    # ---- background thread ---------------------------------------------------------------
    def start(self):
        self.thread = threading.Thread(target=self._loop, name="studio-retention", daemon=True)
        self.thread.start()

    def _loop(self):
        if self.stop.wait(60):
            return
        while True:
            if not getattr(self.app, "closing", False):
                try:
                    asset_lifecycle.recover(self.root)  # retry leftovers of earlier purges
                    self.run()
                except (OSError, ValueError, sqlite3.Error):
                    pass
            if self.stop.wait(CYCLE):
                return
