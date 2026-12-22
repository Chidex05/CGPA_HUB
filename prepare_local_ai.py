import json
import os
import re
import sqlite3
from pathlib import Path


_ASSET_ID = re.compile(r"^[0-9a-f]{32}$")
_ALLOWED_MEDIA = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
_AI_TABLES = {
    "ai_script_drafts",
    "ai_video_assets",
    "ai_lessons",
    "ai_quiz_questions",
    "ai_learning_progress",
}
_AI_COLUMNS = {
    "ai_script_drafts": {"script_id", "title", "script", "updated_at"},
    "ai_video_assets": {
        "asset_id",
        "storage_key",
        "title",
        "original_name",
        "mime_type",
        "size_bytes",
        "status",
        "created_at",
        "approved_at",
        "published_at",
    },
    "ai_lessons": {
        "lesson_id",
        "asset_id",
        "title",
        "description",
        "summary",
        "objectives",
        "subject",
        "category",
        "learning_path",
        "status",
        "updated_at",
    },
    "ai_quiz_questions": {
        "question_id",
        "lesson_id",
        "question",
        "options_json",
        "answer_index",
        "explanation",
        "sort_order",
    },
    "ai_learning_progress": {
        "student_id",
        "lesson_id",
        "completed_at",
        "quiz_score",
        "updated_at",
    },
}


def _read_legacy_videos(studio_path):
    records = []
    for metadata_path in sorted(studio_path.glob("video-*.json")):
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(
                "A local video metadata file is unreadable; no migration was applied."
            ) from error
        if not isinstance(metadata, dict):
            raise RuntimeError(
                "A local video metadata file is invalid; no migration was applied."
            )

        asset_id = metadata.get("asset_id")
        storage_key = metadata.get("storage_name")
        title = metadata.get("title")
        original_name = metadata.get("original_name")
        mime_type = metadata.get("mime_type")
        size_bytes = metadata.get("size_bytes")
        status = metadata.get("status")
        created_at = metadata.get("created_at")
        approved_at = metadata.get("approved_at")
        published_at = metadata.get("published_at")
        extension = Path(storage_key).suffix.lower() if isinstance(storage_key, str) else ""

        if (
            not isinstance(asset_id, str)
            or not _ASSET_ID.fullmatch(asset_id)
            or metadata_path.name != f"video-{asset_id}.json"
            or not isinstance(storage_key, str)
            or storage_key != f"{asset_id}{extension}"
            or extension not in _ALLOWED_MEDIA
            or mime_type != _ALLOWED_MEDIA[extension]
            or not isinstance(title, str)
            or not isinstance(original_name, str)
            or not isinstance(size_bytes, int)
            or isinstance(size_bytes, bool)
            or size_bytes < 1
            or status not in {"draft", "approved", "published"}
            or not isinstance(created_at, str)
            or (approved_at is not None and not isinstance(approved_at, str))
            or (published_at is not None and not isinstance(published_at, str))
        ):
            raise RuntimeError(
                "A local video metadata file failed validation; no migration was applied."
            )

        media_path = studio_path / storage_key
        if (
            media_path.is_symlink()
            or not media_path.is_file()
            or media_path.stat().st_size != size_bytes
        ):
            raise RuntimeError(
                "A local video file is missing or its size differs from metadata; "
                "no migration was applied."
            )
        records.append(
            (
                asset_id,
                storage_key,
                title,
                original_name,
                mime_type,
                size_bytes,
                status,
                created_at,
                approved_at,
                published_at,
            )
        )
    return records


