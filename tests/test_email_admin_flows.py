import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask
from werkzeug.security import generate_password_hash

import admin
import student_auth
import student_routes
from student_auth import EmailDeliveryError


class EmailDeliveryTests(unittest.TestCase):
    def test_missing_brevo_settings_are_reported_without_sending(self):
        with patch.dict(
            os.environ,
            {"BREVO_API_KEY": "", "EMAIL_FROM": ""},
        ), patch.object(student_auth.requests, "post") as post:
            with self.assertRaisesRegex(
                RuntimeError,
                "BREVO_API_KEY, EMAIL_FROM",
            ):
                student_auth.send_verification_email("student@example.test", "123456")

        post.assert_not_called()

    def test_verification_email_uses_configured_brevo_sender(self):
        with patch.dict(
            os.environ,
            {
                "BREVO_API_KEY": "test-api-key",
                "EMAIL_FROM": "verified@example.test",
            },
        ), patch.object(student_auth.requests, "post") as post:
            post.return_value.raise_for_status.return_value = None
            self.assertTrue(
                student_auth.send_verification_email(
                    "student@example.test",
                    "123456",
                )
            )

        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(kwargs["headers"]["api-key"], "test-api-key")
        self.assertEqual(
            kwargs["json"]["sender"]["email"],
            "verified@example.test",
        )

    def test_brevo_network_failure_raises_safe_email_error(self):
        with patch.dict(
            os.environ,
            {
                "BREVO_API_KEY": "test-api-key",
                "EMAIL_FROM": "verified@example.test",
            },
        ), patch.object(
            student_auth.requests,
            "post",
            side_effect=student_auth.requests.ConnectionError(
                "offline with private-api-key"
            ),
        ):
            with self.assertRaises(EmailDeliveryError) as raised:
                student_auth.send_verification_email(
                    "student@example.test",
                    "123456",
                )

        self.assertIn("temporarily unavailable", str(raised.exception))
        self.assertNotIn("private-api-key", str(raised.exception))

    def test_failed_registration_delivery_keeps_student_unverified(self):
        project_root = Path(admin.__file__).resolve().parent
        with TemporaryDirectory() as directory:
            app = Flask(
                "student-email-delivery-test",
                template_folder=str(project_root / "templates"),
                instance_path=directory,
            )
            app.config.update(
                TESTING=True,
                DATABASE_URL="",
                SECRET_KEY="student-email-test-secret",
                ADMIN_DATABASE=os.path.join(directory, "cgpa_hub.sqlite3"),
            )
            app.register_blueprint(student_routes.student_bp)
            app.teardown_appcontext(admin.close_db)
            admin.initialize_database(app)

            client = app.test_client()
            client.get("/student/register")
            with client.session_transaction() as current_session:
                csrf_token = current_session["_student_csrf"]

            with patch(
                "student_routes.send_verification_email",
                side_effect=EmailDeliveryError(
                    "Email delivery is temporarily unavailable."
                ),
            ):
                response = client.post(
                    "/student/register",
                    data={
                        "csrf_token": csrf_token,
                        "full_name": "Test Student",
                        "email": "student@example.test",
                        "password": "student-password",
                        "confirm_password": "student-password",
                    },
                )

            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.headers["Location"].endswith("/student/verify"))
            with app.app_context():
                database = admin.get_db()
                student = database.execute(
                    "SELECT id, is_verified FROM students WHERE email = ?",
                    ("student@example.test",),
                ).fetchone()
                verification = database.execute(
                    "SELECT code_hash FROM email_verification WHERE student_id = ?",
                    (student["id"],),
                ).fetchone()

            self.assertEqual(student["is_verified"], 0)
            self.assertIsNotNone(verification)
            self.assertEqual(len(verification["code_hash"]), 64)


