import json
import re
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
    session,
    send_file,
    url_for,
)
from werkzeug.utils import secure_filename

from admin import get_db
from ai_schema import missing_ai_schema_tables
from ai_studio_storage import R2Storage, R2StorageError
from student_routes import get_student_csrf_token, validate_student_csrf


ai_learning_bp = Blueprint("ai_learning", __name__, url_prefix="/ai-learning")
_LESSON_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


@ai_learning_bp.before_request
def require_verified_student():
    student_id = session.get("student_id")
    if not student_id:
        return redirect(url_for("student.login", next=request.full_path.rstrip("?")))
    student = get_db().execute(
        "SELECT id FROM students WHERE id = ? AND is_verified = 1",
        (student_id,),
    ).fetchone()
    if student is None:
        session.pop("student_id", None)
        session.pop("student_email", None)
        return redirect(url_for("student.login"))
    if request.method == "POST" and not validate_student_csrf():
        abort(400, description="Your form session expired. Please reload and try again.")
    if missing_ai_schema_tables():
        current_app.logger.warning(
            "AI Learning is unavailable because its database schema is incomplete."
        )
        return render_template("ai_learning_unavailable.html"), 503


@ai_learning_bp.after_request
def secure_learning_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def _published_lesson(lesson_id):
    if not _LESSON_ID_PATTERN.fullmatch(lesson_id):
        abort(404)
    lesson = get_db().execute(
        """
        SELECT l.lesson_id, l.title, l.description, l.summary, l.objectives,
               l.subject, l.category, l.learning_path, a.asset_id
        FROM ai_lessons l
        JOIN ai_video_assets a ON a.asset_id = l.asset_id
        WHERE l.lesson_id = ? AND l.status = 'published'
          AND a.status = 'published'
        """,
        (lesson_id,),
    ).fetchone()
    if lesson is None:
        abort(404)
    return lesson


@ai_learning_bp.route("")
def dashboard():
    student_id = session["student_id"]
    lessons = get_db().execute(
        """
        SELECT l.lesson_id, l.title, l.description, l.summary, l.subject,
               l.category, l.learning_path, p.completed_at,
               p.updated_at AS progress_updated_at
        FROM ai_lessons l
        JOIN ai_video_assets a ON a.asset_id = l.asset_id
        LEFT JOIN ai_learning_progress p
          ON p.lesson_id = l.lesson_id AND p.student_id = ?
        WHERE l.status = 'published' AND a.status = 'published'
        ORDER BY l.subject, l.learning_path, l.title
        """,
        (student_id,),
    ).fetchall()
    progress = get_db().execute(
        """
        SELECT COUNT(*) AS completed
        FROM ai_learning_progress p
        JOIN ai_lessons l ON l.lesson_id = p.lesson_id
        JOIN ai_video_assets a ON a.asset_id = l.asset_id
        WHERE p.student_id = ? AND p.completed_at IS NOT NULL
          AND l.status = 'published' AND a.status = 'published'
        """,
        (student_id,),
    ).fetchone()["completed"]
    subjects = sorted({lesson["subject"] for lesson in lessons if lesson["subject"]})
    learning_paths = sorted(
        {lesson["learning_path"] for lesson in lessons if lesson["learning_path"]}
    )
    in_progress_count = sum(
        bool(lesson["progress_updated_at"]) and not lesson["completed_at"]
        for lesson in lessons
    )
    return render_template(
        "ai_learning.html",
        lessons=lessons,
        featured_lessons=lessons[:3],
        subjects=subjects,
        learning_paths=learning_paths,
        completed_count=progress,
        in_progress_count=in_progress_count,
        csrf_token=get_student_csrf_token,
    )


@ai_learning_bp.route("/lessons/<lesson_id>/start", methods=["POST"])
def start_lesson(lesson_id):
    _published_lesson(lesson_id)
    now = datetime.now(timezone.utc).isoformat()
    get_db().execute(
        """
        INSERT INTO ai_learning_progress (
            student_id, lesson_id, completed_at, quiz_score, updated_at
        ) VALUES (?, ?, NULL, NULL, ?)
        ON CONFLICT(student_id, lesson_id) DO UPDATE SET
            updated_at = excluded.updated_at
        WHERE ai_learning_progress.completed_at IS NULL
        """,
        (session["student_id"], lesson_id, now),
    )
    get_db().commit()
    return redirect(url_for("ai_learning.lesson", lesson_id=lesson_id))


