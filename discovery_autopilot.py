"""Optional Content Discovery autopilot: score-gated, channel-authorized, sequential production.

The pilot never publishes. It reuses the discovery store and ranking, the monitor's project
identity and link column, and the dashboard's project creation and job queue (via hooks).
"""
from datetime import datetime, timezone
import json
import threading

import studio_json
import youtube_monitor

DEFAULTS = {"enabled": False, "threshold": 90, "daily_max": 3, "max_duration": 7200, "min_free_gb": 20,
            "window_hours": 24}
# The recent window stays far below the shortest content retention (3 days), so a video whose local
# records were cleaned up can never become eligible again through the pilot.
LIMITS = {"threshold": (0, 100), "daily_max": (1, 50), "max_duration": (60, 6 * 3600), "min_free_gb": (1, 2000),
          "window_hours": (1, 48)}
ATTEMPTS = 3                 # total attempts per video (probe or production): bounded, never loops
BACKOFF = (60, 300)          # seconds before the 2nd and 3rd attempt
EXCLUDED_LIVE = {"is_live", "is_upcoming", "post_live", "was_live"}
LIVE_LABEL = {"is_live": "directo en curso", "is_upcoming": "estreno o directo programado",
              "post_live": "directo recién terminado", "was_live": "directo o estreno emitido"}
ACTIVE = ("queued", "running")


