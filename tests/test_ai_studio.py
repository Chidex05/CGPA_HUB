from io import BytesIO
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from subprocess import CompletedProcess, TimeoutExpired
from threading import Barrier
import unittest
from unittest.mock import patch

from flask import Flask

import admin
from ai_learning import ai_learning_bp
from student_routes import student_bp
from ai_studio import (
    DEFAULT_MAX_ASSETS,
    DEFAULT_MAX_STORAGE_BYTES,
    ai_studio_bp,
    resolve_storage_backend,
)
from ai_studio_storage import R2StorageError


PROJECT_ROOT = Path(admin.__file__).resolve().parent
CSRF_TOKEN = "ai-studio-test-csrf-token"


def apply_ai_test_migration(app):
    migration = (
        PROJECT_ROOT / "migrations" / "versions" / "20261203_ai_learning.sql"
    ).read_text(encoding="utf-8")
    with app.app_context():
        db = admin.get_db()
        db.execute("PRAGMA foreign_keys = ON")
        db.connection.executescript(migration)


class AIStudioTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(prefix="cgpa-hub-ai-studio-test-")
        self.addCleanup(self.directory.cleanup)
        self.app = Flask(
            "ai-studio-test",
            template_folder=str(PROJECT_ROOT / "templates"),
            static_folder=str(PROJECT_ROOT / "static"),
            instance_path=self.directory.name,
        )
        self.app.config.update(
            TESTING=True,
            DATABASE_URL="",
            SECRET_KEY="ai-studio-test-secret",
            AI_STUDIO_STORAGE_BACKEND="local",
            AI_STUDIO_MAX_ASSETS=DEFAULT_MAX_ASSETS,
            AI_STUDIO_MAX_STORAGE_BYTES=DEFAULT_MAX_STORAGE_BYTES,
        )
        self.app.register_blueprint(admin.admin_bp)
        self.app.register_blueprint(student_bp)
        self.app.register_blueprint(ai_studio_bp)
        self.app.register_blueprint(ai_learning_bp)
        self.app.add_url_rule("/", endpoint="home", view_func=lambda: "")
        self.app.add_url_rule("/dashboard", endpoint="dashboard", view_func=lambda: "")
        self.app.teardown_appcontext(admin.close_db)
        with patch.dict(
            os.environ,
            {"DATABASE_URL": "", "SECRET_KEY": "ai-studio-test-secret"},
        ):
            admin.initialize_database(self.app)
        apply_ai_test_migration(self.app)
        self.client = self.app.test_client()

    def authenticate(self, client=None):
        client = client or self.client
        with client.session_transaction() as current_session:
            current_session["admin_id"] = 1
            current_session["admin_username"] = "studio-admin"
            current_session["_admin_csrf"] = CSRF_TOKEN
        return client

    def test_studio_and_history_require_admin_session(self):
        asset_id = "a" * 32
        for path in (
            "/ai-studio",
            "/ai-studio/history",
            f"/ai-studio/videos/{asset_id}/media",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/admin/login", response.headers["Location"])

        for path in (
            "/ai-studio/scripts",
            "/ai-studio/upload",
            f"/ai-studio/videos/{asset_id}/approve",
            f"/ai-studio/videos/{asset_id}/delete",
            f"/ai-studio/scripts/{asset_id}/delete",
        ):
            with self.subTest(path=path):
                response = self.client.post(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/admin/login", response.headers["Location"])

    def test_studio_renders_generation_disabled_and_uses_scoped_green_styles(self):
        self.authenticate()
        response = self.client.get("/ai-studio")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Script editor", response.data)
        self.assertIn(b"EDUCATIONAL VIDEO LIBRARY", response.data)
        self.assertIn(b"Generation history", response.data)
        self.assertIn(b"AI generation is not enabled", response.data)
        self.assertIn(b"ai-studio.css", response.data)
        self.assertNotIn(b"/ai-learning", response.data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_studio_renders_when_storage_is_disabled_and_legacy_files_exist(self):
        self.authenticate()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "disabled"
        root = Path(self.directory.name) / "ai_studio"
        root.mkdir()
        with self.app.app_context():
            db = admin.get_db()
            db.execute("DROP TABLE ai_learning_progress")
            db.execute("DROP TABLE ai_quiz_questions")
            db.execute("DROP TABLE ai_lessons")
            db.execute("DROP TABLE ai_video_assets")
            db.execute("DROP TABLE ai_script_drafts")
            db.commit()

        response = self.client.get("/ai-studio")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Private video storage is disabled", response.data)
        self.assertIn(b"Video library", response.data)

    def test_studio_shows_friendly_unavailable_page_when_ai_schema_is_missing(self):
        self.authenticate()
        with self.app.app_context():
            db = admin.get_db()
            db.execute("DROP TABLE ai_lessons")
            db.commit()

        response = self.client.get("/ai-studio")

        self.assertEqual(response.status_code, 503)
        self.assertIn(b"AI Video Studio is getting ready", response.data)
        self.assertNotIn(b"ai_lessons", response.data)
        self.assertNotIn(b"Internal Server Error", response.data)
        with self.app.app_context():
            self.assertIsNone(
                admin.get_db()
                .execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='ai_lessons'"
                )
                .fetchone()
            )

    def test_state_changes_require_csrf_token(self):
        self.authenticate()
        asset_id = "a" * 32
        for path in (
            "/ai-studio/scripts",
            "/ai-studio/upload",
            f"/ai-studio/videos/{asset_id}/approve",
        ):
            with self.subTest(path=path):
                response = self.client.post(path)
                self.assertEqual(response.status_code, 400)

    def test_empty_and_overlong_scripts_are_rejected(self):
        self.authenticate()
        for form in (
            {"title": "", "script": ""},
            {"title": "Valid title", "script": "x" * 20001},
            {"title": "x" * 121, "script": "Valid script"},
        ):
            with self.subTest(title_length=len(form["title"]), script_length=len(form["script"])):
                response = self.client.post(
                    "/ai-studio/scripts",
                    data={"csrf_token": CSRF_TOKEN, **form},
                    follow_redirects=True,
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"Enter a script", response.data)
        root = Path(self.directory.name) / "ai_studio"
        self.assertFalse(root.exists())

    def test_storage_backend_requires_explicit_development_or_test_mode(self):
        self.assertEqual(resolve_storage_backend("", ""), "disabled")
        self.assertEqual(
            resolve_storage_backend("local", "production"),
            "disabled",
        )
        self.assertEqual(
            resolve_storage_backend("local", "development"),
            "local",
        )
        self.assertEqual(
            resolve_storage_backend("local", "", testing=True),
            "local",
        )
        self.assertEqual(
            resolve_storage_backend(
                "local",
                "development",
                vercel=True,
                testing=True,
            ),
            "disabled",
        )
        r2_environment = {
            "CLOUDFLARE_R2_ACCOUNT_ID": "abc123",
            "CLOUDFLARE_R2_ACCESS_KEY_ID": "access",
            "CLOUDFLARE_R2_SECRET_ACCESS_KEY": "secret",
            "CLOUDFLARE_R2_BUCKET": "private-videos",
        }
        with patch.dict(os.environ, r2_environment):
            self.assertEqual(resolve_storage_backend("r2", "production"), "r2")
            self.assertEqual(
                resolve_storage_backend("r2", "production", vercel=True),
                "r2",
            )
        with patch.dict(os.environ, {key: "" for key in r2_environment}):
            self.assertEqual(resolve_storage_backend("r2", "development"), "disabled")

    def test_scripts_are_saved_locally_with_learning_schema(self):
        self.authenticate()
        response = self.client.post(
            "/ai-studio/scripts",
            data={
                "csrf_token": CSRF_TOKEN,
                "title": "CGPA basics",
                "script": "A weighted average.",
            },
        )

        self.assertEqual(response.status_code, 302)
        page = self.client.get("/ai-studio")
        self.assertIn(b"CGPA basics", page.data)
        self.assertIn(b"A weighted average.", page.data)
        with self.app.app_context():
            tables = {
                row["name"]
                for row in admin.get_db().execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        self.assertIn("ai_video_assets", tables)
        self.assertIn("ai_lessons", tables)

    def test_script_draft_can_be_edited_by_an_admin(self):
        self.authenticate()
        response = self.client.post(
            "/ai-studio/scripts",
            data={
                "csrf_token": CSRF_TOKEN,
                "title": "Original title",
                "script": "Original script.",
            },
        )
        self.assertEqual(response.status_code, 302)
        path = next((Path(self.directory.name) / "ai_studio").glob("script-*.json"))
        with path.open(encoding="utf-8") as file:
            script_id = json.load(file)["script_id"]
        response = self.client.post(
            f"/ai-studio/scripts/{script_id}",
            data={
                "csrf_token": CSRF_TOKEN,
                "title": "Updated title",
                "script": "Updated script.",
            },
        )
        self.assertEqual(response.status_code, 302)
        page = self.client.get("/ai-studio")
        self.assertIn(b"Updated title", page.data)
        self.assertIn(b"Updated script.", page.data)
        self.assertNotIn(b"Original script.", page.data)

    def test_admin_can_delete_script_draft_and_csrf_is_required(self):
        self.authenticate()
        response = self.client.post(
            "/ai-studio/scripts",
            data={
                "csrf_token": CSRF_TOKEN,
                "title": "Script to delete",
                "script": "A local draft.",
            },
        )
        self.assertEqual(response.status_code, 302)
        path = next((Path(self.directory.name) / "ai_studio").glob("script-*.json"))
        with path.open(encoding="utf-8") as file:
            script_id = json.load(file)["script_id"]

        rejected = self.client.post(f"/ai-studio/scripts/{script_id}/delete")
        self.assertEqual(rejected.status_code, 400)
        self.assertTrue(path.is_file())

        deleted = self.client.post(
            f"/ai-studio/scripts/{script_id}/delete",
            data={"csrf_token": CSRF_TOKEN},
            follow_redirects=True,
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertIn(b"Script draft deleted.", deleted.data)
        self.assertFalse(path.exists())

    def test_r2_script_draft_deletion_removes_only_matching_database_record(self):
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "r2"
        self.authenticate()
        with self.app.app_context():
            db = admin.get_db()
            db.execute(
                "INSERT INTO ai_script_drafts (script_id, title, script, updated_at) "
                "VALUES (?, ?, ?, ?)",
                ("b" * 32, "R2 draft", "Content", "now"),
            )
            db.commit()

        response = self.client.post(
            f"/ai-studio/scripts/{'b' * 32}/delete",
            data={"csrf_token": CSRF_TOKEN},
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(
                admin.get_db()
                .execute(
                    "SELECT script_id FROM ai_script_drafts WHERE script_id = ?",
                    ("b" * 32,),
                )
                .fetchone()
            )

    def test_video_upload_checks_signature_and_declared_type(self):
        self.authenticate()
        fake_video = b"this is not an mp4"
        with patch("ai_studio._find_ffprobe", return_value="ffprobe-test"):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(fake_video), "fake.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        page = self.client.get("/ai-studio")
        self.assertIn(b"file contents do not match", page.data)
        self.assertEqual(list((Path(self.directory.name) / "ai_studio").glob("*.mp4")), [])

    def test_video_upload_rejects_unsupported_extensions(self):
        self.authenticate()
        with patch("ai_studio._find_ffprobe", return_value="ffprobe-test"):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(b"not media"), "clip.avi", "video/x-msvideo"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Choose an MP4 or WebM video", response.data)
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(list(root.glob("*.avi")) if root.exists() else [], [])

    def test_video_upload_rejects_mismatched_declared_media_type(self):
        self.authenticate()
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with patch("ai_studio._find_ffprobe", return_value="ffprobe-test"):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/webm"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        page = self.client.get("/ai-studio")
        self.assertIn(b"declared media type does not match", page.data)
        self.assertEqual(list((Path(self.directory.name) / "ai_studio").glob("*.mp4")), [])

    def test_video_upload_rejects_files_over_the_size_limit(self):
        self.authenticate()
        oversized_video = bytearray(25 * 1024 * 1024 + 1)
        oversized_video[4:8] = b"ftyp"
        with patch("ai_studio._find_ffprobe", return_value="ffprobe-test"):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(oversized_video), "large.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        page = self.client.get("/ai-studio")
        self.assertIn(b"25 MiB or smaller", page.data)
        self.assertEqual(list((Path(self.directory.name) / "ai_studio").glob("*.mp4")), [])

    def test_video_upload_is_private_until_approved_and_remains_admin_only(self):
        self.authenticate()
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
        ):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        page = self.client.get("/ai-studio")
        self.assertIn(b"lesson", page.data)
        self.assertIn(b"Draft", page.data)
        asset_match = re.search(
            rb"/ai-studio/videos/([0-9a-f]{32})/media",
            page.data,
        )
        self.assertIsNotNone(asset_match)
        asset_id = asset_match.group(1).decode("ascii")

        media = self.client.get(f"/ai-studio/videos/{asset_id}/media")
        self.assertEqual(media.status_code, 200)
        self.assertEqual(media.data, mp4)
        self.assertEqual(media.headers["X-Content-Type-Options"], "nosniff")
        media.close()

        response = self.client.post(
            f"/ai-studio/videos/{asset_id}/approve",
            data={"csrf_token": CSRF_TOKEN},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(b"Approved", self.client.get("/ai-studio").data)

        anonymous = self.app.test_client()
        self.assertEqual(
            anonymous.get(f"/ai-studio/videos/{asset_id}/media").status_code,
            302,
        )

    def test_r2_upload_stores_only_to_private_backend_and_records_metadata(self):
        self.authenticate()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "r2"
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        storage = type(
            "FakeR2Storage",
            (),
            {
                "put_file": lambda self, path, key, content_type: setattr(
                    self, "uploaded", (Path(path).read_bytes(), key, content_type)
                ),
                "delete": lambda self, key: None,
            },
        )()
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
            patch("ai_studio.R2Storage", return_value=storage),
        ):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "r2-lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 302)
        payload, object_key, content_type = storage.uploaded
        self.assertEqual(payload, mp4)
        self.assertTrue(object_key.startswith("ai-studio/"))
        self.assertEqual(content_type, "video/mp4")
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(list(root.glob("*.mp4")), [])
        with self.app.app_context():
            row = admin.get_db().execute(
                "SELECT storage_key, status FROM ai_video_assets"
            ).fetchone()
        self.assertEqual(row["storage_key"], object_key)
        self.assertEqual(row["status"], "draft")
        self.assertIn(
            b"uploaded as a private draft to private Cloudflare R2 storage",
            self.client.get("/ai-studio").data,
        )

    def test_video_deletion_requires_admin_and_csrf_and_removes_local_files(self):
        self.authenticate()
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
        ):
            self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "delete-me.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )
        page = self.client.get("/ai-studio").data
        match = re.search(rb"/ai-studio/videos/([0-9a-f]{32})/media", page)
        self.assertIsNotNone(match)
        asset_id = match.group(1).decode("ascii")
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(len(list(root.glob("*.mp4"))), 1)

        self.assertEqual(
            self.client.post(f"/ai-studio/videos/{asset_id}/delete").status_code,
            400,
        )
        response = self.client.post(
            f"/ai-studio/videos/{asset_id}/delete",
            data={"csrf_token": CSRF_TOKEN},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(root.glob("*.mp4")), [])
        self.assertEqual(list(root.glob(f"video-{asset_id}.json")), [])
        with self.app.app_context():
            remaining = admin.get_db().execute(
                "SELECT COUNT(*) AS count FROM ai_video_assets WHERE asset_id = ?",
                (asset_id,),
            ).fetchone()["count"]
        self.assertEqual(remaining, 0)

    def test_r2_deletion_rejects_a_foreign_object_key_before_calling_storage(self):
        self.authenticate()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "r2"
        asset_id = "a" * 32
        with self.app.app_context():
            db = admin.get_db()
            db.execute(
                """
                INSERT INTO ai_video_assets (
                    asset_id, storage_key, title, original_name,
                    mime_type, size_bytes, status, created_at
                ) VALUES (?, ?, 'Lesson', 'lesson.mp4', 'video/mp4', 100, 'published', 'now')
                """,
                (asset_id, f"ai-studio/{'b' * 32}.mp4"),
            )
            db.commit()
        storage = type(
            "FakeR2Storage",
            (),
            {"delete": lambda _self, _key: self.fail("Foreign key reached storage")},
        )()
        with patch("ai_studio.R2Storage", return_value=storage):
            response = self.client.post(
                f"/ai-studio/videos/{asset_id}/delete",
                data={"csrf_token": CSRF_TOKEN},
            )
        self.assertEqual(response.status_code, 404)
        with self.app.app_context():
            row = admin.get_db().execute(
                "SELECT status FROM ai_video_assets WHERE asset_id = ?",
                (asset_id,),
            ).fetchone()
        self.assertEqual(row["status"], "published")

    def test_r2_video_deletion_keeps_lesson_unpublished_when_storage_fails(self):
        self.authenticate()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "r2"
        asset_id = "c" * 32
        object_key = f"ai-studio/{asset_id}.webm"
        with self.app.app_context():
            db = admin.get_db()
            db.execute(
                """
                INSERT INTO ai_video_assets (
                    asset_id, storage_key, title, original_name,
                    mime_type, size_bytes, status, created_at, published_at
                ) VALUES (?, ?, 'Lesson', 'lesson.webm', 'video/webm', 100,
                          'published', 'now', 'now')
                """,
                (asset_id, object_key),
            )
            db.commit()
        storage = type(
            "FailingR2Storage",
            (),
            {"delete": lambda _self, _key: (_ for _ in ()).throw(R2StorageError())},
        )()
        with patch("ai_studio.R2Storage", return_value=storage):
            response = self.client.post(
                f"/ai-studio/videos/{asset_id}/delete",
                data={"csrf_token": CSRF_TOKEN},
            )
        self.assertEqual(response.status_code, 503)
        with self.app.app_context():
            row = admin.get_db().execute(
                "SELECT status, published_at FROM ai_video_assets WHERE asset_id = ?",
                (asset_id,),
            ).fetchone()
        self.assertEqual(row["status"], "draft")
        self.assertIsNone(row["published_at"])

    def test_r2_upload_failure_returns_service_unavailable_without_local_fallback(self):
        self.authenticate()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "r2"
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
            patch("ai_studio.R2Storage", side_effect=R2StorageError("unavailable")),
        ):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "r2-unavailable.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 503)
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(list(root.glob("*.mp4")) if root.exists() else [], [])
        with self.app.app_context():
            count = admin.get_db().execute(
                "SELECT COUNT(*) AS count FROM ai_video_assets"
            ).fetchone()["count"]
        self.assertEqual(count, 0)

    def test_history_has_no_placeholder_generation_records_and_learning_requires_student_login(self):
        self.authenticate()
        history = self.client.get("/ai-studio/history")

        self.assertEqual(history.status_code, 200)
        self.assertIn(b"No AI video provider is connected", history.data)
        self.assertIn(b"No generation jobs or placeholder history records", history.data)
        learning = self.client.get("/ai-learning")
        self.assertEqual(learning.status_code, 302)
        self.assertIn("/student/login", learning.headers["Location"])

    def test_upload_and_scripts_are_disabled_when_storage_backend_is_disabled(self):
        self.authenticate()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "disabled"

        page = self.client.get("/ai-studio")
        self.assertIn(b"Private video storage is disabled", page.data)
        response = self.client.post(
            "/ai-studio/upload",
            data={
                "csrf_token": CSRF_TOKEN,
                "video": (BytesIO(b""), "lesson.mp4", "video/mp4"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 503)

    def test_video_upload_requires_ffprobe(self):
        self.authenticate()
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with patch("ai_studio._find_ffprobe", return_value=None):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ffprobe is not configured", response.data)
        self.assertFalse((Path(self.directory.name) / "ai_studio").exists())

    def test_video_upload_rejects_malformed_media_even_with_matching_signature(self):
        self.authenticate()
        malformed_video = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=False),
        ):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(malformed_video), "malformed.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"could not be safely validated", response.data)
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(list(root.glob("*.mp4")), [])

    def test_media_probe_requires_matching_container_and_video_stream(self):
        from ai_studio import _inspect_video

        path = Path(self.directory.name) / "probe.mp4"
        valid_result = CompletedProcess(
            args=["ffprobe"],
            returncode=0,
            stdout=json.dumps(
                {
                    "format": {"format_name": "mov,mp4,m4a"},
                    "streams": [{"codec_type": "video", "codec_name": "h264"}],
                }
            ),
            stderr="",
        )
        with patch("ai_studio.subprocess.run", return_value=valid_result) as probe:
            self.assertTrue(_inspect_video("ffprobe-test", path, ".mp4"))
        probe_args = probe.call_args.args[0]
        self.assertIn("-protocol_whitelist", probe_args)
        self.assertNotIn("-show_format", probe_args)

        no_video_result = CompletedProcess(
            args=["ffprobe"],
            returncode=0,
            stdout=json.dumps(
                {
                    "format": {"format_name": "mov,mp4,m4a"},
                    "streams": [],
                }
            ),
            stderr="",
        )
        with patch("ai_studio.subprocess.run", return_value=no_video_result):
            self.assertFalse(_inspect_video("ffprobe-test", path, ".mp4"))

        wrong_container_result = CompletedProcess(
            args=["ffprobe"],
            returncode=0,
            stdout=json.dumps(
                {
                    "format": {"format_name": "matroska,webm"},
                    "streams": [{"codec_type": "video", "codec_name": "vp9"}],
                }
            ),
            stderr="",
        )
        with patch("ai_studio.subprocess.run", return_value=wrong_container_result):
            self.assertFalse(_inspect_video("ffprobe-test", path, ".mp4"))

        failed_process = CompletedProcess(
            args=["ffprobe"],
            returncode=1,
            stdout="",
            stderr="",
        )
        with patch("ai_studio.subprocess.run", return_value=failed_process):
            self.assertFalse(_inspect_video("ffprobe-test", path, ".mp4"))

    def test_ffprobe_inspects_valid_mp4_and_webm_containers(self):
        from ai_studio import _inspect_video

        path = Path(self.directory.name) / "probe-video"
        for extension, format_name, codec in (
            (".mp4", "mov,mp4,m4a", "h264"),
            (".webm", "matroska,webm", "vp9"),
        ):
            result = CompletedProcess(
                args=["ffprobe-test"],
                returncode=0,
                stdout=json.dumps(
                    {
                        "format": {"format_name": format_name},
                        "streams": [{"codec_type": "video", "codec_name": codec}],
                    }
                ),
                stderr="",
            )
            with self.subTest(extension=extension), patch(
                "ai_studio.subprocess.run", return_value=result
            ) as probe:
                self.assertTrue(_inspect_video("ffprobe-test", path, extension))
                self.assertEqual(probe.call_args.args[0][0], "ffprobe-test")
                self.assertIn("v:0", probe.call_args.args[0])

    def test_ffprobe_launch_failure_and_timeout_fail_safely(self):
        from ai_studio import _inspect_video

        path = Path(self.directory.name) / "probe-video"
        for failure in (OSError("cannot launch"), TimeoutExpired("ffprobe", 15)):
            with (
                self.subTest(error=type(failure).__name__),
                patch("ai_studio.subprocess.run", side_effect=failure),
                self.app.app_context(),
            ):
                self.assertFalse(_inspect_video("ffprobe-test", path, ".mp4"))

    def test_valid_mp4_and_webm_uploads_are_saved_after_inspection(self):
        self.authenticate()
        videos = (
            (".mp4", b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00", "video/mp4"),
            (".webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 8, "video/webm"),
        )
        for extension, payload, mime_type in videos:
            with (
                self.subTest(extension=extension),
                patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
                patch("ai_studio._inspect_video", return_value=True) as inspect_video,
            ):
                response = self.client.post(
                    "/ai-studio/upload",
                    data={
                        "csrf_token": CSRF_TOKEN,
                        "video": (BytesIO(payload), f"valid{extension}", mime_type),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 302)
                inspect_video.assert_called_once()
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(len(list(root.glob("*.mp4"))), 1)
        self.assertEqual(len(list(root.glob("*.webm"))), 1)

    def test_upload_rejects_when_asset_or_storage_quota_would_be_exceeded(self):
        self.authenticate()
        self.app.config["AI_STUDIO_MAX_ASSETS"] = 1
        self.app.config["AI_STUDIO_MAX_STORAGE_BYTES"] = 10
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with patch("ai_studio._find_ffprobe", return_value="ffprobe-test"):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Studio storage limit reached", response.data)
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(list(root.glob("*.mp4")), [])

    def test_asset_quota_counts_saved_scripts(self):
        self.authenticate()
        self.app.config["AI_STUDIO_MAX_ASSETS"] = 1
        first = self.client.post(
            "/ai-studio/scripts",
            data={
                "csrf_token": CSRF_TOKEN,
                "title": "First script",
                "script": "A concise explanation.",
            },
        )
        self.assertEqual(first.status_code, 302)

        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with patch("ai_studio._find_ffprobe", return_value="ffprobe-test"):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Studio asset limit reached", response.data)
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(list(root.glob("*.mp4")), [])
        self.assertEqual(len(list(root.glob("script-*.json"))), 1)

    def test_video_request_size_limit_returns_clear_message(self):
        self.authenticate()
        payload = b"x" * (128 * 1024 + 512)
        with (
            patch("ai_studio.MAX_VIDEO_BYTES", 256),
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
        ):
            response = self.client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(payload), "large.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Upload request is too large", response.data)

    def test_script_request_size_limit_returns_clear_message(self):
        self.authenticate()
        with patch("ai_studio.MAX_SCRIPT_REQUEST_BYTES", 128):
            response = self.client.post(
                "/ai-studio/scripts",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "title": "Large script",
                    "script": "x" * 256,
                },
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Script request is too large", response.data)

    def test_concurrent_uploads_cannot_exceed_asset_quota(self):
        self.app.config["AI_STUDIO_MAX_ASSETS"] = 1
        barrier = Barrier(2)
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"

        def upload():
            client = self.authenticate(self.app.test_client())
            barrier.wait(timeout=5)
            return client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": CSRF_TOKEN,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )

        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            responses = list(executor.map(lambda _index: upload(), range(2)))

        self.assertTrue(all(response.status_code == 302 for response in responses))
        root = Path(self.directory.name) / "ai_studio"
        self.assertEqual(len(list(root.glob("*.mp4"))), 1)
        self.assertEqual(len(list(root.glob("video-*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
