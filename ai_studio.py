import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

from admin import admin_required, csrf_token, get_content, get_db, require_csrf
from ai_schema import missing_ai_schema_tables
from ai_studio_storage import R2Storage, R2StorageError
from database import DatabaseError


ai_studio_bp = Blueprint("ai_studio", __name__, url_prefix="/ai-studio")
MAX_VIDEO_BYTES = 25 * 1024 * 1024
VIDEO_REQUEST_OVERHEAD_BYTES = 128 * 1024
MAX_SCRIPT_CHARS = 20000
MAX_SCRIPT_REQUEST_BYTES = 64 * 1024
MAX_QUIZ_REQUEST_BYTES = 32 * 1024
DEFAULT_MAX_ASSETS = 20
DEFAULT_MAX_STORAGE_BYTES = 512 * 1024 * 1024
MEDIA_INSPECTION_TIMEOUT_SECONDS = 15
_STORAGE_LOCK_NAME = ".ai-studio.lock"
_R2_QUOTA_LOCK_KEY = 718340621
_UPLOAD_CHUNK_BYTES = 64 * 1024
_ASSET_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_SCRIPT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_R2_OBJECT_KEY_PATTERN = re.compile(
    r"^ai-studio/(?P<asset_id>[0-9a-f]{32})\.(?:mp4|webm)$"
)
_VIDEO_TYPES = {
    ".mp4": ("video/mp4", lambda payload: len(payload) >= 12 and payload[4:8] == b"ftyp"),
    ".webm": ("video/webm", lambda payload: payload.startswith(b"\x1a\x45\xdf\xa3")),
}
_PROCESS_STORAGE_LOCK = threading.Lock()


class StorageBusyError(Exception):
    pass


class InvalidVideoUpload(Exception):
    pass


def resolve_storage_backend(
    requested_backend,
    runtime_environment,
    *,
    vercel=False,
    testing=False,
):
    requested_backend = (requested_backend or "").strip().lower()
    runtime_environment = (runtime_environment or "").strip().lower()
    if requested_backend == "r2":
        required = (
            "CLOUDFLARE_R2_ACCOUNT_ID",
            "CLOUDFLARE_R2_ACCESS_KEY_ID",
            "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
            "CLOUDFLARE_R2_BUCKET",
        )
        return "r2" if all(os.environ.get(key, "").strip() for key in required) else "disabled"
    if vercel or requested_backend != "local":
        return "disabled"
    if testing or runtime_environment == "development":
        return "local"
    return "disabled"


def _studio_root():
    return Path(current_app.instance_path) / "ai_studio"


def _storage_enabled():
    return current_app.config.get("AI_STUDIO_STORAGE_BACKEND") in {"local", "r2"}


def _r2_enabled():
    return current_app.config.get("AI_STUDIO_STORAGE_BACKEND") == "r2"


def _r2_storage():
    try:
        return R2Storage()
    except R2StorageError:
        current_app.logger.error("AI Studio private R2 storage is unavailable.")
        abort(503, description="Private video storage is not configured or available.")


def _database_videos():
    rows = get_db().execute(
        """
        SELECT a.asset_id, a.title, a.original_name, a.mime_type, a.size_bytes,
               a.status, a.created_at, l.title AS lesson_title,
               l.description, l.summary, l.objectives, l.subject, l.category,
               l.learning_path, l.status AS lesson_status
        FROM ai_video_assets a
        LEFT JOIN ai_lessons l ON l.asset_id = a.asset_id
        ORDER BY a.created_at DESC
        """
    ).fetchall()
    fields = (
        "asset_id",
        "title",
        "original_name",
        "mime_type",
        "size_bytes",
        "status",
        "created_at",
        "lesson_title",
        "description",
        "summary",
        "objectives",
        "subject",
        "category",
        "learning_path",
        "lesson_status",
    )
    videos = [{field: row[field] for field in fields} for row in rows]
    for video in videos:
        if video["objectives"]:
            video["objectives"] = json.loads(video["objectives"])
        video["quiz_json"] = _quiz_json(video.get("asset_id"))
    return sorted(videos, key=lambda video: video.get("created_at", ""), reverse=True)


def _quiz_json(asset_id):
    if not asset_id:
        return ""
    lesson = get_db().execute(
        "SELECT lesson_id FROM ai_lessons WHERE asset_id = ?", (asset_id,)
    ).fetchone()
    if lesson is None:
        return ""
    questions = get_db().execute(
        """
        SELECT question, options_json, answer_index, explanation
        FROM ai_quiz_questions
        WHERE lesson_id = ?
        ORDER BY sort_order, question_id
        """,
        (lesson["lesson_id"],),
    ).fetchall()
    return json.dumps(
        [
            {
                "question": row["question"],
                "options": json.loads(row["options_json"]),
                "answer": row["answer_index"],
                "explanation": row["explanation"],
            }
            for row in questions
        ],
        ensure_ascii=False,
        indent=2,
    ) if questions else ""