class Autopilot:
    def __init__(self, discovery, *, probe, free_bytes, idle, start, status, retry, cancel):
        self.discovery, self.monitor = discovery, discovery.monitor
        self.probe, self.free_bytes, self.idle = probe, free_bytes, idle
        self.start_project, self.project_status = start, status
        self.retry_project, self.cancel_project = retry, cancel
        self.lock = threading.Lock()
        with self.monitor.connect(write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(channels)")}
            for key, definition in (("pilot", "INTEGER NOT NULL DEFAULT 0"),
                                    ("pilot_note", "TEXT NOT NULL DEFAULT ''"),
                                    ("pilot_authorized_at", "REAL")):
                if key not in columns:
                    db.execute(f"ALTER TABLE channels ADD COLUMN {key} {definition}")
            db.execute("""CREATE TABLE IF NOT EXISTS discovery_autopilot (
                id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL, enabled_at REAL,
                status TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS discovery_autopilot_jobs (
                channel TEXT NOT NULL, video TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                project TEXT, error TEXT, justification TEXT NOT NULL, retroactive INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, next_try REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(channel,video), FOREIGN KEY(channel,video) REFERENCES videos(channel,id))""")
            db.execute("CREATE INDEX IF NOT EXISTS discovery_autopilot_work ON discovery_autopilot_jobs(state,created_at)")
            # Latest reason why a recent video did not enter the pilot (additive; one row per video).
            db.execute("""CREATE TABLE IF NOT EXISTS discovery_autopilot_decisions (
                channel TEXT NOT NULL, video TEXT NOT NULL, code TEXT NOT NULL, reason TEXT NOT NULL,
                score REAL, evaluated_at REAL NOT NULL, PRIMARY KEY(channel,video),
                FOREIGN KEY(channel,video) REFERENCES videos(channel,id))""")
            db.execute("INSERT OR IGNORE INTO discovery_autopilot (id,settings,updated_at) VALUES (1,?,?)",
                       (studio_json.dumps(DEFAULTS), self.monitor.clock()))

    # ---- settings -------------------------------------------------------------------------
    @staticmethod
    def _row(db):
        row = db.execute("SELECT * FROM discovery_autopilot WHERE id=1").fetchone()
        return {**DEFAULTS, **json.loads(row["settings"])}, row

    def settings(self, data=None):
        with self.monitor.connect(write=data is not None) as db:
            current, row = self._row(db)
            if data is None:
                return {**current, "enabled_at": row["enabled_at"], "status": row["status"]}
            if not isinstance(data, dict) or data.keys() - DEFAULTS.keys():
                raise ValueError("Configuración del piloto no válida.")
            value = {**current, **data}
            if type(value["enabled"]) is not bool:
                raise ValueError("El interruptor del piloto debe ser verdadero o falso.")
            for key, (low, high) in LIMITS.items():
                if type(value[key]) is not int or not low <= value[key] <= high:
                    raise ValueError(f"Revisa el intervalo de valores para {key}.")
            now = self.monitor.clock()
            # Switching on starts a new window: anything detected earlier is never queued on its own.
            enabled_at = now if value["enabled"] and not current["enabled"] else row["enabled_at"]
            db.execute("UPDATE discovery_autopilot SET settings=?,enabled_at=?,updated_at=? WHERE id=1",
                       (studio_json.dumps(value), enabled_at, now))
        return self.settings()

    def channel(self, data):
        ident, enabled, note = data.get("id"), data.get("enabled"), data.get("note", "")
        if not isinstance(ident, str) or not youtube_monitor.CHANNEL.fullmatch(ident):
            raise ValueError("Identificador de canal inválido.")
        if type(enabled) is not bool or not isinstance(note, str) or len(note) > 500:
            raise ValueError("Indica si el piloto está activo y una nota de hasta 500 caracteres.")
        with self.monitor.connect(write=True) as db:
            old = self.monitor._channel(db, ident)
            note = note.strip() or (old["pilot_note"] if not enabled else "")
            if enabled and not note:
                raise ValueError("Describe la autorización de uso del canal para el piloto automático.")
            # Editing the note of a valid authorization only updates its text; eligibility is not reset.
            authorized_at = (self.monitor.clock() if enabled and (not old["pilot"] or not old["pilot_authorized_at"])
                             else old["pilot_authorized_at"])
            db.execute("UPDATE channels SET pilot=?,pilot_note=?,pilot_authorized_at=? WHERE id=?",
                       (int(enabled), note, authorized_at, ident))
        return self.channels()

    def channels(self):
        with self.monitor.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,name,mode,pilot,pilot_note,pilot_authorized_at FROM channels ORDER BY name COLLATE NOCASE,id")]

    def jobs(self, limit=50):
        with self.monitor.connect() as db:
            rows = db.execute("""SELECT j.*,v.title FROM discovery_autopilot_jobs j
                JOIN videos v ON v.channel=j.channel AND v.id=j.video ORDER BY j.created_at DESC LIMIT ?""", (limit,))
            return [dict(row, justification=json.loads(row["justification"])) for row in rows]

    def decisions(self, limit=50):
        """Why recent videos did not enter the pilot ("Por qué no entró")."""
        with self.monitor.connect() as db:
            rows = db.execute("""SELECT d.channel,d.video,d.code,d.reason,d.score,d.evaluated_at,v.title,v.published
                FROM discovery_autopilot_decisions d JOIN videos v ON v.channel=d.channel AND v.id=d.video
                LEFT JOIN discovery_autopilot_jobs j ON j.channel=d.channel AND j.video=d.video
                WHERE j.video IS NULL ORDER BY d.evaluated_at DESC,v.published DESC LIMIT ?""", (limit,))
            return [dict(row) for row in rows]

    def reasons(self, keys):
        """Pilot status per (channel, video): the job state or the recorded reason it did not enter."""
        keys = list(keys)
        if not keys:
            return {}
        result = {}
        with self.monitor.connect() as db:
            for channel, video in keys:
                job = db.execute("SELECT state,error FROM discovery_autopilot_jobs WHERE channel=? AND video=?",
                                 (channel, video)).fetchone()
                if job:
                    result[(channel, video)] = {"job": job["state"], "reason": job["error"]}
                    continue
                row = db.execute("SELECT code,reason FROM discovery_autopilot_decisions WHERE channel=? AND video=?",
                                 (channel, video)).fetchone()
                if row:
                    result[(channel, video)] = {"job": None, "code": row["code"], "reason": row["reason"]}
        return result

    def snapshot(self):
        return {"settings": self.settings(), "channels": self.channels(), "jobs": self.jobs(),
                "decisions": self.decisions()}

    # ---- evaluation -----------------------------------------------------------------------
    def _status(self, db, message):
        db.execute("UPDATE discovery_autopilot SET status=? WHERE id=1", (message,))

    def _score(self, db, rules, channel, video, at):
        """Same weighted mean as Discovery.browse over the dimensions that could be assessed."""
        row = db.execute("""SELECT v.published,e.affinity,e.conversation,e.narrative,e.verifiable
            FROM videos v JOIN discovery_evaluations e ON e.channel=v.channel AND e.video=v.id
            WHERE v.channel=? AND v.id=?""", (channel, video)).fetchone()
        if row is None:
            return None
        values = {key: row[key] for key in ("affinity", "conversation", "narrative", "verifiable")}
        published = row["published"]
        values["freshness"] = (max(0, 100 * (1 - (at - published) / 1209600.0))
                               if published > 0 and published <= at else None)
        weights = {key: int(value) for key, value in rules["weights"].items()}
        assessed = sum(weights[key] for key, value in values.items() if value is not None)
        if not assessed:
            return None
        return round(sum(value * weights[key] for key, value in values.items() if value is not None) / assessed, 1)

    def _linked(self, db, channel, video, item):
        ident = youtube_monitor.project_id(channel, video)
        return (item["project"] or self.discovery._project_exists(ident)
                or db.execute("SELECT 1 FROM discovery_autopilot_jobs WHERE channel=? AND video=?",
                              (channel, video)).fetchone() is not None)

    @staticmethod
    def _day(now):
        return datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def _check(self, db, settings, rules, channel, video, now, *, today, window=True):
        """Per-video rules. Returns (code, reason, score); code None means it may be queued."""
        item = self.discovery._video(db, channel, video)
        source = self.monitor._channel(db, channel)
        score = self._score(db, rules, channel, video, int(now))
        if not source["pilot"] or not source["pilot_note"]:
            return "unauthorized", "El canal no tiene autorización registrada para el piloto.", score
        if self._linked(db, channel, video, item) or item["retained_at"] is not None:
            # A row reduced by content retention was already handled: it never enters again.
            return "linked", "El video ya tiene proyecto o vínculo con producción.", score
        if self.discovery._review(db, channel, video)["rights"] == "restricted":
            return "restricted", "El video está marcado con derechos restringidos.", score
        if window and not self._recent(item, settings, now):
            return "window", (f"Fuera de la ventana de recientes: publicado hace más de "
                              f"{settings['window_hours']} h."), score
        if score is None:
            return "unscored", (f"Puntuación sin evaluar (faltan datos); umbral {settings['threshold']}. "
                                "Se reevalúa mientras esté dentro de la ventana."), score
        if score < settings["threshold"]:
            return "score", f"Puntuación {score} por debajo del umbral {settings['threshold']}.", score
        if today >= settings["daily_max"]:
            return "daily_max", f"Se alcanzó el máximo diario de {settings['daily_max']} videos automáticos.", score
        return None, None, score

    @staticmethod
    def _recent(item, settings, now):
        published = item["published"]
        return published > 0 and now - settings["window_hours"] * 3600 <= published <= now + 3600

    def _decide(self, db, channel, video, code, reason, score, now):
        """Store the visible reason (only when it changed, so each cycle writes at most once per video)."""
        if code is None:
            db.execute("DELETE FROM discovery_autopilot_decisions WHERE channel=? AND video=?", (channel, video))
            return
        old = db.execute("SELECT code,reason,score FROM discovery_autopilot_decisions WHERE channel=? AND video=?",
                         (channel, video)).fetchone()
        if old is None or (old["code"], old["reason"], old["score"]) != (code, reason, score):
            db.execute("""INSERT INTO discovery_autopilot_decisions VALUES (?,?,?,?,?,?)
                ON CONFLICT(channel,video) DO UPDATE SET code=excluded.code,reason=excluded.reason,
                score=excluded.score,evaluated_at=excluded.evaluated_at""", (channel, video, code, reason, score, now))

    def _today(self, db, now):
        return db.execute("SELECT count(*) FROM discovery_autopilot_jobs WHERE created_at>=?",
                          (self._day(now),)).fetchone()[0]

    def _queue(self, db, settings, rules, channel, video, now, *, retroactive=False):
        """Check per-video rules and queue. Returns (code, reason, score); code None means queued."""
        today = self._today(db, now)
        code, reason, score = self._check(db, settings, rules, channel, video, now, today=today,
                                          window=not retroactive)
        if code is not None:
            return code, reason, score
        source = self.monitor._channel(db, channel)
        review = self.discovery._review(db, channel, video)
        justification = {
            "score": score, "threshold": settings["threshold"],
            "rules": [f"puntuación {score} ≥ umbral {settings['threshold']}",
                      "canal autorizado para el piloto", "derechos no restringidos",
                      "sin proyecto ni vínculo previo", f"{today + 1} de {settings['daily_max']} automáticos hoy"]
                     + (["solicitado explícitamente para un video anterior"] if retroactive
                        else [f"publicado en las últimas {settings['window_hours']} h"]),
            "authorization": {"channel": channel, "note": source["pilot_note"],
                              "authorized_at": source["pilot_authorized_at"]},
            "pending_checks": [f"duración ≤ {settings['max_duration']} s", "no es directo ni estreno",
                               f"≥ {settings['min_free_gb']} GB libres"],
        }
        db.execute("""INSERT INTO discovery_autopilot_jobs
            (channel,video,state,justification,retroactive,created_at,updated_at) VALUES (?,?,?,?,?,?,?)""",
                   (channel, video, "queued", studio_json.dumps(justification), int(retroactive), now, now))
        db.execute("DELETE FROM discovery_autopilot_decisions WHERE channel=? AND video=?", (channel, video))
        self._note(db, channel, video, review, justification, now)
        return None, None, score

    def _note(self, db, channel, video, review, justification, now):
        """Record the automatic approval in the editorial justification shown in Discovery."""
        auth = justification["authorization"]
        text = (f"Piloto automático: aprobado con puntuación {justification['score']} (umbral "
                f"{justification['threshold']}). Reglas cumplidas: {'; '.join(justification['rules'])}. "
                f"Autorización del canal: «{auth['note']}» registrada el "
                f"{datetime.fromtimestamp(auth['authorized_at'] or 0, timezone.utc):%Y-%m-%d %H:%M} UTC.")
        notes = (text + ("\n\n" + review["notes"] if review["notes"] else ""))[:4000]
        db.execute("""INSERT INTO discovery_reviews VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(channel,video) DO UPDATE SET
            state=excluded.state,notes=excluded.notes,revision=excluded.revision,updated_at=excluded.updated_at""",
                   (channel, video, "approved", notes, review["rights"], review["rights_note"],
                    review["revision"] + 1, now))

    def evaluate(self):
        """Queue recent videos (published within the window) that satisfy every rule.

        New and already discovered videos are considered alike, best score first and then the newest.
        Each video is evaluated once per cycle; the reason it did not enter is stored and shown.
        """
        now = self.monitor.clock()
        with self.monitor.connect(write=True) as db:
            settings, _ = self._row(db)
            if not settings["enabled"]:
                return 0
            rules = self.discovery._rules(db)
            self.discovery._index(db, rules)
            since = now - settings["window_hours"] * 3600
            recent = db.execute("""SELECT v.channel,v.id,v.published FROM videos v
                LEFT JOIN discovery_autopilot_jobs j ON j.channel=v.channel AND j.video=v.id
                WHERE j.video IS NULL AND v.published>=? AND v.published<=?""", (since, now + 3600)).fetchall()
            ranked = sorted(((self._score(db, rules, row["channel"], row["id"], int(now)), row) for row in recent),
                            key=lambda pair: (pair[0] is None, -(pair[0] or 0), -pair[1]["published"],
                                              pair[1]["channel"], pair[1]["id"]))
            queued = 0
            for _, row in ranked:
                code, reason, score = self._queue(db, settings, rules, row["channel"], row["id"], now)
                if code is None:
                    queued += 1
                else:
                    self._decide(db, row["channel"], row["id"], code, reason, score, now)
            # Videos that left the window, or were detected recently but published earlier, show why.
            for row in db.execute("""SELECT v.channel,v.id FROM videos v
                    LEFT JOIN discovery_autopilot_jobs j ON j.channel=v.channel AND j.video=v.id
                    LEFT JOIN discovery_autopilot_decisions d ON d.channel=v.channel AND d.video=v.id
                    WHERE j.video IS NULL AND v.published<?
                      AND ((d.video IS NOT NULL AND d.code!='window') OR (d.video IS NULL AND v.detected_at>=?))""",
                                  (since, since)).fetchall():
                self._decide(db, row["channel"], row["id"], "window",
                             f"Fuera de la ventana de recientes: publicado hace más de {settings['window_hours']} h.",
                             self._score(db, rules, row["channel"], row["id"], int(now)), now)
            return queued

    def request(self, channel, video):
        """Explicit user request to run the pilot on a video detected before activation."""
        now = self.monitor.clock()
        with self.monitor.connect(write=True) as db:
            settings, _ = self._row(db)
            if not settings["enabled"]:
                raise ValueError("Activa el piloto automático antes de solicitarlo.")
            rules = self.discovery._rules(db)
            self.discovery._index(db, rules)
            code, reason, _ = self._queue(db, settings, rules, channel, video, now, retroactive=True)
            if code is not None:
                raise ValueError(reason)
        return self.jobs()

    # ---- sequential queue -----------------------------------------------------------------
    def _update(self, channel, video, **fields):
        fields["updated_at"] = self.monitor.clock()
        with self.monitor.connect(write=True) as db:
            db.execute("UPDATE discovery_autopilot_jobs SET " + ",".join(k + "=?" for k in fields)
                       + " WHERE channel=? AND video=?", (*fields.values(), channel, video))

    def _failure(self, job, message):
        attempt = job["attempts"] + 1
        if attempt >= ATTEMPTS:
            self._update(job["channel"], job["video"], state="failed", attempts=attempt, error=message)
            return "failed"
        self._update(job["channel"], job["video"], attempts=attempt, error=message,
                     next_try=self.monitor.clock() + BACKOFF[min(attempt - 1, len(BACKOFF) - 1)])
        return "retry"

    def step(self):
        """Advance at most one job. One project at a time; nothing is published."""
        with self.lock:
            now = self.monitor.clock()
            with self.monitor.connect() as db:
                settings, _ = self._row(db)
                running = db.execute("SELECT * FROM discovery_autopilot_jobs WHERE state IN ('running','retrying') "
                                     "ORDER BY updated_at LIMIT 1").fetchone()
                job = None if running else db.execute(
                    """SELECT * FROM discovery_autopilot_jobs WHERE state='queued' AND next_try<=?
                       ORDER BY created_at,channel,video LIMIT 1""", (now,)).fetchone()
            if running:
                return "waiting" if running["state"] == "retrying" else self._follow(dict(running))
            if not job:
                return None
            job = dict(job)
            if not settings["enabled"]:
                return None
            with self.monitor.connect() as db:
                source = self.monitor._channel(db, job["channel"])
            if not source["pilot"]:
                self._update(job["channel"], job["video"], state="skipped",
                             error="Se desactivó el piloto para este canal.")
                return "skipped"
            if not self.idle():
                return "busy"
            free = self.free_bytes()
            if free < settings["min_free_gb"] * 1024 ** 3:
                message = (f"Espacio insuficiente: {free / 1024 ** 3:.1f} GB libres, "
                           f"se requieren {settings['min_free_gb']} GB.")
                self._update(job["channel"], job["video"], error=message)
                with self.monitor.connect(write=True) as db:
                    self._status(db, message)
                return "disk"
            url = "https://www.youtube.com/watch?v=" + job["video"]
            try:
                meta = self.probe(url) or {}
            except (OSError, ValueError):
                meta = {}
            duration, live = meta.get("duration"), meta.get("live_status")
            if duration is None and live is None:
                return self._failure(job, "No se pudieron leer los metadatos públicos del video.")
            if live in EXCLUDED_LIVE:
                self._update(job["channel"], job["video"], state="skipped",
                             error=f"Excluido: {LIVE_LABEL[live]}.")
                return "skipped"
            if duration is None or duration > settings["max_duration"]:
                self._update(job["channel"], job["video"], state="skipped",
                             error=f"Excluido: duración {duration if duration is not None else 'desconocida'} s "
                                   f"supera {settings['max_duration']} s.")
                return "skipped"
            ident = youtube_monitor.project_id(job["channel"], job["video"])
            try:
                self.start_project(job["channel"], job["video"], ident, job["justification"])
            except (OSError, ValueError) as error:
                return self._failure(job, f"No se pudo crear el proyecto: {error}")
            with self.monitor.connect(write=True) as db:
                db.execute("UPDATE videos SET project=? WHERE channel=? AND id=? AND project IS NULL",
                           (ident, job["channel"], job["video"]))
                self._status(db, "")
            self._update(job["channel"], job["video"], state="running", project=ident, error=None)
            return "started"

    def _follow(self, job):
        status = self.project_status(job["project"])
        if status in {"review", "complete"}:
            self._update(job["channel"], job["video"], state="ready", error=None)
            return "ready"
        if status == "cancelled":
            self._update(job["channel"], job["video"], state="cancelled")
            return "cancelled"
        if status in {"failed", "interrupted", None}:
            outcome = self._failure(job, "Falló la descarga, la transcripción o el procesamiento. Consulta el proyecto.")
            if outcome == "retry":
                # Stay 'running' so the queue keeps one project at a time; resubmit when the backoff elapses.
                self._update(job["channel"], job["video"], state="retrying")
            return outcome
        return "running"

    def resubmit(self):
        """Resubmit failed projects whose backoff elapsed (bounded by ATTEMPTS)."""
        with self.lock:
            with self.monitor.connect() as db:
                job = db.execute("""SELECT * FROM discovery_autopilot_jobs WHERE state='retrying' AND next_try<=?
                    ORDER BY next_try LIMIT 1""", (self.monitor.clock(),)).fetchone()
            if not job or not self.idle():
                return None
            try:
                self.retry_project(job["project"])
            except (OSError, ValueError) as error:
                return self._failure(dict(job), f"No se pudo reintentar: {error}")
            self._update(job["channel"], job["video"], state="running")
            return "resubmitted"

    def cancel(self, channel, video):
        with self.lock:
            with self.monitor.connect() as db:
                job = db.execute("SELECT * FROM discovery_autopilot_jobs WHERE channel=? AND video=?",
                                 (channel, video)).fetchone()
            if job is None:
                raise ValueError("El video no está en la cola del piloto.")
            if job["state"] not in {"queued", "running", "retrying"}:
                raise ValueError("Este trabajo del piloto ya terminó.")
            if job["state"] == "running" and job["project"]:
                try:
                    self.cancel_project(job["project"])
                except ValueError:
                    pass
            self._update(channel, video, state="cancelled", error="Cancelado por el usuario.")
        return self.jobs()

    def tick(self):
        self.evaluate()
        return self.resubmit() or self.step()
