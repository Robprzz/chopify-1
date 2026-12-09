"""Shared, resumable local project pipeline for CLI and dashboard."""
import hashlib
import json
import studio_json
import project_cancel
import math
import re
import time
import uuid
from pathlib import Path

import download_and_transcribe as dt
import render_clips
import score_clips
import evidence
import export_cache
import render_progress
import visual
import ingest
import instagram_import
import sections
import branding
import video_types
import watermark
import signature
import project_titles
from captions import TIMELINE_VERSION, update_transcript

LIVE_DEFAULTS = {
    "live_buffer": 300, "live_buffer_max_mb": 512, "live_pre_roll": 30,
    "live_tail": 5, "live_window": 10, "live_threshold": 6.0,
    "live_cooldown": 60, "live_max_clips": 0, "live_max_per_hour": 6,
    "live_duration": "60-90", "live_whisper_device": "auto", "live_no_chat": False,
    "live_no_transcript": False, "live_headers": [], "live_skip_ads": False, "live_max_height": 720,
}

DEFAULT_OPTIONS = {"aspect": "16:9", "fit": "cover", "style": "default", "tighten": False,
                   "loudnorm": False, "whisper_model": "medium", "device": "cpu",
                   "min_len": 15, "max_len": 300, "max_clips": None,
                   "min_score": 8.0, "preferred_len": None,
                   "llm": None, "search": None, "semantic": None,
                   "embed_model": "nomic-embed-text", "brand": None,
                   "layout": "single", "camera_mode": "auto", "centers": [0.25, 0.75], "caption": None,
                   "facecam_box": None, "facecam_height": 0.34, "signature": None,
                    "template_override": False, "use_watermark": False, "export_profile": "quality",
                    "strict_selection": False, "video_type": "auto", "format": None, "video_type_model": None,
                   **LIVE_DEFAULTS}


def digest(value):
    return hashlib.sha256(studio_json.dumps(value, sort_keys=True).encode()).hexdigest()


atomic_json = studio_json.write

def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def file_identity(path):
    path = Path(path).resolve()
    stat = path.stat()
    return [str(path), stat.st_size, stat.st_mtime_ns]