@ai_learning_bp.route("/lessons/<lesson_id>")
def lesson(lesson_id):
    lesson_record = _published_lesson(lesson_id)
    lesson_record = {
        key: lesson_record[key]
        for key in (
            "lesson_id",
            "title",
            "description",
            "summary",
            "objectives",
            "subject",
            "category",
            "learning_path",
            "asset_id",
        )
    }
    lesson_record["objectives"] = json.loads(lesson_record["objectives"])
    questions = get_db().execute(
        """
        SELECT question_id, question, options_json, sort_order
        FROM ai_quiz_questions
        WHERE lesson_id = ?
        ORDER BY sort_order, question_id
        """,
        (lesson_id,),
    ).fetchall()
    progress = get_db().execute(
        """
        SELECT completed_at, quiz_score
        FROM ai_learning_progress
        WHERE student_id = ? AND lesson_id = ?
        """,
        (session["student_id"], lesson_id),
    ).fetchone()
    rendered_questions = [
        {
            "question_id": row["question_id"],
            "question": row["question"],
            "options": json.loads(row["options_json"]),
        }
        for row in questions
    ]
    return render_template(
        "ai_learning_lesson.html",
        lesson=lesson_record,
        questions=rendered_questions,
        progress=progress,
        csrf_token=get_student_csrf_token,
    )


@ai_learning_bp.route("/lessons/<lesson_id>/quiz", methods=["POST"])
def submit_quiz(lesson_id):
    _published_lesson(lesson_id)
    rows = get_db().execute(
        """
        SELECT question_id, answer_index, options_json
        FROM ai_quiz_questions
        WHERE lesson_id = ?
        ORDER BY sort_order, question_id
        """,
        (lesson_id,),
    ).fetchall()
    try:
        submitted = json.loads(request.form.get("answers", ""))
    except json.JSONDecodeError:
        submitted = None
    if (
        not rows
        or not isinstance(submitted, list)
        or len(submitted) != len(rows)
        or any(
            isinstance(answer, bool)
            or not isinstance(answer, int)
            or answer < 0
            or answer >= len(json.loads(row["options_json"]))
            for answer, row in zip(submitted, rows)
        )
    ):
        abort(400, description="Submit one answer for every quiz question.")
    score = sum(
        answer == row["answer_index"]
        for answer, row in zip(submitted, rows)
    )
    now = datetime.now(timezone.utc).isoformat()
    get_db().execute(
        """
        INSERT INTO ai_learning_progress (
            student_id, lesson_id, completed_at, quiz_score, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(student_id, lesson_id) DO UPDATE SET
            completed_at = excluded.completed_at,
            quiz_score = excluded.quiz_score,
            updated_at = excluded.updated_at
        """,
        (session["student_id"], lesson_id, now, score, now),
    )
    get_db().commit()
    flash(f"Quiz submitted: {score} of {len(rows)} correct.", "success")
    return redirect(url_for("ai_learning.lesson", lesson_id=lesson_id))


@ai_learning_bp.route("/lessons/<lesson_id>/video")
def lesson_video(lesson_id):
    lesson_record = _published_lesson(lesson_id)
    asset = get_db().execute(
        """
        SELECT storage_key, mime_type FROM ai_video_assets
        WHERE asset_id = ? AND status = 'published'
        """,
        (lesson_record["asset_id"],),
    ).fetchone()
    if asset is None:
        abort(404)
    backend = current_app.config.get("AI_STUDIO_STORAGE_BACKEND")
    if backend == "r2":
        try:
            playback_url = R2Storage().signed_playback_url(asset["storage_key"])
        except R2StorageError:
            current_app.logger.error("AI Learning private playback URL could not be created.")
            abort(503, description="Private lesson playback is temporarily unavailable.")
        return redirect(playback_url, code=302)
    if backend == "local":
        filename = secure_filename(asset["storage_key"])
        if filename != asset["storage_key"] or Path(filename).suffix.lower() not in {
            ".mp4",
            ".webm",
        }:
            abort(404)
        media_path = Path(current_app.instance_path) / "ai_studio" / filename
        if not media_path.is_file():
            abort(404)
        return send_file(media_path, mimetype=asset["mime_type"], conditional=True)
    abort(503, description="Private lesson storage is unavailable.")
