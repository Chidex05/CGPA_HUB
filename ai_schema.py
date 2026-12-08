from admin import get_db


def missing_ai_schema_tables():
    database = get_db()
    if database.is_postgres:
        rows = database.execute(
            """
            SELECT required.table_name
            FROM unnest(ARRAY[
                'ai_script_drafts',
                'ai_video_assets',
                'ai_lessons',
                'ai_quiz_questions',
                'ai_learning_progress'
            ]::text[]) AS required(table_name)
            WHERE to_regclass(required.table_name) IS NULL
            ORDER BY required.table_name
            """
        ).fetchall()
    else:
        rows = database.execute(
            """
            SELECT name AS table_name
            FROM (
                SELECT 'ai_script_drafts' AS name
                UNION ALL SELECT 'ai_video_assets'
                UNION ALL SELECT 'ai_lessons'
                UNION ALL SELECT 'ai_quiz_questions'
                UNION ALL SELECT 'ai_learning_progress'
            ) AS required
            WHERE NOT EXISTS (
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND sqlite_master.name = required.name
            )
            ORDER BY name
            """
        ).fetchall()
    return tuple(row["table_name"] for row in rows)