def validate_options(options):
    unknown = set(options) - set(DEFAULT_OPTIONS)
    if unknown:
        raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")
    result = {**DEFAULT_OPTIONS, **options}
    result["signature"] = signature.validate(result["signature"])
    if result["aspect"] not in render_clips.ASPECTS or result["style"] not in render_clips.CAPTION_STYLES:
        raise ValueError("Unknown aspect ratio or caption style.")
    if result["fit"] not in {"cover", "contain"}:
        raise ValueError("Fit must be cover or contain.")
    if result["camera_mode"] not in render_clips.smart_camera.MODES:
        raise ValueError("Modo de cámara desconocido.")
    if result["layout"] not in {"single", "split", "stacked"}:
        raise ValueError("Layout must be single, split or stacked.")
    if result["layout"] in {"split", "stacked"} and result["aspect"] != "9:16":
        raise ValueError("Split-screen and gaming stacked layouts require aspect 9:16.")
    video_type = result["video_type"]
    if video_type != "auto" and video_type not in video_types.VIDEO_TYPES:
        raise ValueError(f"Unknown video type: {video_type}.")
    fmt = result["format"]
    if fmt is not None and (not isinstance(fmt, str) or not fmt.strip()):
        raise ValueError("format must be a format name or a JSON path.")
    model = result["video_type_model"]
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("video_type_model must be a model name or None.")
    height = result["facecam_height"]
    if (isinstance(height, bool) or not isinstance(height, (int, float))
            or not math.isfinite(height) or not 0.20 <= height <= 0.60):
        raise ValueError("facecam_height must be a number from 0.20 to 0.60.")
    box = result["facecam_box"]
    if box is not None:
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or any(isinstance(v, bool) or not isinstance(v, (int, float))
                       or not math.isfinite(v) or not 0 <= v <= 1 for v in box)):
            raise ValueError("facecam_box must be four numbers from 0 to 1: x y w h.")
        result["facecam_box"] = list(box)
    for key in ("min_len", "max_len"):
        if isinstance(result[key], bool) or not isinstance(result[key], int) or not 1 <= result[key] <= 3600:
            raise ValueError(f"{key} must be an integer from 1 to 3600.")
    if result["min_len"] > result["max_len"]:
        raise ValueError("Minimum clip length cannot exceed maximum clip length.")
    if result["max_clips"] is not None and (
            isinstance(result["max_clips"], bool) or not isinstance(result["max_clips"], int)
            or not 1 <= result["max_clips"] <= 3600):
        raise ValueError("max_clips must be an integer from 1 to 3600 or null.")
    if result["min_score"] is not None and (not isinstance(result["min_score"], (int, float))
            or not math.isfinite(result["min_score"]) or not 0 <= result["min_score"] <= 10):
        raise ValueError("Minimum score must be between 0 and 10.")
    if result["preferred_len"] is not None:
        try:
            preferred = score_clips.parse_duration(result["preferred_len"])
        except ValueError as exc:
            raise ValueError(f"preferred_len is invalid. {exc}") from exc
        preferred = float(max(result["min_len"], min(result["max_len"], preferred)))
        result["preferred_len"] = int(preferred) if preferred.is_integer() else preferred
    if result["device"] not in {"cpu", "cuda", "auto"}:
        raise ValueError("Device must be cpu, cuda or auto.")
    if result["search"] and result["semantic"]:
        raise ValueError("Choose keyword search or semantic search, not both.")
    centers = result["centers"]
    if not isinstance(centers, (list, tuple)) or len(centers) != 2 or any(
            not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1 for v in centers):
        raise ValueError("Provide two speaker centers between 0 and 1.")
    for key in ("whisper_model", "embed_model", "llm", "search", "semantic", "brand"):
        if result[key] is not None and (not isinstance(result[key], str) or len(result[key]) > 2000):
            raise ValueError(f"{key} must be text.")
    if result["export_profile"] not in {"quality", "fast"}:
        raise ValueError("Perfil de exportación no válido.")
    for key in ("tighten", "loudnorm", "template_override", "use_watermark", "strict_selection"):
        if not isinstance(result[key], bool):
            raise ValueError(f"{key} must be true or false.")
    live_int_ranges = {
        "live_buffer": (60, 3600), "live_buffer_max_mb": (32, 8192),
        "live_pre_roll": (5, 300), "live_tail": (0, 60),
        "live_window": (2, 60), "live_cooldown": (0, 3600),
        "live_max_clips": (0, 1000), "live_max_per_hour": (0, 60),
    }
    for key, (low, high) in live_int_ranges.items():
        if isinstance(result[key], bool) or not isinstance(result[key], int) or not low <= result[key] <= high:
            raise ValueError(f"{key} must be an integer from {low} to {high}.")
    if result["live_duration"] not in ("30-60", "60-90", "90-180", "auto", "legacy"):
        raise ValueError("Duración Live no reconocida.")
    if result["live_whisper_device"] not in ("auto", "cpu", "cuda"):
        raise ValueError("El dispositivo Whisper para producción debe ser auto, cpu o cuda.")
    if type(result["live_max_height"]) is not int or result["live_max_height"] not in (720, 1080):
        raise ValueError("Live capture resolution must be 720p or 1080p.")
    if (isinstance(result["live_threshold"], bool)
            or not isinstance(result["live_threshold"], (int, float))
            or not math.isfinite(result["live_threshold"])
            or not 0 <= result["live_threshold"] <= 10):
        raise ValueError("live_threshold must be between 0 and 10.")
    for key in ("live_no_chat", "live_no_transcript"):
        if not isinstance(result[key], bool):
            raise ValueError(f"{key} must be true or false.")
    headers = result["live_headers"]
    if not isinstance(headers, (list, tuple)) or len(headers) > 20:
        raise ValueError("live_headers must be a list of at most 20 headers.")
    for header in headers:
        if (not isinstance(header, str) or ":" not in header
                or not header.split(":", 1)[0].strip()
                or any(c in header for c in "\r\n")):
            raise ValueError("Each live header must be 'Name: Value' without line breaks.")
    result["live_headers"] = list(headers)
    if result["caption"] is not None:
        result["caption"] = branding.validate_caption(result["caption"])
    return result


def score_options(options):
    keys = ("llm", "search", "semantic", "embed_model", "min_score",
            "max_clips", "min_len", "max_len", "preferred_len")
    return {key: options[key] for key in keys}


def score_keys(transcript_key, data, options, recipe=None):
    """Return (discovery_key, selection_key) for split stage caching."""
    discovery_options = {key: options.get(key) for key in (
        "search", "semantic", "embed_model", "min_len", "max_len",
        "preferred_len", "video_type", "format", "video_type_model")}
    recipe = recipe or {}
    recipe_scoring = [recipe.get(key) for key in ("profile", "min_len", "max_len")]
    discovery_key = digest([transcript_key, data, discovery_options,
                            recipe_scoring, score_clips.DISCOVERY_VERSION,
                            evidence.EVIDENCE_VERSION,
                            visual.FEATURE_VERSION])
    selection_options = {key: options[key] for key in (
        "min_score", "max_clips", "llm")}
    boundary = score_clips.clip_boundaries.load_config()
    selection_key = digest([discovery_key, selection_options, score_clips.SELECTION_VERSION,
                            boundary.fingerprint() if boundary.enabled else "off"])
    return discovery_key, selection_key


