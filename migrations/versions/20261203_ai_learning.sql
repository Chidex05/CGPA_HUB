BEGIN;

CREATE TABLE IF NOT EXISTS ai_script_drafts (
    script_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    script TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_video_assets (
    asset_id TEXT PRIMARY KEY,
    storage_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    original_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'published')),
    created_at TEXT NOT NULL,
    approved_at TEXT,
    published_at TEXT
);

CREATE TABLE IF NOT EXISTS ai_lessons (
    lesson_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL UNIQUE REFERENCES ai_video_assets(asset_id)
        ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    objectives TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    learning_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'published')),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_quiz_questions (
    question_id TEXT PRIMARY KEY,
    lesson_id TEXT NOT NULL REFERENCES ai_lessons(lesson_id)
        ON DELETE CASCADE,
    question TEXT NOT NULL,
    options_json TEXT NOT NULL,
    answer_index INTEGER NOT NULL CHECK (answer_index >= 0),
    explanation TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0 CHECK (sort_order >= 0)
);

CREATE TABLE IF NOT EXISTS ai_learning_progress (
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    lesson_id TEXT NOT NULL REFERENCES ai_lessons(lesson_id) ON DELETE CASCADE,
    completed_at TEXT,
    quiz_score INTEGER CHECK (quiz_score IS NULL OR quiz_score >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (student_id, lesson_id)
);

CREATE INDEX IF NOT EXISTS ai_lessons_status_path
    ON ai_lessons(status, learning_path, subject);
CREATE INDEX IF NOT EXISTS ai_quiz_questions_lesson
    ON ai_quiz_questions(lesson_id, sort_order);
CREATE INDEX IF NOT EXISTS ai_learning_progress_lesson
    ON ai_learning_progress(lesson_id);

COMMIT;
