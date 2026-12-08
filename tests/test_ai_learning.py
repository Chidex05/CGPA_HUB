from io import BytesIO
import html
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from flask import Flask, render_template

import admin
from ai_learning import ai_learning_bp
from ai_schema import missing_ai_schema_tables
from ai_studio import ai_studio_bp
from ai_studio_storage import R2Storage, R2StorageError
from ai_lesson_drafting import AIProviderUnavailable, get_ai_content_provider
from student_routes import student_bp


PROJECT_ROOT = Path(admin.__file__).resolve().parent
ADMIN_CSRF = "ai-learning-admin-csrf"
STUDENT_CSRF = "ai-learning-student-csrf"


def apply_ai_test_migration(app):
    migration = (
        PROJECT_ROOT / "migrations" / "versions" / "20261203_ai_learning.sql"
    ).read_text(encoding="utf-8")
    with app.app_context():
        db = admin.get_db()
        db.execute("PRAGMA foreign_keys = ON")
        db.connection.executescript(migration)


class AILearningTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(prefix="cgpa-hub-ai-learning-test-")
        self.addCleanup(self.directory.cleanup)
        self.app = Flask(
            "ai-learning-test",
            template_folder=str(PROJECT_ROOT / "templates"),
            static_folder=str(PROJECT_ROOT / "static"),
            instance_path=self.directory.name,
        )
        self.app.config.update(
            TESTING=True,
            DATABASE_URL="",
            SECRET_KEY="ai-learning-test-secret",
            AI_STUDIO_STORAGE_BACKEND="local",
        )
        self.app.register_blueprint(admin.admin_bp)
        self.app.register_blueprint(student_bp)
        self.app.register_blueprint(ai_studio_bp)
        self.app.register_blueprint(ai_learning_bp)
        self.app.add_url_rule("/", endpoint="home", view_func=lambda: "")
        self.app.add_url_rule("/gpa", endpoint="gpa", view_func=lambda: "")
        self.app.add_url_rule("/cgpa", endpoint="cgpa", view_func=lambda: "")
        self.app.add_url_rule(
            "/grade-predictor", endpoint="grade_predictor", view_func=lambda: ""
        )
        self.app.add_url_rule("/blog", endpoint="blog", view_func=lambda: "")
        self.app.add_url_rule(
            "/dashboard",
            endpoint="dashboard",
            view_func=lambda: render_template("dashboard.html"),
        )
        self.app.teardown_appcontext(admin.close_db)
        with patch.dict(
            os.environ,
            {"DATABASE_URL": "", "SECRET_KEY": "ai-learning-test-secret"},
        ):
            admin.initialize_database(self.app)
        apply_ai_test_migration(self.app)
        with self.app.app_context():
            db = admin.get_db()
            db.execute(
                """
                INSERT INTO students (full_name, email, password_hash, is_verified)
                VALUES ('Student One', 'one@example.com', 'unused-test-hash', 1)
                """
            )
            db.execute(
                """
                INSERT INTO students (full_name, email, password_hash, is_verified)
                VALUES ('Student Two', 'two@example.com', 'unused-test-hash', 1)
                """
            )
            db.commit()
            self.student_one, self.student_two = [
                row["id"]
                for row in db.execute("SELECT id FROM students ORDER BY id").fetchall()
            ]
        self.admin_client = self.app.test_client()
        self.student_client = self.app.test_client()
        self._authenticate_admin()
        self._authenticate_student(self.student_client, self.student_one)

    def _authenticate_admin(self):
        with self.admin_client.session_transaction() as session:
            session["admin_id"] = 1
            session["admin_username"] = "learning-admin"
            session["_admin_csrf"] = ADMIN_CSRF

    def _authenticate_student(self, client, student_id):
        with client.session_transaction() as session:
            session["student_id"] = student_id
            session["student_email"] = f"student-{student_id}@example.com"
            session["_student_csrf"] = STUDENT_CSRF

    def _create_published_lesson(self):
        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
        ):
            response = self.admin_client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": ADMIN_CSRF,
                    "video": (BytesIO(mp4), "lesson.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 302)
        import re

        match = re.search(
            rb"/ai-studio/videos/([0-9a-f]{32})/media",
            self.admin_client.get("/ai-studio").data,
        )
        self.assertIsNotNone(match)
        asset_id = match.group(1).decode("ascii")
        common = {"csrf_token": ADMIN_CSRF}
        self.admin_client.post(
            f"/ai-studio/videos/{asset_id}/approve", data=common
        )
        self.admin_client.post(
            f"/ai-studio/videos/{asset_id}/lesson",
            data={
                **common,
                "lesson_title": "Weighted averages",
                "description": "How to calculate a weighted average.",
                "summary": "Multiply each grade by its units.",
                "objectives": "Explain a weighted average\nCalculate CGPA",
                "subject": "Mathematics",
                "category": "CGPA",
                "learning_path": "Academic foundations",
            },
        )
        self.admin_client.post(
            f"/ai-studio/videos/{asset_id}/quiz",
            data={
                **common,
                "questions": json.dumps(
                    [
                        {
                            "question": "What is weighted?",
                            "options": ["Grade by units", "Only the grade"],
                            "answer": 0,
                            "explanation": "Units determine weight.",
                        }
                    ]
                ),
            },
        )
        response = self.admin_client.post(
            f"/ai-studio/videos/{asset_id}/publish", data=common
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            lesson = admin.get_db().execute(
                "SELECT lesson_id FROM ai_lessons WHERE asset_id = ?", (asset_id,)
            ).fetchone()
        return asset_id, lesson["lesson_id"]

    def test_student_login_boundary_and_only_published_lessons_are_visible(self):
        self.assertEqual(self.app.test_client().get("/ai-learning").status_code, 302)
        self.assertEqual(self.admin_client.get("/ai-learning").status_code, 302)
        self.assertEqual(self.student_client.get("/ai-learning").status_code, 200)
        self.assertEqual(self.student_client.get("/ai-studio").status_code, 302)

        mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"
        with (
            patch("ai_studio._find_ffprobe", return_value="ffprobe-test"),
            patch("ai_studio._inspect_video", return_value=True),
        ):
            self.admin_client.post(
                "/ai-studio/upload",
                data={
                    "csrf_token": ADMIN_CSRF,
                    "video": (BytesIO(mp4), "unpublished.mp4", "video/mp4"),
                },
                content_type="multipart/form-data",
            )
        page = self.admin_client.get("/ai-studio").data
        self.assertIn(b"unpublished", page)
        self.assertEqual(self.student_client.get("/ai-learning").status_code, 200)
        student_page = self.student_client.get("/ai-learning").data
        self.assertNotIn(b"unpublished", student_page)
        self.assertIn(b"Lessons are on their way", student_page)

    def test_starting_lesson_tracks_only_the_authenticated_student(self):
        _asset_id, lesson_id = self._create_published_lesson()

        response = self.student_client.post(
            f"/ai-learning/lessons/{lesson_id}/start",
            data={"csrf_token": STUDENT_CSRF},
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(lesson_id, response.headers["Location"])
        with self.app.app_context():
            rows = admin.get_db().execute(
                """
                SELECT student_id, completed_at, quiz_score
                FROM ai_learning_progress WHERE lesson_id = ?
                """,
                (lesson_id,),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["student_id"], self.student_one)
        self.assertIsNone(rows[0]["completed_at"])
        self.assertIsNone(rows[0]["quiz_score"])
        dashboard = self.student_client.get("/ai-learning")
        self.assertIn(b"In progress", dashboard.data)
        self.assertIn(b"1</strong> in progress", dashboard.data)

        with self.app.app_context():
            db = admin.get_db()
            db.execute(
                """
                UPDATE ai_learning_progress
                SET completed_at = 'done', quiz_score = 1
                WHERE student_id = ? AND lesson_id = ?
                """,
                (self.student_one, lesson_id),
            )
            db.commit()
        self.student_client.post(
            f"/ai-learning/lessons/{lesson_id}/start",
            data={"csrf_token": STUDENT_CSRF},
        )
        with self.app.app_context():
            completed = admin.get_db().execute(
                """
                SELECT completed_at, quiz_score FROM ai_learning_progress
                WHERE student_id = ? AND lesson_id = ?
                """,
                (self.student_one, lesson_id),
            ).fetchone()
        self.assertEqual(completed["completed_at"], "done")
        self.assertEqual(completed["quiz_score"], 1)

        second_student = self.app.test_client()
        self._authenticate_student(second_student, self.student_two)
        self.assertNotIn(b"In progress", second_student.get("/ai-learning").data)

    def test_missing_learning_tables_render_friendly_unavailable_page(self):
        with self.app.app_context():
            db = admin.get_db()
            db.execute("DROP TABLE ai_lessons")
            db.commit()

        response = self.student_client.get("/ai-learning")

        self.assertEqual(response.status_code, 503)
        self.assertIn(b"AI Learning is getting ready", response.data)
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

    def test_application_database_initialization_does_not_create_ai_tables(self):
        isolated_instance = Path(self.directory.name) / "schema-not-applied"
        app = Flask("schema-not-applied", instance_path=str(isolated_instance))
        app.config.update(DATABASE_URL="")
        with patch.dict(os.environ, {"DATABASE_URL": ""}):
            admin.initialize_database(app)
        with app.app_context():
            self.assertEqual(
                set(missing_ai_schema_tables()),
                {
                    "ai_script_drafts",
                    "ai_video_assets",
                    "ai_lessons",
                    "ai_quiz_questions",
                    "ai_learning_progress",
                },
            )
            admin.close_db()

    def test_student_dashboard_prominently_links_to_learning_hub(self):
        response = self.student_client.get("/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"AI Learning", response.data)
        self.assertIn(b"Explore AI Learning", response.data)
        self.assertIn(b'href="/ai-learning"', response.data)

    def test_learning_hub_shows_featured_lessons_categories_and_filters(self):
        self._create_published_lesson()

        response = self.student_client.get("/ai-learning")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Featured lessons", response.data)
        self.assertIn(b"All lessons", response.data)
        self.assertIn(b"data-lesson-search", response.data)
        self.assertIn(b"data-subject-filter", response.data)
        self.assertIn(b"data-path-filter", response.data)
        self.assertIn(b"Mathematics", response.data)
        self.assertIn(b"Academic foundations", response.data)
        self.assertIn(b"Start lesson", response.data)

    def test_quiz_completion_is_owned_by_authenticated_student(self):
        _asset_id, lesson_id = self._create_published_lesson()
        page = self.student_client.get("/ai-learning")
        self.assertIn(b"Weighted averages", page.data)
        detail = self.student_client.get(f"/ai-learning/lessons/{lesson_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"Explain a weighted average", detail.data)
        self.assertIn(b"Submit quiz and mark complete", detail.data)

        response = self.student_client.post(
            f"/ai-learning/lessons/{lesson_id}/quiz",
            data={"csrf_token": STUDENT_CSRF, "answers": "[0]"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            rows = admin.get_db().execute(
                "SELECT student_id, quiz_score FROM ai_learning_progress"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["student_id"], self.student_one)
        self.assertEqual(rows[0]["quiz_score"], 1)

        second_student = self.app.test_client()
        self._authenticate_student(second_student, self.student_two)
        self.assertEqual(second_student.get(f"/ai-learning/lessons/{lesson_id}").status_code, 200)
        with self.app.app_context():
            count = admin.get_db().execute(
                "SELECT COUNT(*) AS count FROM ai_learning_progress WHERE student_id = ?",
                (self.student_two,),
            ).fetchone()["count"]
        self.assertEqual(count, 0)

    def test_quiz_requires_csrf_valid_published_lesson_and_complete_answers(self):
        _asset_id, lesson_id = self._create_published_lesson()
        response = self.student_client.post(
            f"/ai-learning/lessons/{lesson_id}/quiz",
            data={"answers": "[0]"},
        )
        self.assertEqual(response.status_code, 400)
        response = self.student_client.post(
            f"/ai-learning/lessons/{lesson_id}/start"
        )
        self.assertEqual(response.status_code, 400)
        response = self.student_client.post(
            f"/ai-learning/lessons/{lesson_id}/quiz",
            data={"csrf_token": STUDENT_CSRF, "answers": "[]"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.student_client.get("/ai-learning/lessons/" + "f" * 32).status_code,
            404,
        )

    def test_student_can_play_a_published_local_video(self):
        _asset_id, lesson_id = self._create_published_lesson()

        response = self.student_client.get(
            f"/ai-learning/lessons/{lesson_id}/video"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype.startswith("video/"))
        self.assertEqual(
            response.data,
            b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00",
        )

    def test_published_student_playback_uses_a_short_lived_signed_redirect(self):
        _asset_id, lesson_id = self._create_published_lesson()
        self.app.config["AI_STUDIO_STORAGE_BACKEND"] = "r2"
        storage = Mock()
        storage.signed_playback_url.return_value = "https://r2.example/signed-playback"
        with patch("ai_learning.R2Storage", return_value=storage):
            response = self.student_client.get(
                f"/ai-learning/lessons/{lesson_id}/video"
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "https://r2.example/signed-playback")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        storage.signed_playback_url.assert_called_once()

    def test_admin_can_reopen_and_edit_existing_quiz_answers(self):
        asset_id, _lesson_id = self._create_published_lesson()
        self.admin_client.post(
            f"/ai-studio/videos/{asset_id}/draft",
            data={"csrf_token": ADMIN_CSRF},
        )
        page = html.unescape(self.admin_client.get("/ai-studio").data.decode("utf-8"))
        self.assertIn("What is weighted?", page)
        self.assertIn("Grade by units", page)
        self.assertIn('"answer": 0', page)
        self.admin_client.post(
            f"/ai-studio/videos/{asset_id}/quiz",
            data={
                "csrf_token": ADMIN_CSRF,
                "questions": json.dumps(
                    [
                        {
                            "question": "Updated question",
                            "options": ["New correct", "New incorrect"],
                            "answer": 1,
                            "explanation": "Updated explanation",
                        }
                    ]
                ),
            },
        )
        updated_page = html.unescape(
            self.admin_client.get("/ai-studio").data.decode("utf-8")
        )
        self.assertIn("Updated question", updated_page)
        self.assertIn('"answer": 1', updated_page)

    def test_r2_storage_uses_private_bucket_and_short_lived_presigned_access(self):
        client = Mock()
        client.generate_presigned_url.return_value = "https://private.example/signed"
        with patch.dict(
            os.environ,
            {
                "CLOUDFLARE_R2_ACCOUNT_ID": "abc123",
                "CLOUDFLARE_R2_ACCESS_KEY_ID": "access",
                "CLOUDFLARE_R2_SECRET_ACCESS_KEY": "secret",
                "CLOUDFLARE_R2_BUCKET": "private-videos",
            },
        ):
            storage = R2Storage(client=client)
            source = Path(self.directory.name) / "upload.mp4"
            source.write_bytes(b"validated media")
            object_key = f"ai-studio/{'a' * 32}.mp4"
            storage.put_file(source, object_key, "video/mp4")
            url = storage.signed_playback_url(object_key)
            storage.delete(object_key)
        self.assertEqual(url, "https://private.example/signed")
        client.put_object.assert_called_once()
        self.assertEqual(client.put_object.call_args.kwargs["Bucket"], "private-videos")
        client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "private-videos", "Key": object_key},
            ExpiresIn=300,
        )
        client.delete_object.assert_called_once_with(
            Bucket="private-videos", Key=object_key
        )
        with self.assertRaises(ValueError):
            storage.signed_playback_url(object_key, expires_in=3600)
        with self.assertRaises(ValueError):
            storage.delete("ai-studio/../../unrelated.mp4")

    def test_r2_missing_configuration_invalid_identity_and_storage_denial_fail_safely(self):
        names = (
            "CLOUDFLARE_R2_ACCOUNT_ID",
            "CLOUDFLARE_R2_ACCESS_KEY_ID",
            "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
            "CLOUDFLARE_R2_BUCKET",
        )
        with patch.dict(os.environ, {name: "" for name in names}):
            with self.assertRaisesRegex(R2StorageError, "not configured"):
                R2Storage()
        with patch.dict(
            os.environ,
            {
                "CLOUDFLARE_R2_ACCOUNT_ID": "invalid-account-id",
                "CLOUDFLARE_R2_ACCESS_KEY_ID": "access",
                "CLOUDFLARE_R2_SECRET_ACCESS_KEY": "secret",
                "CLOUDFLARE_R2_BUCKET": "private-videos",
            },
        ):
            with self.assertRaisesRegex(R2StorageError, "identifier is invalid"):
                R2Storage()

        class AccessDenied(Exception):
            pass

        client = Mock()
        client.put_object.side_effect = AccessDenied("sensitive provider detail")
        with patch.dict(
            os.environ,
            {
                "CLOUDFLARE_R2_ACCOUNT_ID": "abc123",
                "CLOUDFLARE_R2_ACCESS_KEY_ID": "access",
                "CLOUDFLARE_R2_SECRET_ACCESS_KEY": "secret",
                "CLOUDFLARE_R2_BUCKET": "private-videos",
            },
        ):
            storage = R2Storage(client=client)
            storage._storage_errors = (AccessDenied,)
            source = Path(self.directory.name) / "denied.mp4"
            source.write_bytes(b"validated media")
            with self.assertRaises(R2StorageError) as raised:
                storage.put_file(source, f"ai-studio/{'d' * 32}.mp4", "video/mp4")
        self.assertNotIn("sensitive provider detail", str(raised.exception))

    def test_additive_migration_applies_to_an_existing_student_table(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("CREATE TABLE students (id INTEGER PRIMARY KEY)")
        migration = (
            PROJECT_ROOT / "migrations" / "versions" / "20261203_ai_learning.sql"
        ).read_text(encoding="utf-8")
        connection.executescript(migration)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        self.assertTrue(
            {
                "ai_script_drafts",
                "ai_video_assets",
                "ai_lessons",
                "ai_quiz_questions",
                "ai_learning_progress",
            }.issubset(tables)
        )
        index_names = {
            row[1]
            for row in connection.execute("PRAGMA index_list(ai_learning_progress)")
        }
        self.assertIn("ai_learning_progress_lesson", index_names)
        connection.execute("INSERT INTO students (id) VALUES (1)")
        connection.execute(
            """
            INSERT INTO ai_video_assets (
                asset_id, storage_key, title, original_name, mime_type,
                size_bytes, status, created_at
            ) VALUES ('a', 'local.mp4', 'Lesson', 'lesson.mp4',
                      'video/mp4', 100, 'published', 'now')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_lessons (lesson_id, asset_id, title, status, updated_at)
            VALUES ('l', 'a', 'Lesson', 'published', 'now')
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO ai_quiz_questions (
                    question_id, lesson_id, question, options_json, answer_index
                ) VALUES ('q', 'l', 'Question', '[]', -1)
                """
            )
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO ai_learning_progress (
                    student_id, lesson_id, quiz_score, updated_at
                ) VALUES (1, 'l', -1, 'now')
                """
            )
        connection.execute(
            """
            INSERT INTO ai_learning_progress (student_id, lesson_id, updated_at)
            VALUES (1, 'l', 'now')
            """
        )
        connection.execute("DELETE FROM students WHERE id = 1")
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM ai_learning_progress").fetchone()[0],
            0,
        )

    def test_ai_provider_capabilities_fail_clearly_without_configuration(self):
        provider = get_ai_content_provider()
        objectives = ["Calculate a weighted average"]
        with self.assertRaisesRegex(AIProviderUnavailable, "no provider is configured"):
            provider.draft_script(
                subject="Mathematics",
                topic="Weighted averages",
                learning_objectives=objectives,
            )
        with self.assertRaises(AIProviderUnavailable):
            provider.draft_lesson(
                subject="Mathematics",
                topic="Weighted averages",
                learning_objectives=objectives,
            )
        with self.assertRaises(AIProviderUnavailable):
            provider.generate_quiz(
                subject="Mathematics",
                topic="Weighted averages",
                learning_objectives=objectives,
            )
        with self.assertRaises(AIProviderUnavailable):
            provider.generate_video(script="A manually written script.")


if __name__ == "__main__":
    unittest.main()