def _read_cached_selection(path):
    """Treat missing or unreadable scoring outputs as a cache miss."""
    try:
        selection = read_json(path / "selection.json")
        segments = read_json(path / "segments.json")
    except (OSError, ValueError):
        return None
    if isinstance(selection, dict) and isinstance(segments, list):
        return selection
    return None


def suggestions(path, selection):
    if "suggestions" in selection:
        return selection["suggestions"]
    try:
        records, _ = score_clips.load_candidates(path)
    except (OSError, ValueError, SystemExit):
        return []
    options = read_project(path).get("options") or {}
    if not records or selection.get("passing"):
        return []
    return score_clips.review_suggestions(records, min(5, options.get("max_clips") or 5))


def apply_detection(path, state, options, detection, on_detection=None,
                    explicit_keys=None):
    """Resolve a format for the detection and return updated options and state."""
    explicit_keys = set(explicit_keys or ()) | {
        key for key, default in DEFAULT_OPTIONS.items() if options.get(key) != default}
    resolved = video_types.resolve_format(
        detection, options.get("video_type"), options.get("format"))
    if on_detection is not None:
        choice = on_detection(detection, resolved) or {}
        if choice.get("type"):
            options = {**options, "video_type": choice["type"]}
        if choice.get("format"):
            options = {**options, "format": choice["format"]}
        if choice:
            resolved = video_types.resolve_format(
                detection, options.get("video_type"), options.get("format"))
    options = video_types.apply_format(options, resolved["format"], explicit_keys)
    state = {
        **state,
        "detection": detection,
        "format_recipe": resolved["format"],
        "format": {
            "name": resolved["format"]["name"],
            "source": resolved["source"],
            "needs_confirmation": resolved["needs_confirmation"],
        },
    }
    return options, state


def project_path(root, project_id):
    if not re.fullmatch(r"[a-f0-9]{12}", project_id):
        raise ValueError("Invalid project ID.")
    return Path(root) / project_id


def create_project(root, source, options, *, instagram=None, title=None):
    project_id = uuid.uuid4().hex[:12]
    return init_project(project_path(root, project_id), source, options, project_id, instagram=instagram,
                        title=title)


def validate_instagram(source, authorization):
    if not instagram_import.candidate(source):
        return None
    url = instagram_import.canonical(source)
    if not isinstance(authorization, dict) or authorization.get("authorized") is not True:
        raise ValueError("Confirma que tienes autorización para utilizar este video de Instagram.")
    limits = instagram_import.settings({key: value for key, value in authorization.items() if key != "authorized"})
    return {"url":url,"authorized":True,"confirmed_at":time.time(),"limits":limits}


def signature_by_default(root):
    import export_settings
    try:
        return export_settings.Store(root).read()["signature"]
    except (OSError, ValueError):
        return False


def init_project(path, source, options, project_id=None, *, instagram=None, monitored=None, title=None):
    if not isinstance(source, str) or not source.strip() or len(source) > 8000:
        raise ValueError("Provide a video path or URL.")
    requested = options.get("signature") if isinstance(options, dict) else None
    options = validate_options(options)
    if requested is None and options["signature"] is None and options["aspect"] == "9:16" \
            and signature_by_default(Path(path).parent):
        # New vertical projects carry Anqora Signature unless the workspace turned it off.
        options["signature"] = {"template": signature.TEMPLATE_ID, "watermark": False}
    source = source.strip()
    authorization = validate_instagram(source, instagram)
    if authorization:
        source = authorization["url"]
    elif Path(source).expanduser().is_file():
        source = str(Path(source).expanduser().resolve())
    project_id = project_id or uuid.uuid4().hex[:12]
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    state = {"id": project_id, "source": source.strip(), "options": options,
             "status": "new", "stage": "waiting", "created": time.time(),
             "updated": time.time(), "cache": {}, "renders": {}, "error": None}
    if authorization:
        state["instagram_import"] = authorization
    if monitored:
        state["youtube_monitor"] = monitored
    if title:
        # Video title known before processing (Content Discovery); "name" stays for manual renames.
        project_titles.apply_title(state, title, "discovery")
    save_project(path, state)
    return state


def read_project(path):
    return read_json(Path(path) / "project.json")


def save_project(path, state):
    state["updated"] = time.time()
    atomic_json(Path(path) / "project.json", state)


def edit_transcript(path, words):
    path = Path(path)
    data = update_transcript(read_json(path / "transcript.json"), words)
    atomic_json(path / "transcript.json", data)
    state = read_project(path)
    # Preserve candidate time ranges for manual editing; changed words invalidate renders.
    state["status"] = "review"
    save_project(path, state)
    return data