class AdminDashboardTests(unittest.TestCase):
    def test_admin_can_publish_newsletter(self):
        project_root = Path(admin.__file__).resolve().parent
        with TemporaryDirectory() as directory:
            app = Flask(
                "admin-newsletter-publish-test",
                template_folder=str(project_root / "templates"),
                static_folder=str(project_root / "static"),
                instance_path=directory,
            )
            app.config.update(
                TESTING=True,
                DATABASE_URL="",
                SECRET_KEY="newsletter-publish-test-secret",
                ADMIN_DATABASE=os.path.join(directory, "cgpa_hub.sqlite3"),
            )
            app.register_blueprint(admin.admin_bp)
            app.add_url_rule("/", endpoint="home", view_func=lambda: "")
            app.add_url_rule(
                "/blog/<slug>",
                endpoint="blog_article",
                view_func=lambda slug: "",
            )
            app.teardown_appcontext(admin.close_db)

            with patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "",
                    "SECRET_KEY": "newsletter-publish-test-secret",
                },
            ):
                admin.initialize_database(app)
                with app.app_context():
                    database = admin.get_db()
                    database.execute(
                        "INSERT INTO admins (username, password_hash) VALUES (?, ?)",
                        (
                            "newsletter-admin",
                            generate_password_hash("newsletter-admin-password"),
                        ),
                    )
                    database.execute(
                        """
                        INSERT INTO newsletter_subscribers (email, unsubscribe_token)
                        VALUES (?, ?)
                        """,
                        ("subscriber@example.test", "test-unsubscribe-token"),
                    )
                    database.execute(
                        """
                        INSERT INTO newsletters (title, subject, content)
                        VALUES (?, ?, ?)
                        """,
                        ("Weekly update", "CGPA Hub weekly update", "Hello subscribers"),
                    )
                    database.commit()
                    newsletter_id = database.execute(
                        "SELECT id FROM newsletters"
                    ).fetchone()["id"]

                client = app.test_client()
                client.get("/admin/login")
                with client.session_transaction() as current_session:
                    csrf_token = current_session["_admin_csrf"]
                login_response = client.post(
                    "/admin/login",
                    data={
                        "csrf_token": csrf_token,
                        "username": "newsletter-admin",
                        "password": "newsletter-admin-password",
                    },
                )
                self.assertEqual(login_response.status_code, 302)

                client.get("/admin/newsletters")
                with client.session_transaction() as current_session:
                    csrf_token = current_session["_admin_csrf"]

                with patch("admin.send_newsletter_email") as send_email:
                    response = client.post(
                        f"/admin/newsletters/{newsletter_id}/publish",
                        data={"csrf_token": csrf_token},
                    )

                self.assertEqual(response.status_code, 302)
                send_email.assert_called_once()
                with app.app_context():
                    database = admin.get_db()
                    newsletter = database.execute(
                        "SELECT status, published_at FROM newsletters WHERE id = ?",
                        (newsletter_id,),
                    ).fetchone()

            self.assertEqual(newsletter["status"], "published")
            self.assertIsNotNone(newsletter["published_at"])

    def test_existing_admin_can_access_dashboard_and_all_management_pages(self):
        project_root = Path(admin.__file__).resolve().parent
        with TemporaryDirectory() as directory:
            app = Flask(
                "admin-dashboard-test",
                template_folder=str(project_root / "templates"),
                static_folder=str(project_root / "static"),
                instance_path=directory,
            )
            app.config.update(
                TESTING=True,
                DATABASE_URL="",
                SECRET_KEY="admin-dashboard-test-secret",
                ADMIN_DATABASE=os.path.join(directory, "cgpa_hub.sqlite3"),
            )
            app.register_blueprint(admin.admin_bp)
            app.add_url_rule("/", endpoint="home", view_func=lambda: "")
            app.add_url_rule(
                "/blog/<slug>",
                endpoint="blog_article",
                view_func=lambda slug: "",
            )
            app.teardown_appcontext(admin.close_db)

            with patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "",
                    "SECRET_KEY": "admin-dashboard-test-secret",
                },
            ):
                admin.initialize_database(app)
                existing_hash = generate_password_hash("existing-admin-password")
                with app.app_context():
                    database = admin.get_db()
                    database.execute(
                        "INSERT INTO admins (username, password_hash) VALUES (?, ?)",
                        ("existing-admin", existing_hash),
                    )
                    database.commit()

                client = app.test_client()
                login_page = client.get("/admin/login")
                self.assertEqual(login_page.status_code, 200)
                self.assertIn(b"Admin sign in", login_page.data)
                self.assertEqual(client.get("/admin/").status_code, 302)
                self.assertEqual(client.get("/admin").status_code, 308)

                with client.session_transaction() as current_session:
                    csrf_token = current_session["_admin_csrf"]
                login_response = client.post(
                    "/admin/login",
                    data={
                        "csrf_token": csrf_token,
                        "username": "existing-admin",
                        "password": "existing-admin-password",
                    },
                )
                self.assertEqual(login_response.status_code, 302)
                self.assertTrue(login_response.headers["Location"].endswith("/admin/"))

                for path in (
                    "/admin/",
                    "/admin/posts",
                    "/admin/posts/new",
                    "/admin/posts/1/edit",
                    "/admin/analytics",
                    "/admin/newsletters",
                    "/admin/newsletters/create",
                    "/admin/content",
                    "/admin/settings",
                ):
                    with self.subTest(path=path):
                        response = client.get(path)
                        self.assertEqual(response.status_code, 200, path)

                dashboard = client.get("/admin/")
                self.assertIn(b"Newsletter management", dashboard.data)

                with app.app_context():
                    database = admin.get_db()
                    saved_admin = database.execute(
                        "SELECT password_hash FROM admins WHERE username = ?",
                        ("existing-admin",),
                    ).fetchone()
                    admin_count = database.execute(
                        "SELECT COUNT(*) FROM admins"
                    ).fetchone()[0]

            self.assertEqual(saved_admin["password_hash"], existing_hash)
            self.assertEqual(admin_count, 1)


if __name__ == "__main__":
    unittest.main()