def prepare_local_ai_studio(root, *, database_url="", allow_sqlite=False):
    """Apply the AI migration and reconnect validated legacy local video records."""
    root = Path(root).resolve()
    database_path = root / "instance" / "cgpa_hub.sqlite3"
    studio_path = root / "instance" / "ai_studio"
    migration_path = root / "migrations" / "versions" / "20261203_ai_learning.sql"

    if database_url.strip():
        raise RuntimeError(
            "Refusing to run local SQLite setup while DATABASE_URL is configured."
        )
    if not allow_sqlite:
        raise RuntimeError(
            "Set CGPA_HUB_ALLOW_SQLITE=true to explicitly opt in to local SQLite."
        )
    if not database_path.is_file():
        raise RuntimeError(
            "The local SQLite database does not exist. Start the app once with "
            "run_local_ai.ps1, then retry."
        )
    if not migration_path.is_file():
        raise RuntimeError("The existing AI Learning migration could not be found.")

    legacy_videos = _read_legacy_videos(studio_path)
    migration = migration_path.read_text(encoding="utf-8")
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        student_columns = {
            row["name"]: row
            for row in connection.execute("PRAGMA table_info(students)")
        }
        student_id = student_columns.get("id")
        if (
            student_id is None
            or student_id["type"].upper() != "INTEGER"
            or student_id["pk"] != 1
        ):
            raise RuntimeError(
                "The local students.id column is missing or is not INTEGER; "
                "the AI migration was not applied."
            )

        connection.executescript(migration)
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not _AI_TABLES.issubset(tables):
            raise RuntimeError("The AI migration did not create all required tables.")
        for table, expected_columns in _AI_COLUMNS.items():
            actual_columns = {
                row["name"]
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
            if not expected_columns.issubset(actual_columns):
                raise RuntimeError(
                    f"The local {table} table is incompatible with the migration."
                )

        imported = 0
        preserved = 0
        with connection:
            for record in legacy_videos:
                (
                    asset_id,
                    storage_key,
                    title,
                    original_name,
                    mime_type,
                    size_bytes,
                    status,
                    created_at,
                    approved_at,
                    published_at,
                ) = record
                existing = connection.execute(
                    """
                    SELECT asset_id, storage_key, title, original_name, mime_type,
                           size_bytes, status, created_at, approved_at, published_at
                    FROM ai_video_assets
                    WHERE asset_id = ?
                    """,
                    (asset_id,),
                ).fetchone()
                if existing is not None:
                    if tuple(existing) != record:
                        raise RuntimeError(
                            "A database video record conflicts with its local file; "
                            "existing data was not overwritten."
                        )
                    preserved += 1
                    continue
                key_owner = connection.execute(
                    "SELECT asset_id FROM ai_video_assets WHERE storage_key = ?",
                    (storage_key,),
                ).fetchone()
                if key_owner is not None:
                    raise RuntimeError(
                        "A local video storage key belongs to another database "
                        "record; existing data was not overwritten."
                    )
                connection.execute(
                    """
                    INSERT INTO ai_video_assets (
                        asset_id, storage_key, title, original_name, mime_type,
                        size_bytes, status, created_at, approved_at, published_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    record,
                )
                imported += 1
            foreign_key_errors = connection.execute(
                "PRAGMA foreign_key_check"
            ).fetchall()
            if foreign_key_errors:
                raise RuntimeError(
                    "The local database has foreign-key violations; video records "
                    "were not committed."
                )
    finally:
        connection.close()

    return imported, preserved, len(legacy_videos)


def main():
    try:
        imported, preserved, video_count = prepare_local_ai_studio(
            Path(__file__).parent,
            database_url=os.environ.get("DATABASE_URL", ""),
            allow_sqlite=os.environ.get("CGPA_HUB_ALLOW_SQLITE", "").lower()
            in {"1", "true", "yes"},
        )
    except (OSError, RuntimeError, sqlite3.Error) as error:
        raise SystemExit(f"Local AI setup stopped safely: {error}") from error
    print("Local AI schema is ready (five tables); the existing migration was applied.")
    print(
        f"Validated {video_count} existing local video record(s): "
        f"{imported} imported, {preserved} already present."
    )
    print("Existing scripts, metadata, and media files were not modified.")


if __name__ == "__main__":
    main()