def validate_segments(segments, duration):
    if not isinstance(segments, list):
        raise ValueError("Candidates must be a list.")
    if not segments:
        return []
    result = []
    for item in segments:
        if not isinstance(item, dict):
            raise ValueError("Each clip must be an object.")
        start, end = float(item["start"]), float(item["end"])
        score = float(item.get("overall", 0))
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end <= duration:
            raise ValueError("Clip times must be inside the source video.")
        if not math.isfinite(score) or not 0 <= score <= 10:
            raise ValueError("Clip score must be between 0 and 10.")
        record = dict(item)
        record.update(start=start, end=end,
                      hook=str(item.get("hook", "clip"))[:200], overall=score)
        result.append(record)
    return result


def instagram_source(path, state, stage):
    source = state["source"]
    auth = state.get("instagram_import") or {}
    try:
        authorized_post = instagram_import.post_identity(auth.get("url", ""))
        source_post = instagram_import.post_identity(source)
    except (TypeError, ValueError):
        authorized_post = None
        source_post = None
    if auth.get("authorized") is not True or not source_post or authorized_post != source_post:
        raise ValueError("Confirma la autorización en un proyecto de importación de Instagram.")
    media = path / "instagram.mp4"
    if media.is_symlink() or (media.exists() and (not media.is_file() or media.resolve() != media)):
        raise ValueError("El destino local del video de Instagram no es válido.")
    if (path / instagram_import.CANCEL_FILE).exists():
        raise instagram_import.Cancelled("Importación de Instagram cancelada.")
    if (media.is_file() and isinstance(state.get("source_meta"), dict)
            and state["cache"].get("instagram") == digest([source, file_identity(media)])):
        return media, state["source_meta"]
    stage("instagram download")

    def report(meta, done, total):
        state["source_meta"] = meta
        state["progress"] = {"stage":"instagram download","done":done,"total":total,
                             "detail":f"{done / 1024**2:.1f} MiB descargados"}
        save_project(path, state)

    file, meta = instagram_import.import_video(source, path, instagram_import.settings(auth["limits"]), report)
    state["cache"]["instagram"] = digest([source, file_identity(file)])
    state["source_meta"] = meta
    save_project(path, state)
    return file, meta


def run_project(path, action="all", preview=False, pick=None, resume=True,
                progress=None, on_detection=None, explicit_keys=None, automation_export=False, recovery=None, job=None):
    with project_cancel.scope(job):
        return _run_project(path, action, preview, pick, resume, progress, on_detection,
                            explicit_keys, automation_export, recovery)