def _persist_local_video(record):
    db = get_db()
    try:
        db.execute(
            """
            INSERT INTO ai_video_assets (
                asset_id, storage_key, title, original_name, mime_type,
                size_bytes, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?)
            """,
            (
                record["asset_id"],
                record["storage_name"],
                record["title"],
                record["original_name"],
                record["mime_type"],
                record["size_bytes"],
                record["created_at"],
            ),
        )
        db.commit()
    except DatabaseError:
        db.rollback()
        raise


def _persist_r2_video(record, temporary_path):
    storage = _r2_storage()
    db = get_db()
    if db.is_postgres:
        db.execute("SELECT pg_advisory_xact_lock(?)", (_R2_QUOTA_LOCK_KEY,))
    else:
        db.execute("BEGIN IMMEDIATE")
    usage = db.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM ai_video_assets)
              + (SELECT COUNT(*) FROM ai_script_drafts) AS asset_count,
            (SELECT COALESCE(SUM(size_bytes), 0) FROM ai_video_assets)
              + (SELECT COALESCE(SUM(LENGTH(script)), 0) FROM ai_script_drafts)
              AS storage_bytes
        """
    ).fetchone()
    quota_message = _quota_message(
        usage["asset_count"],
        usage["storage_bytes"],
        added_assets=1,
        added_bytes=record["size_bytes"],
    )
    if quota_message:
        db.rollback()
        flash(quota_message, "error")
        return False

    storage_key = f"ai-studio/{record['asset_id']}{Path(record['original_name']).suffix.lower()}"
    record["storage_key"] = storage_key
    try:
        storage.put_file(temporary_path, storage_key, record["mime_type"])
        db.execute(
            """
            INSERT INTO ai_video_assets (
                asset_id, storage_key, title, original_name, mime_type,
                size_bytes, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?)
            """,
            (
                record["asset_id"],
                storage_key,
                record["title"],
                record["original_name"],
                record["mime_type"],
                record["size_bytes"],
                record["created_at"],
            ),
        )
        db.commit()
    except (DatabaseError, R2StorageError):
        db.rollback()
        try:
            storage.delete(storage_key)
        except R2StorageError:
            current_app.logger.error("AI Studio failed private R2 upload cleanup.")
        raise
    return True


def _positive_limit(config_key, default):
    value = current_app.config.get(config_key, default)
    if isinstance(value, bool):
        abort(503, description="AI Studio storage limits are misconfigured.")
    try:
        value = int(value)
    except (TypeError, ValueError):
        abort(503, description="AI Studio storage limits are misconfigured.")
    if value < 1:
        abort(503, description="AI Studio storage limits are misconfigured.")
    return value


def _find_ffprobe():
    configured_path = current_app.config.get("AI_STUDIO_FFPROBE_PATH")
    candidate = configured_path.strip() if isinstance(configured_path, str) else ""
    return shutil.which(candidate or "ffprobe")


def _inspect_video(ffprobe_path, video_path, extension):
    command = [
        ffprobe_path,
        "-v",
        "error",
        "-probesize",
        "5000000",
        "-analyzeduration",
        "5000000",
        "-max_alloc",
        "67108864",
        "-protocol_whitelist",
        "file,pipe",
        "-select_streams",
        "v:0",
        "-show_entries",
        "format=format_name:stream=codec_type,codec_name",
        "-of",
        "json",
        str(video_path),
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=MEDIA_INSPECTION_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        current_app.logger.warning("AI Studio media inspection failed (ffprobe timed out).")
        return False
    except OSError as error:
        current_app.logger.warning(
            "AI Studio media inspection failed (%s).",
            type(error).__name__,
        )
        return False
    if result.returncode != 0:
        return False

    try:
        inspection = json.loads(result.stdout)
        if not isinstance(inspection, dict):
            return False
        container = inspection.get("format")
        if not isinstance(container, dict):
            return False
        format_value = container.get("format_name")
        if not isinstance(format_value, str):
            return False
        format_names = set(format_value.split(","))
        streams = inspection.get("streams", [])
        if not isinstance(streams, list):
            return False
    except (TypeError, json.JSONDecodeError):
        return False

    expected_format = {"mp4"} if extension == ".mp4" else {"webm"}
    if not format_names.intersection(expected_format):
        return False
    return any(
        stream.get("codec_type") == "video"
        and stream.get("codec_name")
        and stream.get("codec_name") != "unknown"
        for stream in streams
        if isinstance(stream, dict)
    )


@contextmanager
def _storage_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with _PROCESS_STORAGE_LOCK:
        lock_path = root / _STORAGE_LOCK_NAME
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as error:
                    raise StorageBusyError from error
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise StorageBusyError from error
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _storage_usage(root):
    if not root.is_dir():
        return 0, 0
    try:
        files = [
            path
            for path in root.iterdir()
            if path.is_file() and not path.is_symlink() and path.name != _STORAGE_LOCK_NAME
        ]
        total_bytes = sum(path.stat().st_size for path in files)
    except OSError:
        current_app.logger.error("AI Studio storage usage could not be read.")
        raise

    script_files = [
        path for path in files if path.name.startswith("script-") and path.suffix == ".json"
    ]
    video_metadata = [
        path for path in files if path.name.startswith("video-") and path.suffix == ".json"
    ]
    video_metadata_ids = {
        path.stem[len("video-") :]
        for path in video_metadata
        if _ASSET_ID_PATTERN.fullmatch(path.stem[len("video-") :])
    }
    video_files = [
        path
        for path in files
        if path.suffix.lower() in {".mp4", ".webm"}
        and _ASSET_ID_PATTERN.fullmatch(path.stem)
    ]
    orphan_video_count = len({path.stem for path in video_files} - video_metadata_ids)
    pending_upload_count = sum(1 for path in files if path.name.endswith(".upload"))
    asset_count = (
        len(script_files)
        + len(video_metadata)
        + orphan_video_count
        + pending_upload_count
    )
    return asset_count, total_bytes


def _quota_message(asset_count, storage_bytes, added_assets, added_bytes):
    max_assets = _positive_limit("AI_STUDIO_MAX_ASSETS", DEFAULT_MAX_ASSETS)
    max_storage_bytes = _positive_limit(
        "AI_STUDIO_MAX_STORAGE_BYTES",
        DEFAULT_MAX_STORAGE_BYTES,
    )
    if asset_count + added_assets > max_assets:
        return "Studio asset limit reached. No files were removed; contact an administrator."
    if storage_bytes + added_bytes > max_storage_bytes:
        return "Studio storage limit reached. No files were removed; contact an administrator."
    return None


def _encode_json(data):
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _safe_asset_id(asset_id):
    if not _ASSET_ID_PATTERN.fullmatch(asset_id):
        abort(404)
    return asset_id


def _metadata_path(asset_id):
    return _studio_root() / f"video-{_safe_asset_id(asset_id)}.json"


def _read_metadata(path):
    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        current_app.logger.error("AI Studio metadata could not be read.")
        abort(500)
    return data if isinstance(data, dict) else abort(500)


def _write_json_bytes(path, payload):
    temporary_path = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        with temporary_path.open("xb") as file:
            file.write(payload)
        temporary_path.replace(path)
    except OSError:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            current_app.logger.error("AI Studio temporary metadata cleanup failed.")
        raise


def _copy_upload_stream(stream, destination, expected_size):
    copied = 0
    while True:
        chunk = stream.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        copied += len(chunk)
        if copied > expected_size or copied > MAX_VIDEO_BYTES:
            raise InvalidVideoUpload
        destination.write(chunk)
    if copied != expected_size:
        raise InvalidVideoUpload


def _list_videos():
    root = _studio_root()
    if not root.is_dir():
        return []
    rows = get_db().execute(
        """
        SELECT a.asset_id, a.status, l.title AS lesson_title,
               l.description, l.summary, l.objectives, l.subject, l.category,
               l.learning_path, l.status AS lesson_status
        FROM ai_video_assets a
        LEFT JOIN ai_lessons l ON l.asset_id = a.asset_id
        """
    ).fetchall()
    fields = (
        "status",
        "lesson_title",
        "description",
        "summary",
        "objectives",
        "subject",
        "category",
        "learning_path",
        "lesson_status",
    )
    saved_videos = {
        row["asset_id"]: {field: row[field] for field in fields}
        for row in rows
    }
    videos = []
    for path in root.glob("video-*.json"):
        data = _read_metadata(path)
        if _ASSET_ID_PATTERN.fullmatch(str(data.get("asset_id", ""))):
            saved = saved_videos.get(data["asset_id"])
            if saved:
                data.update(saved)
                if data["objectives"]:
                    data["objectives"] = json.loads(data["objectives"])
            data["quiz_json"] = _quiz_json(data["asset_id"])
            videos.append(data)
    return sorted(videos, key=lambda video: video.get("created_at", ""), reverse=True)


def _list_scripts():
    if _r2_enabled():
        rows = get_db().execute(
            "SELECT script_id, title, script, updated_at "
            "FROM ai_script_drafts ORDER BY updated_at DESC"
        ).fetchall()
        return [
            {
                "script_id": row["script_id"],
                "title": row["title"],
                "script": row["script"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]
    root = _studio_root()
    if not root.is_dir():
        return []
    scripts = []
    for path in root.glob("script-*.json"):
        data = _read_metadata(path)
        if _ASSET_ID_PATTERN.fullmatch(str(data.get("script_id", ""))):
            scripts.append(data)
    return sorted(scripts, key=lambda script: script.get("updated_at", ""), reverse=True)


@ai_studio_bp.before_request
def enforce_studio_security():
    if request.endpoint == "ai_studio.upload_video":
        request.max_content_length = MAX_VIDEO_BYTES + VIDEO_REQUEST_OVERHEAD_BYTES
    elif request.endpoint in {"ai_studio.save_script", "ai_studio.update_script"}:
        request.max_content_length = MAX_SCRIPT_REQUEST_BYTES
    elif request.endpoint == "ai_studio.save_quiz":
        request.max_content_length = MAX_QUIZ_REQUEST_BYTES
    if "admin_id" not in session:
        return redirect(url_for("admin.login", next=request.full_path.rstrip("?")))
    if request.method == "POST":
        require_csrf()
    if _storage_enabled() and missing_ai_schema_tables():
        current_app.logger.warning(
            "AI Studio is unavailable because its database schema is incomplete."
        )
        return (
            render_template(
                "admin/ai_studio_unavailable.html",
                content=get_content(),
                csrf_token=csrf_token,
            ),
            503,
        )


@ai_studio_bp.errorhandler(RequestEntityTooLarge)
def handle_oversized_studio_request(error):
    if request.endpoint == "ai_studio.upload_video":
        message = "Upload request is too large. Videos must be 25 MiB or smaller."
    elif request.endpoint == "ai_studio.save_quiz":
        message = "Quiz request is too large. Keep quiz data within the allowed limit."
    else:
        message = "Script request is too large. Keep scripts within the allowed limit."
    flash(message, "error")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.after_request
def secure_studio_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@ai_studio_bp.route("")
@admin_required
def index():
    storage_enabled = _storage_enabled()
    if _r2_enabled():
        videos = _database_videos()
    elif storage_enabled:
        videos = _list_videos()
    else:
        videos = []
    scripts = _list_scripts() if storage_enabled else []
    return render_template(
        "admin/ai_studio.html",
        content=get_content(),
        videos=videos,
        scripts=scripts,
        storage_enabled=storage_enabled,
        storage_backend=current_app.config.get("AI_STUDIO_STORAGE_BACKEND"),
        csrf_token=csrf_token,
        max_script_chars=MAX_SCRIPT_CHARS,
    )


@ai_studio_bp.route("/history")
@admin_required
def history():
    return render_template(
        "admin/ai_studio_history.html",
        content=get_content(),
        csrf_token=csrf_token,
    )


@ai_studio_bp.route("/scripts", methods=["POST"])
@admin_required
def save_script():
    if not _storage_enabled():
        abort(503, description="AI Studio local storage is unavailable on this deployment.")

    title = request.form.get("title", "").strip()
    script = request.form.get("script", "").strip()
    if not title or len(title) > 120:
        flash("Enter a script title of 1–120 characters.", "error")
        return redirect(url_for("ai_studio.index"))
    if not script or len(script) > MAX_SCRIPT_CHARS:
        flash(f"Enter a script of 1–{MAX_SCRIPT_CHARS} characters.", "error")
        return redirect(url_for("ai_studio.index"))

    script_id = uuid.uuid4().hex
    record = {
        "script_id": script_id,
        "title": title,
        "script": script,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    encoded_record = _encode_json(record)
    if _r2_enabled():
        db = get_db()
        if db.is_postgres:
            db.execute("SELECT pg_advisory_xact_lock(?)", (_R2_QUOTA_LOCK_KEY,))
        else:
            db.execute("BEGIN IMMEDIATE")
        usage = db.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM ai_video_assets)
                  + (SELECT COUNT(*) FROM ai_script_drafts) AS asset_count,
                (SELECT COALESCE(SUM(size_bytes), 0) FROM ai_video_assets)
                  + (SELECT COALESCE(SUM(LENGTH(script)), 0) FROM ai_script_drafts)
                  AS storage_bytes
            """
        ).fetchone()
        quota_message = _quota_message(
            usage["asset_count"],
            usage["storage_bytes"],
            added_assets=1,
            added_bytes=len(encoded_record),
        )
        if quota_message:
            db.rollback()
            flash(quota_message, "error")
            return redirect(url_for("ai_studio.index"))
        db.execute(
            "INSERT INTO ai_script_drafts (script_id, title, script, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (script_id, title, script, record["updated_at"]),
        )
        db.commit()
        flash("Script draft saved in private storage.", "success")
        return redirect(url_for("ai_studio.index"))
    root = _studio_root()
    root.mkdir(parents=True, exist_ok=True)
    try:
        with _storage_lock(root):
            asset_count, storage_bytes = _storage_usage(root)
            quota_message = _quota_message(
                asset_count,
                storage_bytes,
                added_assets=1,
                added_bytes=len(encoded_record),
            )
            if quota_message:
                flash(quota_message, "error")
                return redirect(url_for("ai_studio.index"))
            _write_json_bytes(root / f"script-{script_id}.json", encoded_record)
    except StorageBusyError:
        flash("Studio storage is busy. Please retry in a moment.", "error")
        return redirect(url_for("ai_studio.index"))
    except OSError:
        current_app.logger.error("AI Studio script draft could not be saved.")
        abort(503, description="The local AI Studio storage could not save this script.")

    flash("Script draft saved to this local development instance.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/scripts/<script_id>", methods=["POST"])
