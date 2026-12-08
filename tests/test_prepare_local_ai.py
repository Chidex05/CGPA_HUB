import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from prepare_local_ai import prepare_local_ai_studio


class PrepareLocalAITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="cgpa-hub-local-ai-setup-"
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "instance" / "ai_studio").mkdir(parents=True)
        (self.root / "migrations" / "versions").mkdir(parents=True)
        migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "versions"
            / "20261203_ai_learning.sql"
        )
        (self.root / "migrations" / "versions" / migration.name).write_bytes(
            migration.read_bytes()
        )
        connection = sqlite3.connect(
            self.root / "instance" / "cgpa_hub.sqlite3"
        )
        connection.execute("CREATE TABLE students (id INTEGER PRIMARY KEY)")
        connection.commit()
        connection.close()

    def _add_video(self):
        asset_id = "a" * 32
        storage_name = f"{asset_id}.mp4"
        payload = b"existing private video bytes"
        studio = self.root / "instance" / "ai_studio"
        media_path = studio / storage_name
        media_path.write_bytes(payload)
        metadata_path = studio / f"video-{asset_id}.json"
        metadata = {
            "asset_id": asset_id,
            "storage_name": storage_name,
            "title": "Local test",
            "original_name": "lesson.mp4",
            "mime_type": "video/mp4",
            "size_bytes": len(payload),
            "status": "approved",
            "created_at": "2026-01-01T00:00:00+00:00",
            "approved_at": "2026-01-01T00:00:00+00:00",
            "published_at": None,
        }
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        script_path = studio / "script-existing.json"
        script_path.write_text('{"script":"preserve"}', encoding="utf-8")
        return asset_id, media_path, metadata_path, script_path, payload

    def test_setup_imports_existing_video_without_modifying_local_files(self):
        asset_id, media, metadata, script, payload = self._add_video()
        original_metadata = metadata.read_bytes()
        original_script = script.read_bytes()

        result = prepare_local_ai_studio(
            self.root, database_url="", allow_sqlite=True
        )
        repeated_result = prepare_local_ai_studio(
            self.root, database_url="", allow_sqlite=True
        )

        self.assertEqual(result, (1, 0, 1))
        self.assertEqual(repeated_result, (0, 1, 1))
        self.assertEqual(media.read_bytes(), payload)
        self.assertEqual(metadata.read_bytes(), original_metadata)
        self.assertEqual(script.read_bytes(), original_script)
        connection = sqlite3.connect(
            self.root / "instance" / "cgpa_hub.sqlite3"
        )
        try:
            row = connection.execute(
                "SELECT status, storage_key, approved_at FROM ai_video_assets "
                "WHERE asset_id = ?",
                (asset_id,),
            ).fetchone()
            self.assertEqual(
                row,
                ("approved", f"{asset_id}.mp4", "2026-01-01T00:00:00+00:00"),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM ai_video_assets"
                ).fetchone()[0],
                1,
            )
        finally:
            connection.close()

    def test_setup_refuses_conflicting_existing_asset_without_overwriting(self):
        asset_id, _, _, _, _ = self._add_video()
        connection = sqlite3.connect(
            self.root / "instance" / "cgpa_hub.sqlite3"
        )
        try:
            migration = (
                self.root
                / "migrations"
                / "versions"
                / "20261203_ai_learning.sql"
            ).read_text(encoding="utf-8")
            connection.executescript(migration)
            connection.execute(
                """
                INSERT INTO ai_video_assets (
                    asset_id, storage_key, title, original_name, mime_type,
                    size_bytes, status, created_at, approved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    asset_id,
                    f"{asset_id}.mp4",
                    "Local test",
                    "lesson.mp4",
                    "video/mp4",
                    len(b"existing private video bytes"),
                    "draft",
                    "2026-01-01T00:00:00+00:00",
                    None,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "conflicts"):
            prepare_local_ai_studio(
                self.root, database_url="", allow_sqlite=True
            )
        connection = sqlite3.connect(
            self.root / "instance" / "cgpa_hub.sqlite3"
        )
        try:
            status = connection.execute(
                "SELECT status FROM ai_video_assets WHERE asset_id = ?",
                (asset_id,),
            ).fetchone()[0]
            self.assertEqual(status, "draft")
        finally:
            connection.close()

    def test_setup_refuses_database_url_before_touching_database(self):
        with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
            prepare_local_ai_studio(
                self.root,
                database_url="postgresql://not-used",
                allow_sqlite=True,
            )
        connection = sqlite3.connect(
            self.root / "instance" / "cgpa_hub.sqlite3"
        )
        try:
            self.assertIsNone(
                connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'ai_lessons'"
                ).fetchone()
            )
        finally:
            connection.close()

    def test_setup_requires_explicit_sqlite_opt_in(self):
        with self.assertRaisesRegex(RuntimeError, "explicitly opt in"):
            prepare_local_ai_studio(self.root, database_url="", allow_sqlite=False)

    def test_invalid_or_missing_media_prevents_schema_changes(self):
        _, media, _, _, _ = self._add_video()
        media.unlink()

        with self.assertRaisesRegex(RuntimeError, "no migration was applied"):
            prepare_local_ai_studio(
                self.root, database_url="", allow_sqlite=True
            )

        connection = sqlite3.connect(
            self.root / "instance" / "cgpa_hub.sqlite3"
        )
        try:
            self.assertIsNone(
                connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'ai_lessons'"
                ).fetchone()
            )
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