def _run_project(path, action="all", preview=False, pick=None, resume=True,
                progress=None, on_detection=None, explicit_keys=None, automation_export=False, recovery=None):
    """Prepare candidates or render saved candidates; checkpoint every successful clip."""
    workspace = Path(path).resolve().parent
    path = Path(path).resolve()
    state = read_project(path)
    options = validate_options(state["options"])
    if action not in {"all", "prepare", "render"}:
        raise ValueError("Unknown project action.")
    def stage(name):
        project_cancel.check()
        state.update(status="running", stage=name, error=None,
                     progress={"stage": name, "done": 0, "total": 0,
                               "detail": ""})
        save_project(path, state)
        print(f"[{state['id']}] {name}", flush=True)
        if progress:
            progress(name)

    def transcribe_progress(done, total):
        project_cancel.check()
        state["progress"] = {"stage": "transcribe", "done": int(done),
                             "total": int(total),
                             "detail": f"chunk {done}/{total}"}
        save_project(path, state)

    try:
        if action in {"all", "prepare"}:
            stage("source")
            source_input = state["source"]
            local = Path(source_input).expanduser()
            monitored = state.get("youtube_monitor")
            instagram = instagram_import.candidate(source_input)
            if instagram:
                local, imported_meta = instagram_source(path, state, stage)
            is_url = not instagram and ingest.is_url(source_input)
            if not is_url and not local.is_file():
                raise ValueError(
                    f"Video file does not exist or URL is invalid: {source_input}")
            if not is_url and local.suffix.lower() not in ingest.VIDEO_EXTS:
                raise ValueError(
                    "Use a video file: MP4, MKV, WebM, MOV, M4V or AVI.")
            identity = file_identity(local) if local.is_file() else source_input
            source_key = digest(identity)
            cached_meta = (resume
                           and state["cache"].get("source_meta") == source_key
                           and isinstance(state.get("source_meta"), dict))
            if instagram:
                meta = imported_meta
                state["cache"]["source_meta"] = source_key
            elif cached_meta:
                meta = state["source_meta"]
                if is_url:
                    project_titles.apply_title(state, meta.get("title"), "metadata")
            else:
                meta = (ingest.probe_source(source_input, public_only=True) if monitored
                        else ingest.probe_source(source_input))
                meta.pop("formats", None)
                meta = {**meta, "long": ingest.is_long_source(meta)}
                state["source_meta"] = meta
                if is_url:
                    project_titles.apply_title(state, meta.get("title"), "metadata")
                if not monitored or (meta.get("availability") and meta.get("live_status") in {"not_live", "was_live"}):
                    state["cache"]["source_meta"] = source_key
                save_project(path, state)
            long = bool(meta.get("long", ingest.is_long_source(meta)))

            source = Path(state.get("video", "__missing__"))
            media_kind = str(meta.get("media_kind") or "")
            render_from_sections = bool(meta.get("render_from_sections", False))
            if (not resume or state["cache"].get("source") != source_key
                    or not source.is_file()):
                if monitored:
                    if not meta.get("availability"):
                        raise ValueError("No se pudo verificar el acceso público de YouTube. Se reintentará desde el monitor.")
                    if meta["availability"] != "public" or meta.get("channel_id") != monitored["channel"]:
                        state["monitor_restricted"] = True
                        raise ValueError("YouTube no ofrece un video público verificable para este canal.")
                    if meta.get("live_status") not in {"not_live", "was_live"}:
                        raise ValueError("El video de YouTube todavía no está disponible como grabación terminada.")
                    ingest.check_disk(path, meta.get("estimated_size"))
                    source = dt.resolve_source(source_input, path, public_only=True)
                    media_kind = "video"
                    render_from_sections = False
                elif is_url and long:
                    ingest.check_disk(path, None)
                    source, media_kind = ingest.download_discovery(
                        source_input, path, meta)
                    render_from_sections = True
                elif is_url:
                    ingest.check_disk(path, meta.get("estimated_size"))
                    source = dt.resolve_source(source_input, path)
                    media_kind = "video"
                    render_from_sections = False
                else:
                    source = local if instagram else dt.resolve_source(source_input, path)
                    media_kind = "video"
                    render_from_sections = False
                if not media_kind:
                    media_kind = ("audio"
                                  if source.suffix.lower() in ingest.AUDIO_EXTS
                                  else "video")
                state["video"] = str(source)
                state["cache"]["source"] = source_key
                state["cache"]["source_media"] = digest(file_identity(source))
                meta = {**meta, "long": long, "media_kind": media_kind,
                        "render_from_sections": render_from_sections}
                if is_url:
                    meta["discovery"] = str(source)
                state["source_meta"] = meta
                save_project(path, state)
            else:
                if not media_kind:
                    media_kind = ("audio"
                                  if source.suffix.lower() in ingest.AUDIO_EXTS
                                  else "video")
                render_from_sections = bool(
                    render_from_sections and is_url and long)
                meta = {**meta, "long": long, "media_kind": media_kind,
                        "render_from_sections": render_from_sections}
                if is_url:
                    meta["discovery"] = str(source)
                state["source_meta"] = meta

            if instagram and (path / instagram_import.CANCEL_FILE).exists():
                raise instagram_import.Cancelled("Importación de Instagram cancelada.")
            stage("transcribe")
            transcript_key = digest([
                dt.TRANSCRIPT_VERSION, file_identity(source),
                options["whisper_model"], options["device"], bool(long),
                media_kind, bool(render_from_sections), source_input])
            transcript_path = path / "transcript.json"
            if (not resume or state["cache"].get("transcript") != transcript_key
                    or not transcript_path.exists()):
                duration = meta.get("duration")
                if duration is None:
                    try:
                        duration = ingest.probe_source(
                            str(source)).get("duration")
                    except (OSError, ValueError):
                        duration = None
                media_only = (instagram or (is_url and long and media_kind == "video")) and meta.get("has_audio") is False
                if media_only and not duration:
                    raise ValueError(
                        "Cannot determine the duration of the silent source.")
                source_identity = file_identity(source)
                if media_only:
                    dt.write_media_transcript(
                        source, path, duration, source=source_input,
                        media_kind=media_kind,
                        render_from_sections=render_from_sections,
                        identity=source_identity)
                else:
                    started = time.monotonic()
                    dt.transcribe(
                        source, path, options["whisper_model"],
                        options["device"],
                        "int8" if options["device"] == "cpu" else "default",
                        duration=duration if long else None,
                        chunked=bool(long), source=source_input,
                        media_kind=media_kind,
                        render_from_sections=render_from_sections,
                        identity=source_identity,
                        progress=transcribe_progress)
                    state["automation_transcription"] = {"seconds": round(time.monotonic() - started, 4)}
                    if (is_url and long and media_kind == "audio"
                            and not read_json(transcript_path).get("words")):
                        visual = ingest.download_visual_discovery(
                            source_input, path)
                        data = read_json(transcript_path)
                        data.update(video=str(visual), media_kind="video")
                        atomic_json(transcript_path, data)
                        source = visual
                        media_kind = "video"
                        source_identity = file_identity(source)
                        state["video"] = str(source)
                        state["source_meta"] = {
                            **state.get("source_meta", {}),
                            "media_kind": "video",
                            "discovery": str(visual)}
                        state["cache"]["source_media"] = digest(source_identity)
                        transcript_key = digest([
                            dt.TRANSCRIPT_VERSION, source_identity,
                            options["whisper_model"], options["device"],
                            bool(long), media_kind,
                            bool(render_from_sections), source_input])
                        print("No speech; switching discovery to the "
                              "low-resolution visual video.", flush=True)
                state["cache"]["transcript"] = transcript_key
                if media_only:
                    state.pop("automation_transcription", None)
                else:
                    state["automation_transcription"]["key"] = transcript_key
                state["source_identity"] = source_identity
                state["progress"] = {"stage": "transcribe", "done": 1,
                                     "total": 1, "detail": "complete"}
                save_project(path, state)
            stage("detect")
            data = read_json(transcript_path)
            detection = video_types.detect_from_transcript(
                data, state.get("video"), path, options)
            options, state = apply_detection(
                path, state, options, detection, on_detection, explicit_keys)
            save_project(path, state)
            recipe = state["format_recipe"]
            discovery_key, selection_key = score_keys(transcript_key, data, options, recipe)
            candidates_path = path / "candidates.json"
            cache = state["cache"]
            discovery_hit = (resume and cache.get("discovery") == discovery_key
                             and candidates_path.is_file()
                             and cache.get("candidate_file") == file_identity(candidates_path))
            selection = (_read_cached_selection(path)
                         if discovery_hit and cache.get("selection") == selection_key
                         else None)
            search_mode = bool(options["search"] or options["semantic"])
            # All modes publish to the same files. Checkpoint invalidation before writing.
            if not discovery_hit or (search_mode and selection is None):
                cache.pop("discovery", None)
                cache.pop("selection", None)
            stage("discover")
            discovered = None
            if search_mode:
                if selection is None:
                    score_clips.run(path, **score_options(options))
                    discovered = time.time()
                    cache.update(discovery=discovery_key, selection=selection_key,
                                 candidate_file=file_identity(candidates_path))
                    save_project(path, state)
            else:
                if not discovery_hit:
                    score_clips.discover(
                        path, min_len=options["min_len"], max_len=options["max_len"],
                        preferred_len=options["preferred_len"],
                        profile=recipe.get("profile"),
                        band=(recipe["min_len"], recipe["max_len"]),
                        detection=state.get("detection"),
                        format_info=state.get("format"), resume=resume)
                    discovered = time.time()
                    cache.update(discovery=discovery_key,
                                 candidate_file=file_identity(candidates_path))
                    save_project(path, state)

                if selection is None:
                    cache.pop("selection", None)
                stage("select")
                if selection is None:
                    score_clips.select(
                        path,
                        min_score=options["min_score"] if options["min_score"] is not None else 8.0,
                        max_clips=options["max_clips"],
                        preferred_len=options["preferred_len"], llm=options["llm"])
                    cache["selection"] = selection_key
                    save_project(path, state)

            state["selection"] = (selection if selection is not None
                                  else read_json(path / "selection.json"))
            if discovered is not None:
                state["automation_discovery"] = {"detected_at": discovered, "key": discovery_key}
        project_cancel.check()
        adaptive_review = (action == "all" and not pick and not read_json(path / "segments.json")
                           and (state.get("youtube_monitor") or
                                (not options["strict_selection"] and
                                 suggestions(path, state.get("selection") or {}))))
        if action == "prepare" or adaptive_review:
            state.update(status="review", stage="ready for review")
        else:
            from export_settings import Store

            options, _, warning, template_decision = Store(workspace).resolve_explained(options, projects=True)
            print(f"Plantilla: {'aplicada' if template_decision['applied'] else 'no aplicada'} "
                  f"({template_decision['reason']}).", flush=True)
            if warning:
                print(warning, flush=True)
            state["template_decision"] = template_decision
            if recovery == "stable":
                options = {**options, "layout": "single", "camera_mode": "stable"}
            stage("render preview" if preview else "render")
            data = read_json(path / "transcript.json")
            source = Path(data["video"]).resolve()
            section_source = str(data.get("source") or state["source"])
            if state.get("source_identity") and state["source_identity"] != file_identity(source):
                raise ValueError("Source video changed since transcription. Find clips again before rendering.")
            segments = validate_segments(read_json(path / "segments.json"), data["duration"])
            if not segments and pick and not options["strict_selection"]:
                review = read_json(path / "selection.json") if (path / "selection.json").exists() else {}
                segments = validate_segments(suggestions(path, review), data["duration"])
                if len(pick.split(",")) > 5:
                    raise ValueError("Selecciona hasta cinco candidatos para revisión.")
            if not segments:
                stats = state.get("selection") or {}
                low = stats.get("score_min")
                high = stats.get("score_max")
                score = stats.get("min_score", options["min_score"] or 8.0)
                range_text = (f"Candidate scores {low:.1f}-{high:.1f}. "
                              if low is not None else "No candidates were found. ")
                raise ValueError(f"{range_text}No clips reached {score:.1f}. "
                                 f"Lower the minimum score or run this project with "
                                 f"--action prepare to review the range.")
            # Assign stable IDs before subset selection so names do not shift.
            segments = [{**s, "id": f"{i:03}"} for i, s in enumerate(segments, 1)]
            segments = score_clips.pick_segments(segments, pick)
            out = path / ("previews" if preview else "clips")
            out.mkdir(exist_ok=True)
            state["render_recovery"] = None
            frame_options = options["signature"]
            frame = signature.load(frame_options["template"]) if frame_options else None
            try:
                use_mark = options["use_watermark"] and recovery != "watermark" and (not frame or frame_options["watermark"])
                mark = watermark.Store(workspace).for_render() if use_mark else None
            except watermark.WatermarkError as exc:
                raise render_clips.WatermarkRenderFailure(str(exc), "watermark") from exc
            brand = branding.load_brand(options["brand"]) if options["brand"] else None
            transcript_digest = digest(data["words"])
            render_from_sections = bool(
                (state.get("source_meta") or {}).get("render_from_sections")
                or data.get("render_from_sections"))
            cached_full = (sections.find_full_source(path)
                           if render_from_sections else None)
            if cached_full is not None:
                print(f"Using cached full source: {cached_full.name}", flush=True)
                render_from_sections = False
                source = cached_full
            section_plan = {}
            if render_from_sections:
                groups = sections.plan_sections(
                    segments, data.get("duration") or 0)
                for group_index, group in enumerate(groups, 1):
                    for clip_index in group["clips"]:
                        section_plan[clip_index] = (group_index, group)
                W, H = None, None
            else:
                W, H = None, None
            loaded_sections = {}
            failed_sections = {}
            render_errors = []
            state["render_errors"] = render_errors
            outputs = []
            render_cancel = path / ".render-cancel"

            def emit_render(info):
                state["progress"] = {"stage": "render", "done": i - 1, "total": len(segments),
                                     "detail": info["stage"], "render": info}
                save_project(path, state)

            for i, segment in enumerate(segments, 1):
                stage(f"{'preview' if preview else 'render'} {i}/{len(segments)}")
                tracker = render_progress.Progress(emit_render, render_cancel.exists)
                tracker.update("preparation")
                tracker.check()
                render_source = source
                source_offset = 0.0
                section_key = None
                group_index = None
                if render_from_sections:
                    group_index, group = section_plan[i - 1]
                    source_offset = float(group["start"])
                    section_key = digest([
                        section_source, group["start"], group["end"],
                        sections.SECTION_VERSION])
                key = export_cache.recipe(source, segment, data["words"], options, brand, mark, frame,
                                          preview, section_key, recovery, automation_export)
                cached = export_cache.verified(state.setdefault("render_artifacts", {}).get(key), out, preview) if resume else None
                if resume and cached is None:
                    old = export_cache.legacy_project(state, source, segment, data["words"], options, brand,
                                                      mark, frame, preview, source_offset, section_key, recovery, out)
                    if old is not None:
                        cached = old
                        state["render_artifacts"][key] = export_cache.record(old, preview, segment, automation_export, section_key)
                if cached is not None:
                    tracker.update("reuse")
                    tracker.update("ready")
                    outputs.append(str(cached))
                    state["last_outputs"] = outputs
                    continue
                tracker.update("inspection")
                if render_from_sections:
                    if group_index in failed_sections:
                        render_errors.append(
                            {"clip": segment["id"],
                             "error": failed_sections[group_index]})
                        continue
                    loaded = loaded_sections.get(group_index)
                    if loaded is None:
                        try:
                            render_source = sections.ensure_section(
                                section_source, path, group_index,
                                group["start"], group["end"])
                            W, H = export_cache.dimensions(render_source, path)
                            loaded_sections[group_index] = (
                                render_source, W, H)
                        except ingest.SectionDownloadTimeout as exc:
                            print(f"Section download stalled: {exc}", flush=True)
                            print("Downloading the full source once and "
                                  "rendering from it instead.", flush=True)
                            source = sections.ensure_full_source(
                                section_source, path)
                            render_from_sections = False
                            source_offset = 0.0
                            section_key = None
                            W, H = export_cache.dimensions(source, path)
                            render_source = source
                            key = export_cache.recipe(source, segment, data["words"], options, brand, mark, frame,
                                                      preview, None, recovery, automation_export)
                        except (Exception, SystemExit) as exc:
                            failed_sections[group_index] = str(exc)
                            render_errors.append(
                                {"clip": segment["id"], "error": str(exc)})
                            save_project(path, state)
                            continue
                    else:
                        render_source, W, H = loaded
                try:
                    if W is None:
                        W, H = export_cache.dimensions(render_source, path)
                    started = time.monotonic()
                    output = render_clips.render({**segment, "id": segment["id"] + "-" + key[:8]}, data["words"], render_source, W, H, path,
                        options["aspect"], out_dir=out, style=options["style"],
                        do_tighten=options["tighten"], loudnorm=options["loudnorm"], preview=preview,
                        brand=brand, layout=options["layout"], centers=options["centers"], camera_mode=options["camera_mode"],
                        caption=options["caption"], source_offset=source_offset, mark=mark,
                        fit=options["fit"], facecam_box=options["facecam_box"], facecam_height=options["facecam_height"],
                        export_profile=options["export_profile"], progress=tracker,
                        **({"signature_frame": frame} if frame else {}),
                        retain_for_repair=automation_export, burn_subtitles=recovery != "subtitles",
                        transcript_info={"model": data.get("model"), "origin": "project",
                                         "transcript_version": data.get("transcript_version"),
                                         "transcript_hash": transcript_digest,
                                         "template": template_decision})
                except render_progress.Cancelled:
                    raise
                except render_clips.RenderFailure as exc:
                    state["last_outputs"] = outputs
                    if exc.alternative:
                        state["render_recovery"] = {"alternative": exc.alternative,
                            "pick": str(int(segment["id"])), "preview": preview}
                    raise
                except (Exception, SystemExit) as exc:
                    if not render_from_sections:
                        raise
                    render_errors.append(
                        {"clip": segment["id"], "error": str(exc)})
                    save_project(path, state)
                    continue
                state["renders"][key] = str(output)
                state["render_artifacts"][key] = export_cache.record(Path(output), preview, segment, automation_export, section_key, recovery)
                state["last_outputs"] = [*outputs, str(output)]
                if not preview:
                    transcript_metrics = state.get("automation_transcription") or {}
                    discovery_metrics = state.get("automation_discovery") or {}
                    state.setdefault("automation_render_metrics", {})[Path(output).name] = {
                        "render_seconds": round(time.monotonic() - started, 4),
                        "stages": tracker.times,
                        "available_at": time.time(),
                        "detected_at": discovery_metrics.get("detected_at")
                        if discovery_metrics.get("key") == state["cache"].get("discovery") else None,
                        "source_transcription": transcript_metrics
                        if transcript_metrics.get("key") == state["cache"].get("transcript") else {},
                    }
                outputs.append(str(output))
                save_project(path, state)
            state["last_outputs"] = outputs
            if render_errors:
                message = f"{len(render_errors)} clip(s) failed to render."
                if not outputs:
                    raise ValueError(message + " Sections stay cached for retry.")
                state.update(status="failed", stage="render incomplete",
                             error=message + " Successful clips were kept.")
                save_project(path, state)
                return state
            project_cancel.check()
            if render_from_sections and not preview and not automation_export:
                sections.cleanup_sections(path)
            state.update(status="review" if preview else "complete", stage="preview ready" if preview else "complete")
        save_project(path, state)
        return state
    except project_cancel.Cancelled as exc:
        state.update(status="cancelled", error=str(exc))
        save_project(path, state)
        return state
    except (Exception, SystemExit) as exc:
        cancelled = isinstance(exc, (instagram_import.Cancelled, render_progress.Cancelled))
        alternative = exc.alternative if isinstance(exc, render_clips.RenderFailure) else None
        if alternative and not state.get("render_recovery"):
            state["render_recovery"] = {"alternative": alternative, "pick": pick, "preview": preview}
        state.update(status="cancelled" if cancelled else "review" if alternative else "failed", error=str(exc),
                     stage="render recovery" if alternative else state.get("stage", "failed"))
        save_project(path, state)
        raise
    finally:
        if action != "prepare":
            (path / ".render-cancel").unlink(missing_ok=True)


def run_batch(sources, root, options, runner=None, brief_text=None, **kwargs):
    if not isinstance(sources, list) or not sources or any(not isinstance(s, str) for s in sources):
        raise ValueError("Batch input must be a non-empty JSON list of video paths or URLs.")
    results = []
    for source in sources:
        state = create_project(root, source, options)
        path = project_path(root, state["id"])
        if brief_text:
            import campaign
            campaign.save_rules(path, campaign.parse_brief(brief_text))
        try:
            result = (runner or run_project)(path, **kwargs)
            results.append({"id": state["id"], "source": source, "status": result["status"]})
        except (Exception, SystemExit) as exc:
            results.append({"id": state["id"], "source": source, "status": "failed", "error": str(exc)})
    return results