@admin_required
def update_script(script_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    if not _SCRIPT_ID_PATTERN.fullmatch(script_id):
        abort(404)
    title = request.form.get("title", "").strip()
    script = request.form.get("script", "").strip()
    if not title or len(title) > 120 or not script or len(script) > MAX_SCRIPT_CHARS:
        flash("Enter a title of 1–120 characters and script of 1–20,000 characters.", "error")
        return redirect(url_for("ai_studio.index"))
    updated_at = datetime.now(timezone.utc).isoformat()
    if _r2_enabled():
        db = get_db()
        result = db.execute(
            """
            UPDATE ai_script_drafts SET title = ?, script = ?, updated_at = ?
            WHERE script_id = ?
            """,
            (title, script, updated_at, script_id),
        )
        if result.rowcount != 1:
            abort(404)
        db.commit()
    else:
        path = _studio_root() / f"script-{script_id}.json"
        if not path.is_file():
            abort(404)
        record = _read_metadata(path)
        if record.get("script_id") != script_id:
            abort(404)
        record.update(title=title, script=script, updated_at=updated_at)
        try:
            _write_json_bytes(path, _encode_json(record))
        except OSError:
            current_app.logger.error("AI Studio script draft could not be updated.")
            abort(503, description="The local AI Studio storage could not save this script.")
    flash("Script draft updated.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/scripts/<script_id>/delete", methods=["POST"])
@admin_required
def delete_script(script_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    if not _SCRIPT_ID_PATTERN.fullmatch(script_id):
        abort(404)

    if _r2_enabled():
        db = get_db()
        try:
            result = db.execute(
                "DELETE FROM ai_script_drafts WHERE script_id = ?",
                (script_id,),
            )
            if result.rowcount != 1:
                abort(404)
            db.commit()
        except DatabaseError:
            db.rollback()
            current_app.logger.error("AI Studio script draft could not be deleted.")
            abort(503, description="The script could not be deleted. Please retry.")
    else:
        root = _studio_root()
        path = root / f"script-{script_id}.json"
        try:
            with _storage_lock(root):
                if not path.is_file():
                    abort(404)
                record = _read_metadata(path)
                if record.get("script_id") != script_id:
                    abort(404)
                path.unlink()
        except StorageBusyError:
            flash("Studio storage is busy. Please retry in a moment.", "error")
            return redirect(url_for("ai_studio.index"))
        except OSError:
            current_app.logger.error("AI Studio local script draft could not be deleted.")
            abort(503, description="The script could not be deleted. Please retry.")

    flash("Script draft deleted.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/upload", methods=["POST"])
@admin_required
def upload_video():
    if not _storage_enabled():
        abort(503, description="AI Studio uploads are disabled on this deployment.")
    ffprobe_path = _find_ffprobe()
    if not ffprobe_path:
        flash(
            "Video uploads are unavailable because ffprobe is not configured on this server.",
            "error",
        )
        return redirect(url_for("ai_studio.index"))

    upload = request.files.get("video")
    if not upload or not upload.filename:
        flash("Choose an MP4 or WebM video to upload.", "error")
        return redirect(url_for("ai_studio.index"))

    filename = secure_filename(upload.filename)
    extension = Path(filename).suffix.lower()
    if extension not in _VIDEO_TYPES:
        flash("Choose an MP4 or WebM video.", "error")
        return redirect(url_for("ai_studio.index"))

    try:
        upload.stream.seek(0, os.SEEK_END)
        file_size = upload.stream.tell()
        upload.stream.seek(0)
        signature = upload.stream.read(12)
        upload.stream.seek(0)
    except (AttributeError, OSError, ValueError):
        flash("The uploaded file could not be read safely.", "error")
        return redirect(url_for("ai_studio.index"))

    if file_size > MAX_VIDEO_BYTES:
        flash("Videos must be 25 MiB or smaller.", "error")
        return redirect(url_for("ai_studio.index"))

    mime_type, signature_check = _VIDEO_TYPES[extension]
    if not signature_check(signature):
        flash("The file contents do not match a valid MP4 or WebM signature.", "error")
        return redirect(url_for("ai_studio.index"))
    if upload.mimetype not in {mime_type, "application/octet-stream"}:
        flash("The declared media type does not match the selected video format.", "error")
        return redirect(url_for("ai_studio.index"))

    asset_id = uuid.uuid4().hex
    storage_name = f"{asset_id}{extension}"
    record = {
        "asset_id": asset_id,
        "title": Path(filename).stem[:120] or "Untitled video",
        "original_name": filename,
        "storage_name": storage_name,
        "mime_type": mime_type,
        "size_bytes": file_size,
        "status": "draft",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    encoded_record = _encode_json(record)
    root = _studio_root()
    temporary_path = root / f".{asset_id}.upload"
    media_path = root / storage_name
    metadata_path = root / f"video-{asset_id}.json"
    try:
        with _storage_lock(root):
            if not _r2_enabled():
                asset_count, storage_bytes = _storage_usage(root)
                quota_message = _quota_message(
                    asset_count,
                    storage_bytes,
                    added_assets=1,
                    added_bytes=file_size + len(encoded_record),
                )
                if quota_message:
                    flash(quota_message, "error")
                    return redirect(url_for("ai_studio.index"))
            try:
                with temporary_path.open("xb") as file:
                    _copy_upload_stream(upload.stream, file, file_size)
                if not _inspect_video(ffprobe_path, temporary_path, extension):
                    flash(
                        "This video could not be safely validated and was not saved.",
                        "error",
                    )
                    return redirect(url_for("ai_studio.index"))
                if _r2_enabled():
                    if not _persist_r2_video(record, temporary_path):
                        return redirect(url_for("ai_studio.index"))
                else:
                    temporary_path.replace(media_path)
                    try:
                        _write_json_bytes(metadata_path, encoded_record)
                        _persist_local_video(record)
                    except DatabaseError:
                        media_path.unlink(missing_ok=True)
                        metadata_path.unlink(missing_ok=True)
                        raise
            except InvalidVideoUpload:
                flash("The uploaded file could not be safely validated.", "error")
                return redirect(url_for("ai_studio.index"))
            except OSError:
                try:
                    media_path.unlink(missing_ok=True)
                except OSError:
                    current_app.logger.error("AI Studio failed upload cleanup.")
                raise
            finally:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    current_app.logger.error("AI Studio temporary upload cleanup failed.")
    except StorageBusyError:
        flash("Studio storage is busy. Please retry in a moment.", "error")
        return redirect(url_for("ai_studio.index"))
    except OSError:
        current_app.logger.error("AI Studio video could not be saved locally.")
        abort(503, description="The local AI Studio storage could not save this video.")
    except R2StorageError:
        current_app.logger.error("AI Studio private video storage operation failed.")
        abort(503, description="Private video storage is temporarily unavailable.")

    if _r2_enabled():
        flash("Video uploaded as a private draft to private Cloudflare R2 storage.", "success")
    else:
        flash("Video uploaded as a private draft on this local instance.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/approve", methods=["POST"])
@admin_required
def approve_video(asset_id):
    if not _storage_enabled():
        abort(503, description="AI Studio local storage is unavailable on this deployment.")

    if _r2_enabled():
        db = get_db()
        result = db.execute(
            """
            UPDATE ai_video_assets
            SET status = 'approved', approved_at = ?
            WHERE asset_id = ?
            """,
            (datetime.now(timezone.utc).isoformat(), _safe_asset_id(asset_id)),
        )
        if result.rowcount != 1:
            abort(404)
        db.commit()
        flash("Video approved. It remains private to administrators.", "success")
        return redirect(url_for("ai_studio.index"))

    root = _studio_root()
    path = _metadata_path(asset_id)
    try:
        with _storage_lock(root):
            if not path.is_file():
                abort(404)
            record = _read_metadata(path)
            record["status"] = "approved"
            record["approved_at"] = datetime.now(timezone.utc).isoformat()
            encoded_record = _encode_json(record)
            asset_count, storage_bytes = _storage_usage(root)
            existing_size = path.stat().st_size
            quota_message = _quota_message(
                asset_count,
                storage_bytes,
                added_assets=0,
                added_bytes=max(0, len(encoded_record) - existing_size),
            )
            if quota_message:
                flash(quota_message, "error")
                return redirect(url_for("ai_studio.index"))
            _write_json_bytes(path, encoded_record)
            db = get_db()
            db.execute(
                """
                UPDATE ai_video_assets
                SET status = 'approved', approved_at = ?
                WHERE asset_id = ?
                """,
                (record["approved_at"], _safe_asset_id(asset_id)),
            )
            db.commit()
    except StorageBusyError:
        flash("Studio storage is busy. Please retry in a moment.", "error")
        return redirect(url_for("ai_studio.index"))
    except OSError:
        current_app.logger.error("AI Studio approval state could not be saved.")
        abort(503, description="The local AI Studio storage could not save this change.")
    flash("Video approved. It remains private to administrators.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/lesson", methods=["POST"])
@admin_required
def save_lesson(asset_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    asset_id = _safe_asset_id(asset_id)
    title = request.form.get("lesson_title", "").strip()
    description = request.form.get("description", "").strip()
    summary = request.form.get("summary", "").strip()
    objectives = [
        item.strip()
        for item in request.form.get("objectives", "").splitlines()
        if item.strip()
    ]
    subject = request.form.get("subject", "").strip()
    category = request.form.get("category", "").strip()
    learning_path = request.form.get("learning_path", "").strip()
    if (
        not title or len(title) > 120 or len(description) > 2000
        or len(summary) > 2000 or len(subject) > 100 or len(category) > 100
        or len(learning_path) > 120 or len(objectives) > 20
        or any(len(item) > 300 for item in objectives)
    ):
        flash("Review the lesson fields and keep each within its length limit.", "error")
        return redirect(url_for("ai_studio.index"))
    db = get_db()
    asset = db.execute(
        "SELECT status FROM ai_video_assets WHERE asset_id = ?", (asset_id,)
    ).fetchone()
    if asset is None:
        abort(404)
    if asset["status"] == "published":
        flash("Unpublish the lesson before editing its details.", "error")
        return redirect(url_for("ai_studio.index"))
    lesson_id = uuid.uuid4().hex
    db.execute(
        """
        INSERT INTO ai_lessons (
            lesson_id, asset_id, title, description, summary, objectives,
            subject, category, learning_path, status, updated_at
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?
        )
        ON CONFLICT(asset_id) DO UPDATE SET
            title = excluded.title,
            description = excluded.description,
            summary = excluded.summary,
            objectives = excluded.objectives,
            subject = excluded.subject,
            category = excluded.category,
            learning_path = excluded.learning_path,
            updated_at = excluded.updated_at
        """,
        (
            lesson_id,
            asset_id,
            title,
            description,
            summary,
            json.dumps(objectives),
            subject,
            category,
            learning_path,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    db.commit()
    flash("Lesson details saved as a draft.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/quiz", methods=["POST"])
@admin_required
def save_quiz(asset_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    asset_id = _safe_asset_id(asset_id)
    raw_questions = request.form.get("questions", "")
    try:
        questions = json.loads(raw_questions)
    except json.JSONDecodeError:
        questions = None
    if not isinstance(questions, list) or not 1 <= len(questions) <= 20:
        flash("Provide 1–20 valid quiz questions in JSON format.", "error")
        return redirect(url_for("ai_studio.index"))
    for question in questions:
        if (
            not isinstance(question, dict)
            or not isinstance(question.get("question"), str)
            or not question["question"].strip()
            or len(question["question"]) > 500
            or not isinstance(question.get("options"), list)
            or not 2 <= len(question["options"]) <= 6
            or any(not isinstance(option, str) or not option.strip() or len(option) > 300
                   for option in question["options"])
            or isinstance(question.get("answer"), bool)
            or not isinstance(question.get("answer"), int)
            or not 0 <= question["answer"] < len(question["options"])
            or not isinstance(question.get("explanation", ""), str)
            or len(question.get("explanation", "")) > 1000
        ):
            flash("One or more quiz questions are invalid.", "error")
            return redirect(url_for("ai_studio.index"))
    db = get_db()
    lesson = db.execute(
        "SELECT lesson_id, status FROM ai_lessons WHERE asset_id = ?", (asset_id,)
    ).fetchone()
    if lesson is None:
        flash("Save the lesson details before adding a quiz.", "error")
        return redirect(url_for("ai_studio.index"))
    if lesson["status"] == "published":
        flash("Unpublish the lesson before editing its quiz.", "error")
        return redirect(url_for("ai_studio.index"))
    db.execute("DELETE FROM ai_quiz_questions WHERE lesson_id = ?", (lesson["lesson_id"],))
    for order, question in enumerate(questions):
        db.execute(
            """
            INSERT INTO ai_quiz_questions (
                question_id, lesson_id, question, options_json,
                answer_index, explanation, sort_order
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                lesson["lesson_id"],
                question["question"].strip(),
                json.dumps(question["options"]),
                question["answer"],
                question.get("explanation", "").strip(),
                order,
            ),
        )
    db.commit()
    flash("Quiz saved.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/publish", methods=["POST"])
@admin_required
def publish_lesson(asset_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    asset_id = _safe_asset_id(asset_id)
    db = get_db()
    lesson = db.execute(
        """
        SELECT l.lesson_id, l.status, a.status AS asset_status
        FROM ai_lessons l
        JOIN ai_video_assets a ON a.asset_id = l.asset_id
        WHERE l.asset_id = ?
        """,
        (asset_id,),
    ).fetchone()
    if lesson is None:
        abort(404)
    if lesson["asset_status"] != "approved":
        flash("Approve the video before publishing its lesson.", "error")
        return redirect(url_for("ai_studio.index"))
    question_count = db.execute(
        "SELECT COUNT(*) AS count FROM ai_quiz_questions WHERE lesson_id = ?",
        (lesson["lesson_id"],),
    ).fetchone()["count"]
    if not question_count:
        flash("Add at least one quiz question before publishing.", "error")
        return redirect(url_for("ai_studio.index"))
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "UPDATE ai_lessons SET status = 'published', updated_at = ? WHERE lesson_id = ?",
        (now, lesson["lesson_id"]),
    )
    db.execute(
        "UPDATE ai_video_assets SET status = 'published', published_at = ? WHERE asset_id = ?",
        (now, asset_id),
    )
    db.commit()
    flash("Lesson published to AI Learning.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/draft", methods=["POST"])
@admin_required
def return_to_draft(asset_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    asset_id = _safe_asset_id(asset_id)
    db = get_db()
    result = db.execute(
        """
        UPDATE ai_video_assets
        SET status = CASE WHEN approved_at IS NULL THEN 'draft' ELSE 'approved' END,
            published_at = NULL
        WHERE asset_id = ?
        """,
        (asset_id,),
    )
    if result.rowcount != 1:
        abort(404)
    db.execute(
        "UPDATE ai_lessons SET status = 'draft', updated_at = ? WHERE asset_id = ?",
        (datetime.now(timezone.utc).isoformat(), asset_id),
    )
    db.commit()
    flash("Lesson unpublished; it is no longer visible to students.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/delete", methods=["POST"])
@admin_required
def delete_video(asset_id):
    if not _storage_enabled():
        abort(503, description="AI Studio storage is unavailable.")
    asset_id = _safe_asset_id(asset_id)
    db = get_db()

    try:
        asset = db.execute(
            "SELECT storage_key FROM ai_video_assets WHERE asset_id = ?",
            (asset_id,),
        ).fetchone()
        metadata_path = _metadata_path(asset_id)
        metadata = None

        if asset is None:
            if _r2_enabled() or not metadata_path.is_file():
                abort(404)
            metadata = _read_metadata(metadata_path)
            if metadata.get("asset_id") != asset_id:
                abort(404)
            storage_name = metadata.get("storage_name", "")
        else:
            storage_name = asset["storage_key"]

        expected_names = {f"{asset_id}.mp4", f"{asset_id}.webm"}
        if _r2_enabled():
            match = _R2_OBJECT_KEY_PATTERN.fullmatch(storage_name)
            if match is None or match.group("asset_id") != asset_id:
                abort(404)
        elif storage_name not in expected_names:
            abort(404)

        if asset is not None:
            db.execute(
                "UPDATE ai_video_assets SET status = 'draft', published_at = NULL "
                "WHERE asset_id = ?",
                (asset_id,),
            )
            db.execute(
                "UPDATE ai_lessons SET status = 'draft', updated_at = ? "
                "WHERE asset_id = ?",
                (datetime.now(timezone.utc).isoformat(), asset_id),
            )
            db.commit()
        elif metadata is not None and metadata.get("status") != "draft":
            metadata["status"] = "draft"
            _write_json_bytes(metadata_path, _encode_json(metadata))

        if _r2_enabled():
            _r2_storage().delete(storage_name)
        else:
            media_path = _studio_root() / storage_name
            media_path.unlink(missing_ok=True)
            metadata_path.unlink(missing_ok=True)

        if asset is not None:
            db.execute(
                """
                DELETE FROM ai_learning_progress
                WHERE lesson_id IN (
                    SELECT lesson_id FROM ai_lessons WHERE asset_id = ?
                )
                """,
                (asset_id,),
            )
            db.execute(
                """
                DELETE FROM ai_quiz_questions
                WHERE lesson_id IN (
                    SELECT lesson_id FROM ai_lessons WHERE asset_id = ?
                )
                """,
                (asset_id,),
            )
            db.execute("DELETE FROM ai_lessons WHERE asset_id = ?", (asset_id,))
            db.execute("DELETE FROM ai_video_assets WHERE asset_id = ?", (asset_id,))
            db.commit()
    except R2StorageError:
        db.rollback()
        current_app.logger.error("AI Studio private video deletion failed.")
        abort(503, description="Private video deletion is incomplete; retry after storage recovers.")
    except DatabaseError:
        db.rollback()
        current_app.logger.error("AI Studio video records could not be deleted.")
        abort(503, description="Video deletion is incomplete; retry after the database recovers.")
    except OSError:
        db.rollback()
        current_app.logger.error("AI Studio local video deletion failed.")
        abort(503, description="Local video deletion is incomplete; retry after storage recovers.")

    flash("Video, lesson, quiz, and associated progress were deleted.", "success")
    return redirect(url_for("ai_studio.index"))


@ai_studio_bp.route("/videos/<asset_id>/media")
@admin_required
def preview_video(asset_id):
    if not _storage_enabled():
        abort(404)
    if _r2_enabled():
        asset = get_db().execute(
            "SELECT storage_key FROM ai_video_assets WHERE asset_id = ?",
            (_safe_asset_id(asset_id),),
        ).fetchone()
        if asset is None:
            abort(404)
        try:
            playback_url = _r2_storage().signed_playback_url(asset["storage_key"])
        except R2StorageError:
            current_app.logger.error("AI Studio private preview URL could not be created.")
            abort(503, description="Private video preview is temporarily unavailable.")
        return redirect(playback_url, code=302)
    asset = get_db().execute(
        "SELECT storage_key, mime_type FROM ai_video_assets WHERE asset_id = ?",
        (_safe_asset_id(asset_id),),
    ).fetchone()
    if asset is not None:
        storage_name = asset["storage_key"]
        if storage_name not in {f"{asset_id}.mp4", f"{asset_id}.webm"}:
            abort(404)
        media_path = _studio_root() / storage_name
        if not media_path.is_file():
            abort(404)
        return send_file(
            media_path,
            mimetype=asset["mime_type"],
            conditional=True,
        )
    path = _metadata_path(asset_id)
    if not path.is_file():
        abort(404)
    record = _read_metadata(path)
    storage_name = record.get("storage_name", "")
    if storage_name not in {f"{asset_id}.mp4", f"{asset_id}.webm"}:
        abort(404)
    media_path = _studio_root() / storage_name
    if not media_path.is_file():
        abort(404)
    return send_file(
        media_path,
        mimetype=record.get("mime_type", "application/octet-stream"),
        conditional=True,
    )
