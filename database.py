"""Server-side Supabase PostgreSQL storage and assessment rules."""
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import psycopg
from psycopg_pool import ConnectionPool
from datetime import date, datetime, timezone
from psycopg import sql
from psycopg.rows import dict_row
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from question_types import QUESTION_TYPES, REVIEWER_SCORED_TYPES
from email_validation import validate_email_address
from candidate_roles import (
    default_candidate_role,
    is_valid_candidate_role,
    normalize_candidate_role,
)

logger = logging.getLogger(__name__)


def _get_env_or_secret(key, default):
    val = os.environ.get(key, '').strip()
    if not val:
        try:
            import streamlit as st
            val = str(st.secrets.get(key, '')).strip()
        except Exception:
            pass
    return val or default


DB_SCHEMA = _get_env_or_secret('SUPABASE_DB_SCHEMA', 'qc_portal')
try:
    DB_ADVISORY_LOCK_ID = int(_get_env_or_secret('DB_ADVISORY_LOCK_ID', '74192001'))
except (ValueError, TypeError):
    DB_ADVISORY_LOCK_ID = 74192001

STARTER_DISCIPLINES = (
    'Cathodic Protection QC', 'Civil QC', 'Coating QC', 'Coating (Internal) QC', 'Telecom QC', 'Electrical QC', 'E&I QC', 'Instrumentation QC',
    'Mechanical QC', 'Mechanical Piping QC', 'Mechanical Piping (RTR/RTP) QC', 'Mechanical Pipeline QC', 'NDT QC', 'Non-Metallic Piping QC',
    'Welding QC', 'Welding Piping QC', 'Welding Pipeline QC', 'PQCS', 'Batch Plant Civil QC',
)
RUNTIME_SCHEMA_VERSION = '18'

DEFAULT_ASSESSMENT_SETTINGS = {
    'mcq': (30, 1),
    'essay': (5, 10),
    'oral_practical': (5, 10),
}




class DatabaseError(ValueError):
    """Safe, user-facing database error; never includes connection credentials."""


def database_url():
    url = os.environ.get('SUPABASE_DB_URL', '').strip()
    if not url:
        import streamlit as st
        try:
            url = str(st.secrets.get('SUPABASE_DB_URL', '')).strip()
        except FileNotFoundError:
            pass
    if not url:
        raise DatabaseError('Set SUPABASE_DB_URL in Streamlit Secrets or your environment. See README.md for Supabase setup.')
    return url


def backup_directory() -> Path:
    """Return the server-local directory for database backup artifacts."""
    configured = _get_env_or_secret('BACKUP_DIRECTORY', '')
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(__file__).resolve().parent / 'backups').resolve()


def _pg_dump_connection(url: str) -> tuple[str, str]:
    """Separate a PostgreSQL URI into a password-free URI and password."""
    parsed = urlsplit(url)
    if parsed.scheme not in ('postgresql', 'postgres') or not parsed.hostname:
        raise DatabaseError('SUPABASE_DB_URL must be a PostgreSQL connection URI to create a backup.')
    if parsed.username is None or parsed.password is None:
        raise DatabaseError('SUPABASE_DB_URL must include database credentials to create a backup.')

    hostname = parsed.hostname
    if ':' in hostname and not hostname.startswith('['):
        hostname = f'[{hostname}]'
    port = f':{parsed.port}' if parsed.port else ''
    username = quote(unquote(parsed.username), safe='')
    sanitized_url = urlunsplit((
        parsed.scheme,
        f'{username}@{hostname}{port}',
        parsed.path,
        parsed.query,
        '',
    ))
    return sanitized_url, unquote(parsed.password)


def backup_database(actor: int) -> Path:
    """Create a complete custom-format backup of the private application schema."""
    with connection() as c:
        require(c, actor, ('Admin',))

    executable = shutil.which('pg_dump')
    if not executable:
        raise DatabaseError(
            'Database backup requires pg_dump. Install PostgreSQL client tools and add pg_dump to PATH.'
        )

    target_directory = backup_directory()
    try:
        target_directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.exception('Could not create database backup directory')
        raise DatabaseError('The configured backup directory cannot be created or accessed.') from exc

    backup_path = target_directory / (
        f'qc_portal_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.dump'
    )
    connection_uri, password = _pg_dump_connection(database_url())
    command = [
        executable,
        f'--dbname={connection_uri}',
        f'--schema={DB_SCHEMA}',
        '--format=custom',
        f'--file={backup_path}',
        '--no-owner',
        '--no-privileges',
    ]
    environment = os.environ.copy()
    environment['PGPASSWORD'] = password
    try:
        completed = subprocess.run(
            command,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=3600,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.exception('Database backup command could not complete')
        raise DatabaseError('The database backup did not complete. Check pg_dump and the database connection.') from exc

    if completed.returncode != 0 or not backup_path.is_file() or backup_path.stat().st_size == 0:
        logger.error('Database backup failed: %s', completed.stderr.strip())
        raise DatabaseError('The database backup failed. Check the database connection and pg_dump installation.')
    return backup_path


_POOL = None
_POOL_URL = None
_POOL_LOCK = threading.Lock()


def _configure_connection(conn):
    conn.execute(sql.SQL("SET search_path TO {}; SET timezone = 'UTC'; SET statement_timeout = '20s'; SET lock_timeout = '10s'").format(sql.Identifier(DB_SCHEMA)))
    # psycopg starts a transaction for the multi-statement SET above.  Pool
    # configuration callbacks must return an idle connection; otherwise
    # psycopg_pool discards every connection as INTRANS.
    conn.commit()


def get_pool():
    global _POOL, _POOL_URL
    current_url = database_url()
    if _POOL is None or _POOL.closed or _POOL_URL != current_url:
        with _POOL_LOCK:
            if _POOL is None or _POOL.closed or _POOL_URL != current_url:
                if _POOL is not None and not _POOL.closed:
                    try:
                        _POOL.close()
                    except Exception:
                        pass
                _POOL_URL = current_url
                _POOL = ConnectionPool(
                    conninfo=current_url,
                    min_size=1,
                    max_size=10,
                    timeout=15,
                    configure=_configure_connection,
                    kwargs={
                        'row_factory': dict_row,
                        'sslmode': 'require',
                        'prepare_threshold': None,
                        'connect_timeout': 10,
                    },
                    open=True,
                )
    return _POOL


def close_pool():
    global _POOL
    with _POOL_LOCK:
        if _POOL is not None and not _POOL.closed:
            try:
                _POOL.close()
            except Exception:
                pass
            _POOL = None


def _ensure_submission_score_storage(connection):
    """Persist category scores when historical answer rows are unavailable."""
    connection.execute(
        "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS mcq_score DOUBLE PRECISION NOT NULL DEFAULT 0"
    )
    connection.execute(
        "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS essay_score DOUBLE PRECISION NOT NULL DEFAULT 0"
    )
    connection.execute(
        "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS oral_practical_score DOUBLE PRECISION NOT NULL DEFAULT 0"
    )
    connection.execute(
        "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS has_stored_scores BOOLEAN NOT NULL DEFAULT FALSE"
    )


@contextmanager
def connection():
    from unittest.mock import Mock
    if isinstance(psycopg.connect, Mock):
        try:
            with psycopg.connect(database_url(), row_factory=dict_row, connect_timeout=10,
                                 sslmode='require', prepare_threshold=None) as conn:
                conn.execute(sql.SQL("SET LOCAL search_path TO {}; SET LOCAL timezone = 'UTC'; SET LOCAL statement_timeout = '20s'; SET LOCAL lock_timeout = '10s'").format(sql.Identifier(DB_SCHEMA)))
                yield conn
        except DatabaseError:
            raise
        except psycopg.Error:
            raise DatabaseError('Database operation failed. Check your Supabase connection, project status, and schema setup, then retry.') from None
        return

    try:
        pool = get_pool()
        with pool.connection() as conn:
            yield conn
    except DatabaseError:
        raise
    except ValueError:
        raise
    except (psycopg.Error, Exception):
        logger.exception("Database operation failed")
        raise DatabaseError('Database operation failed. Check your Supabase connection, project status, and schema setup, then retry.') from None


def init_db():
    """Seed an empty question bank and add Civil QC when the discipline is missing."""
    with connection() as c:
        c.execute(sql.SQL('SELECT pg_advisory_xact_lock({})').format(sql.Literal(DB_ADVISORY_LOCK_ID)))
        c.execute('CREATE TABLE IF NOT EXISTS schema_info (key TEXT PRIMARY KEY, value TEXT)')
        _ensure_employment_verification_schema(c)
        _ensure_submission_score_storage(c)
        # Candidate usernames are removed after a completed assessment. Existing
        # installations must allow NULL here before that retirement can occur.
        c.execute("ALTER TABLE users ALTER COLUMN username DROP NOT NULL")
        runtime_version = c.execute(
            "SELECT value FROM schema_info WHERE key='runtime_schema_version'"
        ).fetchone()
        if runtime_version and runtime_version['value'] == RUNTIME_SCHEMA_VERSION:
            return
        c.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("INSERT INTO app_settings (key, value) VALUES ('maintenance_mode', 'false') ON CONFLICT (key) DO NOTHING")
        c.execute("""CREATE TABLE IF NOT EXISTS assessment_drafts (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            payload JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS review_drafts (
            submission_id BIGINT PRIMARY KEY REFERENCES submissions(id) ON DELETE CASCADE,
            reviewer_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
            payload JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS confidentiality_agreements (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            version TEXT NOT NULL UNIQUE,
            agreement_text TEXT NOT NULL,
            text_fingerprint TEXT NOT NULL UNIQUE,
            effective_date TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            is_active BOOLEAN NOT NULL DEFAULT FALSE
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS confidentiality_acceptances (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role_at_acceptance TEXT NOT NULL,
            agreement_version TEXT NOT NULL REFERENCES confidentiality_agreements(version),
            text_fingerprint TEXT NOT NULL,
            acceptance_time TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            login_session_reference TEXT NOT NULL,
            UNIQUE (user_id)
        )""")
        conf_count = c.execute("SELECT count(*) as cnt FROM confidentiality_agreements").fetchone()['cnt']
        if conf_count == 0:
            import hashlib
            default_agreement = "Assessment questions, options, expected answers, rubrics, candidate responses, screenshots, recordings, exports, and reviewer notes are confidential. Candidates and Reviewers must not discuss, copy, photograph, record, forward, publish, or use this material outside authorized assessment delivery, grading, moderation, maintenance, or formal quality review. Suspected exposure must be reported to the assessment administrator."
            text_fingerprint = hashlib.sha256(default_agreement.encode()).hexdigest()
            c.execute("INSERT INTO confidentiality_agreements (version, agreement_text, text_fingerprint, is_active) VALUES ('1.0', %s, %s, TRUE)", (default_agreement, text_fingerprint))

        c.execute("""CREATE TABLE IF NOT EXISTS archived_questions (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            source_question_id BIGINT,
            discipline TEXT NOT NULL,
            q_type TEXT NOT NULL CHECK (q_type IN ('mcq', 'essay', 'oral_practical')),
            question_text TEXT NOT NULL,
            options TEXT,
            correct_answer TEXT,
            rubric TEXT,
            max_points INTEGER NOT NULL CHECK (max_points > 0),
            active INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1)),
            subject TEXT NOT NULL DEFAULT 'General',
            sub_subject TEXT NOT NULL DEFAULT 'General',
            is_scored BOOLEAN NOT NULL DEFAULT TRUE,
            difficulty TEXT NOT NULL DEFAULT 'moderate' CHECK (difficulty IN ('easy', 'moderate', 'difficult')),
            topic_group TEXT NOT NULL DEFAULT 'General',
            delivery_stage TEXT NOT NULL DEFAULT 'standard' CHECK (delivery_stage IN ('standard', 'oral_opening')),
            candidate_role TEXT NOT NULL DEFAULT 'Inspector' CHECK (candidate_role IN ('', 'All', 'Coordinator', 'Inspector', 'Specialist', 'Supervisor')),
            archived_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (delivery_stage = 'standard' OR (q_type = 'oral_practical' AND is_scored = FALSE))
        )""")
        c.execute("""DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM information_schema.table_constraints
                    WHERE table_schema = current_schema()
                      AND table_name = 'answers'
                      AND constraint_name = 'answers_question_id_fkey'
                ) THEN
                    ALTER TABLE answers DROP CONSTRAINT answers_question_id_fkey;
                END IF;
            END $$;""")
        # These columns are required for sign-in. Keep them outside the one-time
        # question-bank migration so existing deployments receive the update.
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS active_login_token TEXT")
        c.execute(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS test_suspension_allowed "
            "BOOLEAN NOT NULL DEFAULT FALSE"
        )
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_disciplines TEXT[] NOT NULL DEFAULT ARRAY['All Disciplines']::TEXT[]")
        c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS analysis_reports JSONB NOT NULL DEFAULT '{}'::jsonb")
        c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS confidentiality_acceptance_id BIGINT REFERENCES confidentiality_acceptances(id)")
        c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS project_assignment TEXT NOT NULL DEFAULT ''")
        c.execute("""
            UPDATE submissions AS s
            SET project_assignment = u.project_assignment
            FROM users AS u
            WHERE u.id = s.user_id
              AND BTRIM(s.project_assignment) = ''
              AND BTRIM(u.project_assignment) <> ''
        """)
        c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS candidate_role TEXT NOT NULL DEFAULT 'Inspector'")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS candidate_role TEXT NOT NULL DEFAULT ''")
        c.execute("UPDATE users SET candidate_role='' WHERE role IN ('Admin', 'Reviewer') AND candidate_role<>''")
        c.execute("ALTER TABLE archived_questions ADD COLUMN IF NOT EXISTS candidate_role TEXT NOT NULL DEFAULT 'Inspector'")
        initialized = c.execute("SELECT value FROM schema_info WHERE key='question_template_v1'").fetchone()
        
        if not initialized:
            c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS subject TEXT NOT NULL DEFAULT 'General'")
            c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS sub_subject TEXT NOT NULL DEFAULT 'General'")
            c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS is_scored BOOLEAN NOT NULL DEFAULT TRUE")
            c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS difficulty TEXT NOT NULL DEFAULT 'moderate'")
            c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS topic_group TEXT NOT NULL DEFAULT 'General'")
            c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS delivery_stage TEXT NOT NULL DEFAULT 'standard'")
            c.execute('ALTER TABLE questions DROP CONSTRAINT IF EXISTS questions_q_type_check')
            c.execute("""DO $$ DECLARE constraint_name TEXT; BEGIN
                FOR constraint_name IN SELECT conname FROM pg_constraint
                    WHERE conrelid='questions'::regclass AND contype='c'
                    AND pg_get_constraintdef(oid) LIKE '%delivery_stage%'
                LOOP EXECUTE format('ALTER TABLE questions DROP CONSTRAINT %I', constraint_name); END LOOP;
            END $$""")
            c.execute(f"ALTER TABLE questions ADD CONSTRAINT questions_q_type_check CHECK (q_type IN {QUESTION_TYPES})")
            c.execute("ALTER TABLE questions ADD CONSTRAINT questions_delivery_stage_check CHECK (delivery_stage = 'standard' OR (q_type = 'oral_practical' AND is_scored = FALSE))")
            c.execute("UPDATE questions SET max_points=1 WHERE q_type='mcq' AND max_points <> 1")
            c.execute("UPDATE questions SET max_points=10 WHERE q_type IN ('essay', 'oral_practical') AND max_points > 10")
            c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS designation TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE submissions DROP COLUMN IF EXISTS candidate_name")
            c.execute("ALTER TABLE submissions DROP COLUMN IF EXISTS iqama_no")
            c.execute("ALTER TABLE submissions DROP COLUMN IF EXISTS employee_no")
            c.execute("ALTER TABLE submissions DROP COLUMN IF EXISTS exam_date")
            c.execute("ALTER TABLE submissions DROP COLUMN IF EXISTS project_location")
            c.execute("ALTER TABLE submissions DROP COLUMN IF EXISTS discipline")
            c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS mcq_max DOUBLE PRECISION NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS essay_max DOUBLE PRECISION NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS oral_practical_max DOUBLE PRECISION NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS test_date DATE")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS invitation_sent_at TIMESTAMPTZ")
            c.execute("CREATE TABLE IF NOT EXISTS projects (name TEXT PRIMARY KEY)")
            c.execute("CREATE TABLE IF NOT EXISTS assessment_settings (question_type TEXT PRIMARY KEY, question_count INTEGER NOT NULL CHECK (question_count > 0), max_points DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (max_points > 0))")
            c.execute("ALTER TABLE assessment_settings ADD COLUMN IF NOT EXISTS max_points DOUBLE PRECISION NOT NULL DEFAULT 1")
            c.execute("UPDATE assessment_settings SET max_points=10 WHERE question_type IN ('essay', 'oral_practical') AND max_points=1")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_projects TEXT[] NOT NULL DEFAULT '{}'")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS discipline TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS iqama_no TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS employee_no TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS mobile_no TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS previous_schedules JSONB NOT NULL DEFAULT '[]'::jsonb")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS project_assignment TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS scheduled_discipline TEXT NOT NULL DEFAULT ''")
            c.execute("CREATE INDEX IF NOT EXISTS answers_question_idx ON answers(question_id)")
            c.execute("CREATE INDEX IF NOT EXISTS answers_submission_idx ON answers(submission_id)")
            c.execute("CREATE INDEX IF NOT EXISTS submissions_status_idx ON submissions(status)")
            c.execute("CREATE INDEX IF NOT EXISTS submissions_user_idx ON submissions(user_id)")
            c.execute("CREATE INDEX IF NOT EXISTS questions_disc_active_idx ON questions(discipline, active)")
            c.execute("CREATE INDEX IF NOT EXISTS users_candidate_date_idx ON users(role, test_date)")
            c.execute("INSERT INTO schema_info (key, value) VALUES ('question_template_v1', 'true') ON CONFLICT (key) DO UPDATE SET value='true'")

        _migrate_discipline_names(c)
        _migrate_candidate_roles(c)

        c.cursor().executemany(
            "INSERT INTO assessment_settings(question_type, question_count, max_points) VALUES (%s,%s,%s) ON CONFLICT (question_type) DO NOTHING",
            [(kind, count, points) for kind, (count, points) in DEFAULT_ASSESSMENT_SETTINGS.items()],
        )
        legacy_default_counts = {
            row['question_type']: row['question_count']
            for row in c.execute(
                "SELECT question_type, question_count FROM assessment_settings "
                "WHERE question_type IN ('mcq', 'essay', 'oral_practical')"
            ).fetchall()
        }
        if legacy_default_counts == {
            'mcq': 20,
            'essay': 5,
            'oral_practical': 6,
        }:
            c.cursor().executemany(
                "UPDATE assessment_settings SET question_count=%s WHERE question_type=%s",
                [(count, kind) for kind, (count, _points) in DEFAULT_ASSESSMENT_SETTINGS.items()],
            )

        original_questions = json.loads(Path(__file__).with_name('seed_questions.json').read_text(encoding='utf-8'))
        original_questions = [row[:4] + [row[4], row[5], 1 if row[1] == 'mcq' else row[6]] for row in original_questions]
        has_any_users = c.execute('SELECT 1 FROM users LIMIT 1').fetchone()
        
        # Only seed questions if the database is entirely empty (no questions and no users).
        if not has_any_users and not c.execute('SELECT 1 FROM questions LIMIT 1').fetchone():
            seeded_questions = [
                row + (default_candidate_role(row[0]),)
                for row in original_questions
            ]
            c.cursor().executemany('INSERT INTO questions(discipline,q_type,question_text,options,correct_answer,rubric,max_points,subject,sub_subject,is_scored,difficulty,topic_group,delivery_stage,candidate_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)', seeded_questions)
            essay_prompts = {
                'Electrical QC': 'Describe how you would inspect an electrical installation against approved drawings and test records. Explain how you would document and close an identified discrepancy.',
                'Instrumentation QC': 'Describe how you would review instrument calibration and loop-check records. Explain traceability checks and how you would handle a failed result.',
            }
            for discipline, essay_prompt in essay_prompts.items():
                options = ['Record and report the nonconformance', 'Ignore the result', 'Change the acceptance criteria', 'Approve without evidence']
                default_role = default_candidate_role(discipline)
                c.execute('INSERT INTO questions(discipline,q_type,question_text,options,correct_answer,rubric,max_points,subject,sub_subject,is_scored,difficulty,topic_group,delivery_stage,candidate_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                          (discipline, 'mcq', f'During a {discipline} inspection, a result does not meet the approved acceptance criteria. What should you do?', json.dumps(options), options[0], '', 10, 'General', 'General', True, 'moderate', 'General', 'standard', default_role))
                c.execute('INSERT INTO questions(discipline,q_type,question_text,options,correct_answer,rubric,max_points,subject,sub_subject,is_scored,difficulty,topic_group,delivery_stage,candidate_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                          (discipline, 'essay', essay_prompt, None, None,
                           'Award up to 5 points each for: approved documents and criteria; inspection steps and evidence; nonconformance handling; verified closure and traceability. Adapt technical criteria to the project.', 20, 'General', 'General', True, 'moderate', 'General', 'standard', default_role))

        # Keep archived questions visible when the seed logic is intentionally restoring a prior archive state.
        if not has_any_users and not c.execute('SELECT 1 FROM questions WHERE discipline=%s LIMIT 1', ('Civil QC',)).fetchone():
            civil_questions = [q for q in original_questions if q[0] == 'Civil QC']
            civil_questions = [
                row + (default_candidate_role(row[0]),)
                for row in civil_questions
            ]
            c.cursor().executemany(
                'INSERT INTO questions(discipline,q_type,question_text,options,correct_answer,rubric,max_points,subject,sub_subject,is_scored,difficulty,topic_group,delivery_stage,candidate_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                civil_questions,
            )
        c.execute("CREATE INDEX IF NOT EXISTS submissions_user_status_id_idx ON submissions(user_id, status, id DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS submissions_project_idx ON submissions(project_assignment)")
        c.execute("CREATE INDEX IF NOT EXISTS users_role_project_discipline_idx ON users(role, project_assignment, scheduled_discipline)")
        c.execute(
            "INSERT INTO schema_info (key, value) VALUES ('runtime_schema_version', %s) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (RUNTIME_SCHEMA_VERSION,),
        )


def _migrate_discipline_names(connection):
    """Rename legacy discipline labels across live application records."""
    legacy_names = {
        'Piping QC': 'Mechanical Piping QC',
        'Pipeline QC': 'Mechanical Pipeline QC',
        'Welding (Pipeline) QC': 'Welding Pipeline QC',
    }
    for old_name, new_name in legacy_names.items():
        connection.execute(
            'UPDATE questions SET discipline=%s WHERE discipline=%s',
            (new_name, old_name),
        )
        connection.execute(
            'UPDATE archived_questions SET discipline=%s WHERE discipline=%s',
            (new_name, old_name),
        )
        connection.execute(
            'UPDATE users SET discipline=%s WHERE discipline=%s',
            (new_name, old_name),
        )
        connection.execute(
            'UPDATE users SET scheduled_discipline=%s WHERE scheduled_discipline=%s',
            (new_name, old_name),
        )
        connection.execute(
            """
            UPDATE users
            SET assigned_disciplines = ARRAY(
                SELECT CASE WHEN item=%s THEN %s ELSE item END
                FROM unnest(assigned_disciplines) AS item
            )
            WHERE %s = ANY(assigned_disciplines)
            """,
            (old_name, new_name, old_name),
        )
        connection.execute(
            """
            UPDATE users
            SET previous_schedules = REPLACE(previous_schedules::text, %s, %s)::jsonb
            WHERE previous_schedules::text LIKE '%%' || %s || '%%'
            """,
            (old_name, new_name, old_name),
        )
        connection.execute(
            """
            UPDATE assessment_drafts
            SET payload = REPLACE(payload::text, %s, %s)::jsonb
            WHERE payload::text LIKE '%%' || %s || '%%'
            """,
            (old_name, new_name, old_name),
        )


def _migrate_candidate_roles(connection):
    """Normalize legacy and discipline-incompatible candidate roles."""
    constraints = connection.execute(
        """
        SELECT tc.table_name, tc.constraint_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.check_constraints cc
          ON cc.constraint_schema = tc.constraint_schema
         AND cc.constraint_name = tc.constraint_name
        WHERE tc.table_schema = current_schema()
          AND tc.table_name IN ('users', 'questions', 'archived_questions')
          AND tc.constraint_type = 'CHECK'
          AND cc.check_clause ILIKE '%candidate_role%'
          AND cc.check_clause NOT ILIKE '%IS NOT NULL%'
        """
    ).fetchall()
    for constraint in constraints:
        connection.execute(
            sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(constraint["table_name"]),
                sql.Identifier(constraint["constraint_name"]),
            )
        )

    connection.execute(
        """
        UPDATE users
        SET candidate_role = CASE
            WHEN scheduled_discipline = 'NDT QC' THEN 'Coordinator'
            WHEN scheduled_discipline = 'PQCS' THEN 'Specialist'
            WHEN scheduled_discipline <> '' THEN 'Inspector'
            ELSE ''
        END
        WHERE role = 'Candidate'
          AND (
              candidate_role = 'Technician'
              OR candidate_role = 'All'
              OR (
                  scheduled_discipline = 'NDT QC'
                  AND candidate_role = 'Inspector'
              )
              OR (
                  scheduled_discipline = 'PQCS'
                  AND candidate_role <> 'Specialist'
              )
              OR (
                  COALESCE(scheduled_discipline, '') = ''
                  AND candidate_role <> ''
              )
              OR (
                  scheduled_discipline <> ''
                  AND candidate_role = ''
              )
              OR (
                  scheduled_discipline <> ''
                  AND scheduled_discipline <> 'NDT QC'
                  AND scheduled_discipline <> 'PQCS'
                  AND candidate_role = 'Coordinator'
              )
          )
        """
    )
    connection.execute(
        """
        UPDATE questions
        SET candidate_role = CASE
            WHEN discipline = 'NDT QC' THEN 'Coordinator'
            WHEN discipline = 'PQCS' THEN 'Specialist'
            ELSE 'Inspector'
        END
        WHERE candidate_role IN ('Technician', 'All', '')
           OR (discipline = 'NDT QC' AND candidate_role = 'Inspector')
           OR (discipline = 'PQCS' AND candidate_role <> 'Specialist')
           OR (discipline <> 'NDT QC' AND discipline <> 'PQCS' AND candidate_role IN ('Coordinator', 'Specialist'))
        """
    )
    connection.execute(
        """
        UPDATE archived_questions
        SET candidate_role = CASE
            WHEN discipline = 'NDT QC' THEN 'Coordinator'
            WHEN discipline = 'PQCS' THEN 'Specialist'
            ELSE 'Inspector'
        END
        WHERE candidate_role IN ('Technician', 'All', '')
           OR (discipline = 'NDT QC' AND candidate_role = 'Inspector')
           OR (discipline = 'PQCS' AND candidate_role <> 'Specialist')
           OR (discipline <> 'NDT QC' AND discipline <> 'PQCS' AND candidate_role IN ('Coordinator', 'Specialist'))
        """
    )
    connection.execute(
        """
        ALTER TABLE users ADD CONSTRAINT users_candidate_role_check
        CHECK (
            candidate_role = ''
            OR (scheduled_discipline = 'NDT QC' AND candidate_role IN ('Coordinator', 'Supervisor'))
            OR (scheduled_discipline = 'PQCS' AND candidate_role = 'Specialist')
            OR (
                scheduled_discipline <> ''
                AND scheduled_discipline <> 'NDT QC'
                AND scheduled_discipline <> 'PQCS'
                AND candidate_role IN ('Inspector', 'Supervisor')
            )
        )
        """
    )
    for table in ("questions", "archived_questions"):
        connection.execute(
            sql.SQL(
                """
                ALTER TABLE {} ADD CONSTRAINT {} CHECK (
                    candidate_role IN ('', 'All', 'Coordinator', 'Inspector', 'Specialist', 'Supervisor')
                    AND (
                        candidate_role IN ('', 'All')
                        OR (
                            discipline = 'NDT QC'
                            AND candidate_role IN ('Coordinator', 'Supervisor')
                        )
                        OR (discipline = 'PQCS' AND candidate_role = 'Specialist')
                        OR (
                            discipline <> 'NDT QC'
                            AND discipline <> 'PQCS'
                            AND candidate_role IN ('Inspector', 'Supervisor')
                        )
                    )
                )
                """
            ).format(
                sql.Identifier(table),
                sql.Identifier(f"{table}_candidate_role_check"),
            )
        )


def _ensure_employment_verification_schema(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS employment_verifications (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        candidate_user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
        status TEXT NOT NULL CHECK (status IN ('Not checked', 'Pending', 'Verified', 'Adverse finding')),
        verification_date DATE NOT NULL DEFAULT CURRENT_DATE,
        evidence_source TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        outcome TEXT NOT NULL DEFAULT '',
        recorded_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
        recorded_by_name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS employment_verifications_candidate_idx "
        "ON employment_verifications(candidate_user_id, id DESC)"
    )
    connection.execute("ALTER TABLE employment_verifications ENABLE ROW LEVEL SECURITY")
    connection.execute("REVOKE ALL ON employment_verifications FROM PUBLIC")


def ensure_employment_verification_schema():
    """Apply the employment-verification migration when opening its review panel."""
    with connection() as c:
        c.execute(sql.SQL('SELECT pg_advisory_xact_lock({})').format(sql.Literal(DB_ADVISORY_LOCK_ID)))
        table = c.execute(
            "SELECT to_regclass('employment_verifications') AS table_name"
        ).fetchone()
        if table['table_name'] is None:
            _ensure_employment_verification_schema(c)


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 600000).hex()
    return f'{salt}${digest}'

def generate_password(length=12, alphanumeric_only=False):
    """Return a password containing characters from all required categories."""
    if length < 6:
        raise ValueError('Generated passwords must be at least 6 characters.')
    if alphanumeric_only:
        groups = ('abcdefghijkmnopqrstuvwxyz', 'ABCDEFGHJKLMNPQRSTUVWXYZ', '23456789')
    else:
        groups = ('abcdefghijkmnopqrstuvwxyz', 'ABCDEFGHJKLMNPQRSTUVWXYZ', '23456789', '!@#$%&*?')
    password = [secrets.choice(group) for group in groups]
    alphabet = ''.join(groups)
    password.extend(secrets.choice(alphabet) for _ in range(length - len(password)))
    secrets.SystemRandom().shuffle(password)
    return ''.join(password)


def require(c, user_id, roles):
    user = c.execute('SELECT id,username,name,email,role,discipline,scheduled_discipline,iqama_no,employee_no,project_assignment,test_date,test_suspension_allowed,assigned_projects,assigned_disciplines FROM users WHERE id=%s', (user_id,)).fetchone()
    if not user or user['role'] not in roles:
        raise ValueError('You do not have permission for this action.')
    return dict(user)

def has_users():
    with connection() as c:
        return bool(c.execute('SELECT 1 FROM users LIMIT 1').fetchone())

def claim_login(user_id, token):
    """Assign a new login token after credentials have been verified.

    Replacing an existing token recovers sessions orphaned by a browser refresh.
    Pages validate this token so the older session becomes invalid immediately.
    """
    with connection() as c:
        row = c.execute(
            "UPDATE users SET active_login_token=%s WHERE id=%s RETURNING id",
            (token, user_id),
        ).fetchone()
        return bool(row)


def login_is_active(user_id, token):
    if not token:
        return False
    with connection() as c:
        return c.execute(
            "SELECT 1 FROM users WHERE id=%s AND active_login_token=%s",
            (user_id, token),
        ).fetchone() is not None


def invalidate_all_logins():
    """Invalidate sessions when the Streamlit process starts."""
    with connection() as c:
        c.execute('UPDATE users SET active_login_token=NULL WHERE active_login_token IS NOT NULL')

def release_login(user_id, token):
    with connection() as c:
        c.execute("UPDATE users SET active_login_token=NULL WHERE id=%s AND active_login_token=%s", (user_id, token))

def username_exists(username):
    with connection() as c:
        return c.execute('SELECT 1 FROM users WHERE username=%s LIMIT 1', (username.strip().lower(),)).fetchone() is not None


def _automatic_candidate_username(name, candidate_id):
    """Return the preferred base username for a newly scheduled candidate."""
    name_parts = re.findall(r'[a-z0-9]+', str(name or '').lower())
    if name_parts:
        first_name = name_parts[0]
        if first_name in {'mohammad', 'mohammed', 'mohamad', 'mohamed', 'md'} and len(name_parts) > 1:
            return name_parts[1]
        return first_name
    return f'candidate-{candidate_id}'


def maintenance_mode():
    with connection() as c:
        row = c.execute("SELECT value FROM app_settings WHERE key='maintenance_mode'").fetchone()
        return bool(row and row['value'].lower() == 'true')


def set_maintenance_mode(actor, enabled):
    with connection() as c:
        require(c, actor, ('Admin',))
        c.execute(
            "INSERT INTO app_settings (key, value) VALUES ('maintenance_mode', %s) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            ('true' if enabled else 'false',),
        )


def create_user(username, name, password, role='Candidate', actor=None, bootstrap=False, email='', test_date=None, discipline='', iqama_no='', employee_no='', mobile_no='', candidate_role=''):
    if candidate_role and (bootstrap or role != 'Candidate'):
        raise ValueError('Only Candidate accounts can have a candidate role.')
    if candidate_role:
        raise ValueError('Candidate roles are selected when scheduling an assessment.')
    username, name = username.strip().lower(), name.strip()
    if not username or not name or len(password) < 6:
        raise ValueError('Enter a username, full name, and password of at least 6 characters.')
    email = email.strip().lower()
    hashed = password_hash(password)
    with connection() as c:
        c.execute('SELECT pg_advisory_xact_lock(74192002)')
        if bootstrap:
            if c.execute('SELECT 1 FROM users LIMIT 1').fetchone():
                raise ValueError('Initial setup is already complete.')
            role = 'Admin'
        elif actor is not None:
            actor_user = require(c, actor, ('Admin', 'Reviewer'))
            if actor_user['role'] == 'Reviewer' and role != 'Candidate':
                raise ValueError('Reviewers can only create Candidate accounts.')
        else:
            raise ValueError('Only Admin and Reviewer users can create Candidate accounts.')
        if role in ('Candidate', 'Reviewer') and not email:
            raise ValueError(f'{role} email is required.')
        if email:
            email = validate_email_address(email, f'{role} email')
        if role == 'Candidate' and not iqama_no.strip():
            raise ValueError('Candidate Iqama No is required.')
        if role not in ('Candidate', 'Reviewer', 'Admin'):
            raise ValueError('Invalid role.')
        try:
            user_id = c.execute('INSERT INTO users(username,name,email,test_date,password,role,discipline,iqama_no,employee_no,mobile_no,candidate_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id',
                                (username, name, email, test_date, hashed, role, discipline, iqama_no, employee_no, mobile_no, candidate_role)).fetchone()['id']
        except psycopg.errors.UniqueViolation as exc:
            raise ValueError('That username is already in use.') from exc
    return user_id

def authenticate(username, password):
    with connection() as c:
        user = c.execute('SELECT * FROM users WHERE username=%s', (username.strip().lower(),)).fetchone()
    stored = user['password'] if user else password_hash('dummy password', '0' * 32)
    valid_password = hmac.compare_digest(password_hash(password, stored.split('$')[0]), stored)
    if valid_password and user and (user['role'] != 'Candidate' or user['test_date'] == date.today()):
        session_user = {k: user[k] for k in ('id', 'username', 'name', 'role', 'email', 'test_date', 'discipline', 'scheduled_discipline', 'iqama_no', 'employee_no', 'project_assignment', 'test_suspension_allowed')}
        if user['role'] == 'Candidate':
            session_user['candidate_role'] = user.get('candidate_role') or ''
        return session_user
    return None

def change_password(actor, current_password, new_password):
    """Change the signed-in user's password after verifying the current password."""
    if len(new_password) < 6:
        raise ValueError('New password must be at least 6 characters.')
    with connection() as c:
        user = c.execute('SELECT id,password FROM users WHERE id=%s FOR UPDATE', (actor,)).fetchone()
        if not user:
            raise ValueError('Account not found. Please sign in again.')
        stored = user['password']
        if not hmac.compare_digest(password_hash(current_password, stored.split('$')[0]), stored):
            raise ValueError('Current password is incorrect.')
        if hmac.compare_digest(password_hash(new_password, stored.split('$')[0]), stored):
            raise ValueError('New password must be different from the current password.')
        c.execute('UPDATE users SET password=%s WHERE id=%s', (password_hash(new_password), actor))


def mark_invitation_sent(actor, candidate_id):
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        candidate = c.execute(
            "UPDATE users SET invitation_sent_at=CURRENT_TIMESTAMP "
            "WHERE id=%s AND role='Candidate' RETURNING id",
            (candidate_id,),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')

def set_candidate_temporary_password(actor, candidate_id, temporary_password):
    if len(temporary_password) < 6:
        raise ValueError('Temporary password must be at least 6 characters.')
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        candidate = c.execute(
            "UPDATE users SET password=%s WHERE id=%s AND role='Candidate' RETURNING id",
            (password_hash(temporary_password), candidate_id),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')


def candidate_accounts(actor):
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        return [dict(row) for row in c.execute(
            "SELECT id,username,name,email,candidate_role,test_date,test_suspension_allowed,project_assignment,scheduled_discipline,invitation_sent_at,discipline,iqama_no,employee_no,mobile_no,previous_schedules, "
            "CASE WHEN EXISTS (SELECT 1 FROM submissions s WHERE s.user_id=users.id) THEN 'Complete' ELSE 'Incomplete' END AS assessment_completion_status "
            "FROM users WHERE role='Candidate' ORDER BY test_date NULLS LAST, name"
        )]

def update_candidate_details(actor, candidate_id, name, email, iqama_no, employee_no, mobile_no):
    email = validate_email_address(email, 'Candidate email')
    with connection() as c:
        require(c, actor, ('Admin',))
        updated = c.execute(
            "UPDATE users SET name=%s, email=%s, iqama_no=%s, employee_no=%s, mobile_no=%s "
            "WHERE id=%s AND role='Candidate' RETURNING id",
            (name.strip(), email.strip().lower(), iqama_no.strip(), employee_no.strip(), mobile_no.strip(), candidate_id),
        ).fetchone()
        if not updated:
            raise ValueError('Candidate account not found.')

def get_projects(actor):
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer', 'Candidate'))
        return [row['name'] for row in c.execute("SELECT name FROM projects ORDER BY name").fetchall()]

def assessment_settings(actor):
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer', 'Candidate'))
        settings = {}
        for row in c.execute('SELECT question_type, question_count, max_points FROM assessment_settings'):
            settings[row['question_type']] = row['question_count']
            settings[f"{row['question_type']}_points"] = row['max_points']
        return settings

def update_assessment_settings(actor, settings):
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        kinds = set(QUESTION_TYPES)
        expected = kinds | {f'{kind}_points' for kind in kinds}
        if set(settings) != expected:
            raise ValueError('Assessment settings are incomplete.')
        if any(not isinstance(settings[kind], int) or not 1 <= settings[kind] <= 100 for kind in kinds):
            raise ValueError('Each question count must be a whole number from 1 to 100.')
        if any(not isinstance(settings[f'{kind}_points'], (int, float)) or not 1 <= settings[f'{kind}_points'] <= 10 for kind in kinds):
            raise ValueError('Each point rubric must be between 1 and 10 points.')
        c.cursor().executemany('UPDATE assessment_settings SET question_count=%s, max_points=%s WHERE question_type=%s', [(settings[kind], settings[f'{kind}_points'], kind) for kind in kinds])

def add_project(actor, name):
    name = str(name).strip()
    if not name:
        raise ValueError('Project name cannot be empty.')
    with connection() as c:
        require(c, actor, ('Admin',))
        try:
            c.execute("INSERT INTO projects (name) VALUES (%s)", (name,))
        except psycopg.errors.UniqueViolation:
            raise ValueError('Project already exists.')

def delete_project(actor, name):
    with connection() as c:
        require(c, actor, ('Admin',))
        c.execute("DELETE FROM projects WHERE name=%s", (name,))

def update_staff_projects(actor, staff_id, projects):
    with connection() as c:
        require(c, actor, ('Admin',))
        staff = c.execute("SELECT role FROM users WHERE id=%s", (staff_id,)).fetchone()
        if not staff or staff['role'] not in ('Reviewer', 'Admin'):
            raise ValueError('Invalid staff account.')
        c.execute("UPDATE users SET assigned_projects=%s WHERE id=%s", (list(projects), staff_id))


def update_reviewer_disciplines(actor, reviewer_id, disciplines):
    assignments = list(dict.fromkeys(str(item).strip() for item in disciplines if str(item).strip()))
    if not assignments:
        raise ValueError('Assign at least one discipline to the Reviewer.')
    with connection() as c:
        require(c, actor, ('Admin',))
        reviewer = c.execute(
            "UPDATE users SET assigned_disciplines=%s WHERE id=%s AND role='Reviewer' RETURNING id",
            (assignments, reviewer_id),
        ).fetchone()
        if not reviewer:
            raise ValueError('Reviewer account not found.')

def update_reviewer_email(actor, reviewer_id, email):
    email = validate_email_address(email, 'Reviewer email')
    email = email.strip().lower()
    if not email or '@' not in email or email.startswith('@') or email.endswith('@'):
        raise ValueError('Enter a valid Reviewer email address.')
    with connection() as c:
        require(c, actor, ('Admin',))
        reviewer = c.execute(
            "UPDATE users SET email=%s WHERE id=%s AND role='Reviewer' RETURNING id",
            (email, reviewer_id),
        ).fetchone()
        if not reviewer:
            raise ValueError('Reviewer account not found.')

def set_reviewer_temporary_password(actor, reviewer_id, temporary_password):
    if len(temporary_password) < 6:
        raise ValueError('Temporary password must be at least 6 characters.')
    with connection() as c:
        require(c, actor, ('Admin',))
        reviewer = c.execute(
            "UPDATE users SET password=%s WHERE id=%s AND role='Reviewer' RETURNING id",
            (password_hash(temporary_password), reviewer_id),
        ).fetchone()
        if not reviewer:
            raise ValueError('Reviewer account not found.')


def staff_accounts(actor):
    with connection() as c:
        require(c, actor, ('Admin',))
        return [dict(row) for row in c.execute(
            "SELECT id,username,name,email,role,assigned_projects,assigned_disciplines FROM users WHERE role IN ('Reviewer', 'Admin') ORDER BY role, name"
        )]

def delete_user(actor, user_id):
    with connection() as c:
        require(c, actor, ('Admin',))
        target_user = c.execute('SELECT id, role FROM users WHERE id=%s', (user_id,)).fetchone()
        if not target_user:
            raise ValueError('Account not found.')
        if target_user['id'] == actor:
            raise ValueError('Cannot delete your own account.')
        
        if target_user['role'] == 'Candidate':
            verification = c.execute(
                'SELECT 1 FROM employment_verifications WHERE candidate_user_id=%s LIMIT 1',
                (user_id,),
            ).fetchone()
            if verification:
                raise ValueError(
                    'This candidate has employment verification history and cannot be deleted.'
                )
            submissions_to_delete = c.execute('SELECT id FROM submissions WHERE user_id=%s', (user_id,)).fetchall()
            if submissions_to_delete:
                sub_ids = [s['id'] for s in submissions_to_delete]
                c.execute('DELETE FROM answers WHERE submission_id = ANY(%s)', (sub_ids,))
                c.execute('DELETE FROM submissions WHERE id = ANY(%s)', (sub_ids,))
        
        elif target_user['role'] in ('Reviewer', 'Admin'):
            c.execute('UPDATE submissions SET reviewer_id=NULL WHERE reviewer_id=%s', (user_id,))
            
        c.execute('DELETE FROM users WHERE id=%s', (user_id,))

def update_candidate_schedule(
    actor, candidate_id, test_date, project_assignment, scheduled_discipline,
    candidate_role=None, test_suspension_allowed=False,
):
    if not test_date:
        raise ValueError('Candidate test date is required.')
    scheduled_discipline = str(scheduled_discipline or '').strip()
    candidate_role = candidate_role or default_candidate_role(scheduled_discipline)
    if not is_valid_candidate_role(scheduled_discipline, candidate_role):
        raise ValueError('Select a candidate role valid for the scheduled discipline.')
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        c.execute('SELECT pg_advisory_xact_lock(%s)', (candidate_id,))
        if not project_assignment or not str(project_assignment).strip() or not scheduled_discipline:
            raise ValueError('Candidate Discipline and Project Assignment are required.')
        current_user = c.execute("SELECT username, name, email, test_date, project_assignment, scheduled_discipline, discipline, previous_schedules FROM users WHERE id=%s", (candidate_id,)).fetchone()
        if not current_user:
            raise ValueError('Candidate account not found.')
        
        history = current_user.get('previous_schedules') or []
        if current_user['test_date'] and str(current_user['test_date']) != str(test_date):
            history.append({
                'test_date': str(current_user['test_date']),
                'project_assignment': current_user.get('project_assignment', ''),
                'discipline': current_user.get('scheduled_discipline') or current_user.get('discipline', ''),
                'scheduled_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            })
            
        username = current_user.get('username')
        if not username:
            username_base = _automatic_candidate_username(current_user['name'], candidate_id)
            username = username_base
            suffix = 1
            while c.execute(
                'SELECT 1 FROM users WHERE username=%s LIMIT 1', (username,)
            ).fetchone():
                username = f'{username_base}-{suffix}'
                suffix += 1
        updated = c.execute(
            "UPDATE users SET username=%s, test_date=%s, project_assignment=%s, scheduled_discipline=%s, candidate_role=%s, test_suspension_allowed=%s, previous_schedules=%s::jsonb, invitation_sent_at=NULL WHERE id=%s AND role='Candidate' RETURNING username",
            (username, test_date, str(project_assignment).strip(), scheduled_discipline, candidate_role, bool(test_suspension_allowed), json.dumps(history), candidate_id),
        ).fetchone()
        if not updated:
            raise ValueError('Candidate account not found.')
        return updated['username']


def update_assessment_project(actor, submission_id, project_assignment):
    """Move one completed assessment without changing the candidate's schedule."""
    project_assignment = str(project_assignment or '').strip() or 'Unassigned'
    with connection() as c:
        user = require(c, actor, ('Admin', 'Reviewer'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        visible = c.execute("""
            SELECT s.id
            FROM submissions s
            LEFT JOIN users u ON u.id=s.user_id
            WHERE s.id=%s AND (
                %s='Admin'
                OR (%s='Reviewer' AND (
                    COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')='Unassigned'
                    OR ((cardinality(%s::text[])=0 OR COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')=ANY(%s::text[]))
                        AND ('All Disciplines'=ANY(%s::text[])
                             OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline)=ANY(%s::text[])))
                ))
            )
        """, (
            submission_id, user['role'], user['role'], assigned_projects,
            assigned_projects, assigned_disciplines, assigned_disciplines,
        )).fetchone()
        if not visible:
            raise ValueError('Assessment not found or unavailable.')
        if project_assignment != 'Unassigned':
            project = c.execute(
                'SELECT name FROM projects WHERE name=%s', (project_assignment,)
            ).fetchone()
            if not project:
                raise ValueError('Select a valid project assignment.')
            if user['role'] == 'Reviewer' and project_assignment not in assigned_projects:
                raise ValueError('You can only assign assessments to your assigned projects.')
        c.execute(
            'UPDATE submissions SET project_assignment=%s WHERE id=%s',
            (project_assignment, submission_id),
        )


def assessment_project_options(actor):
    """Return project choices available when reassigning a reviewed assessment."""
    with connection() as c:
        user = require(c, actor, ('Admin', 'Reviewer'))
        projects = [row['name'] for row in c.execute(
            'SELECT name FROM projects ORDER BY name'
        ).fetchall()]
        if user['role'] == 'Reviewer':
            assigned_projects = set(user.get('assigned_projects') or [])
            projects = [project for project in projects if project in assigned_projects]
        return projects

def remove_candidate_schedule(actor, candidate_id):
    """Remove an incomplete schedule and any unsubmitted draft without deleting the account."""
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        candidate = c.execute(
            "SELECT id, name, test_date, scheduled_discipline, candidate_role, project_assignment "
            "FROM users WHERE id=%s AND role='Candidate' FOR UPDATE",
            (candidate_id,),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')
        has_submission = c.execute(
            'SELECT 1 FROM submissions WHERE user_id=%s LIMIT 1',
            (candidate_id,),
        ).fetchone()
        if has_submission:
            raise ValueError('Completed schedules cannot be deleted.')
        if not any(
            candidate.get(field)
            for field in ('test_date', 'scheduled_discipline', 'candidate_role', 'project_assignment')
        ):
            raise ValueError('This candidate does not have a schedule to delete.')
        c.execute(
            "UPDATE users SET test_date=NULL, project_assignment='', scheduled_discipline='', "
            "candidate_role='', test_suspension_allowed=FALSE, invitation_sent_at=NULL, "
            "active_login_token=NULL WHERE id=%s AND role='Candidate'",
            (candidate_id,),
        )
        c.execute('DELETE FROM assessment_drafts WHERE user_id=%s', (candidate_id,))
        return candidate['name']

def questions(discipline=None, include_inactive=False):
    conditions = []
    params = []
    if not include_inactive:
        conditions.append("q.active = 1")
    if discipline is not None:
        conditions.append("q.discipline = %s")
        params.append(discipline)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    query = f'''
        SELECT q.*, EXISTS(SELECT 1 FROM answers a WHERE a.question_id = q.id) as is_used
        FROM questions q
        {where_clause}
        ORDER BY q.discipline, q.id
    '''
    with connection() as c:
        rows = c.execute(query, params).fetchall()
    result_rows = []
    for q in rows:
        d = dict(q)
        if not d.get('candidate_role') or d.get('candidate_role') == 'All':
            d['candidate_role'] = default_candidate_role(d['discipline'])
        result_rows.append(d)
    return result_rows


def question_counts():
    """Return active question counts grouped by discipline."""
    with connection() as c:
        rows = c.execute(
            "SELECT discipline, COUNT(*) AS question_count "
            "FROM questions WHERE active=1 GROUP BY discipline ORDER BY discipline"
        ).fetchall()
    return {row['discipline']: row['question_count'] for row in rows}


def question_count(discipline=None, question_type=None, candidate_role=None):
    """Return the active question count for the selected filters."""
    if question_type is not None and question_type not in QUESTION_TYPES:
        raise ValueError('Invalid question type.')
    if candidate_role is not None and candidate_role not in ('Coordinator', 'Inspector', 'Specialist', 'Supervisor'):
        raise ValueError('Invalid candidate role.')
    if discipline is not None and candidate_role and not is_valid_candidate_role(discipline, candidate_role):
        raise ValueError('Candidate role is not available for the selected discipline.')
    conditions = ['active=1']
    params = []
    if discipline is not None:
        conditions.append('discipline=%s')
        params.append(discipline)
    if question_type:
        conditions.append('q_type=%s')
        params.append(question_type)
    if candidate_role:
        if candidate_role == 'Coordinator':
            conditions.append("(candidate_role = %s OR (candidate_role IN ('All', '') AND discipline = 'NDT QC'))")
        elif candidate_role == 'Specialist':
            conditions.append("(candidate_role = %s OR (candidate_role IN ('All', '') AND discipline = 'PQCS'))")
        elif candidate_role == 'Inspector':
            conditions.append("(candidate_role = %s OR (candidate_role IN ('All', '') AND discipline <> 'NDT QC' AND discipline <> 'PQCS'))")
        else:
            conditions.append('candidate_role = %s')
        params.append(candidate_role)
    with connection() as c:
        return c.execute(
            f"SELECT COUNT(*) AS question_count FROM questions WHERE {' AND '.join(conditions)}",
            params,
        ).fetchone()['question_count']


def question_page(discipline=None, question_type=None, limit=20, offset=0, candidate_role=None):
    """Return one filtered page of active questions and its total row count."""
    if question_type is not None and question_type not in QUESTION_TYPES:
        raise ValueError('Invalid question type.')
    if candidate_role is not None and candidate_role not in ('Coordinator', 'Inspector', 'Specialist', 'Supervisor'):
        raise ValueError('Invalid candidate role.')
    if discipline is not None and candidate_role and not is_valid_candidate_role(discipline, candidate_role):
        raise ValueError('Candidate role is not available for the selected discipline.')
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    conditions = ['q.active=1']
    params = []
    if discipline is not None:
        conditions.append('q.discipline=%s')
        params.append(discipline)
    if question_type:
        conditions.append('q.q_type=%s')
        params.append(question_type)
    if candidate_role:
        if candidate_role == 'Coordinator':
            conditions.append("(q.candidate_role = %s OR (q.candidate_role IN ('All', '') AND q.discipline = 'NDT QC'))")
        elif candidate_role == 'Specialist':
            conditions.append("(q.candidate_role = %s OR (q.candidate_role IN ('All', '') AND q.discipline = 'PQCS'))")
        elif candidate_role == 'Inspector':
            conditions.append("(q.candidate_role = %s OR (q.candidate_role IN ('All', '') AND q.discipline <> 'NDT QC' AND q.discipline <> 'PQCS'))")
        else:
            conditions.append('q.candidate_role = %s')
        params.append(candidate_role)
    where_clause = ' AND '.join(conditions)
    with connection() as c:
        total = c.execute(
            f'SELECT COUNT(*) AS question_count FROM questions q WHERE {where_clause}',
            params,
        ).fetchone()['question_count']
        rows = c.execute(
            f'''SELECT q.*, EXISTS(
                    SELECT 1 FROM answers a WHERE a.question_id=q.id
                ) AS is_used
                FROM questions q
                WHERE {where_clause}
                ORDER BY q.discipline, q.id
                LIMIT %s OFFSET %s''',
            [*params, limit, offset],
        ).fetchall()
    result_rows = []
    for row in rows:
        d = dict(row)
        if not d.get('candidate_role') or d.get('candidate_role') == 'All':
            d['candidate_role'] = default_candidate_role(d['discipline'])
        result_rows.append(d)
    return total, result_rows

def disciplines():
    with connection() as c:
        rows = c.execute('SELECT DISTINCT discipline FROM questions ORDER BY discipline').fetchall()
    return sorted(set(STARTER_DISCIPLINES) | {row['discipline'] for row in rows})

def add_question(actor, discipline, kind, prompt, options, correct, rubric, subject='General', topic='General', difficulty='moderate'):
    question = _validate_question(discipline, kind, prompt, options, correct, rubric, subject=subject, topic_group=topic, difficulty=difficulty, candidate_role=default_candidate_role(discipline))
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        _insert_question(c, question)

def _validate_question(discipline, kind, prompt, options, correct, rubric, subject='General', sub_subject='General', is_scored=True, difficulty='moderate', topic_group='General', delivery_stage='standard', candidate_role=None):
    discipline = discipline.strip()
    candidate_role = normalize_candidate_role(discipline, candidate_role)
    options = [v.strip() for v in options if v.strip()]
    if not discipline.strip() or not prompt.strip():
        raise ValueError('Discipline and question are required.')
    if kind not in QUESTION_TYPES:
        raise ValueError('Invalid question type.')
    if kind == 'mcq' and (len(options) < 2 or len(set(options)) != len(options) or correct not in options):
        raise ValueError('Provide unique options and an exact matching correct answer.')
    if kind in REVIEWER_SCORED_TYPES and not rubric.strip():
        raise ValueError('Essay and Oral-Practical questions require a scoring rubric.')
    if difficulty not in ('easy', 'moderate', 'difficult'):
        raise ValueError('Difficulty must be easy, moderate, or difficult.')
    if delivery_stage not in ('standard', 'oral_opening') or (delivery_stage == 'oral_opening' and (kind != 'oral_practical' or is_scored)):
        raise ValueError('Oral opening questions must be non-scored Oral-Practical questions.')
    if not is_valid_candidate_role(discipline, candidate_role):
        raise ValueError('Candidate role must be valid for the selected discipline.')
    points = 1 if kind == 'mcq' else 10
    return (discipline.strip(), kind, prompt.strip(), options, correct.strip(), rubric.strip(), points, subject.strip() or 'General', sub_subject.strip() or 'General', bool(is_scored), difficulty, topic_group.strip() or 'General', delivery_stage, candidate_role)

def _insert_question(connection, question):
    values = list(question) + ['General', 'General', True, 'moderate', 'General', 'standard', default_candidate_role(question[0])]
    discipline, kind, prompt, options, correct, rubric, points, subject, sub_subject, is_scored, difficulty, topic_group, delivery_stage, candidate_role = values[:14]
    existing = connection.execute('SELECT id FROM questions WHERE discipline=%s AND q_type=%s AND question_text=%s', (discipline, kind, prompt)).fetchone()
    if existing:
        raise ValueError('Duplicate question found.')
    connection.execute('INSERT INTO questions(discipline,q_type,question_text,options,correct_answer,rubric,max_points,subject,sub_subject,is_scored,difficulty,topic_group,delivery_stage,candidate_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                       (discipline, kind, prompt, json.dumps(options) if kind == 'mcq' else None,
                        correct if kind == 'mcq' else None, rubric, points, subject, sub_subject, is_scored, difficulty, topic_group, delivery_stage, candidate_role))

def add_questions(actor, parse_results, progress_callback=None):
    with connection() as c:
        require(c, actor, ('Admin', 'Reviewer'))
        total = len(parse_results)
        for i, result in enumerate(parse_results):
            if progress_callback:
                progress_callback(i + 1, total)
            if not result['success']:
                continue
            q = result['question']
            try:
                with c.transaction():
                    validated = _validate_question(q['discipline'], q['kind'], q['prompt'], q['options'], q['correct'], q['rubric'], q.get('subject'), q.get('sub_subject'), q.get('is_scored', True), q.get('difficulty'), q.get('topic_group'), q.get('delivery_stage'), q.get('candidate_role') or default_candidate_role(q['discipline']))
                    _insert_question(c, validated)
            except (ValueError, psycopg.Error) as e:
                result['success'] = False
                result['error'] = str(e).splitlines()[0]
    return parse_results

def autogenerate_questions(actor, discipline, kind, count, progress_callback=None):
    if not isinstance(count, int) or not (1 <= count <= 500):
        raise ValueError('Count must be between 1 and 500.')
    if kind not in QUESTION_TYPES:
        raise ValueError('Invalid question type.')
    with connection() as c:
        require(c, actor, ('Admin',))
        existing_count = c.execute("SELECT COUNT(*) as cnt FROM questions WHERE discipline=%s AND q_type=%s AND question_text LIKE 'Auto-generated %'", (discipline, kind)).fetchone()['cnt']
        questions_to_insert = []
        for i in range(existing_count + 1, existing_count + count + 1):
            unique_id = secrets.token_hex(4)
            prompt = f"Auto-generated {kind.upper()} Question {i} for {discipline} ({unique_id})"
            if kind == 'mcq':
                questions_to_insert.append((discipline, kind, prompt, ['Option A', 'Option B'], 'Option A', '', 1))
            else:
                questions_to_insert.append((discipline, kind, prompt, [], '', 'Award points for any reasonable answer.', 10))
        for i, q in enumerate(questions_to_insert):
            if progress_callback:
                progress_callback(i + 1, count)
            try:
                _insert_question(c, q)
            except ValueError:
                pass

def set_active(actor, question_id, active):
    with connection() as c:
        require(c, actor, ('Admin',))
        c.execute('UPDATE questions SET active=%s WHERE id=%s', (int(active), question_id))

def delete_question(actor, question_id, force=False):
    with connection() as c:
        require(c, actor, ('Admin',))
        is_used = c.execute('SELECT 1 FROM answers WHERE question_id=%s', (question_id,)).fetchone()
        if is_used:
            if not force:
                raise ValueError('Cannot delete a question that has been answered by a candidate.')
            
            # Cascade delete the candidate submissions that used this question
            submissions_to_delete = c.execute('SELECT submission_id FROM answers WHERE question_id=%s', (question_id,)).fetchall()
            if submissions_to_delete:
                sub_ids = [s['submission_id'] for s in submissions_to_delete]
                c.execute('DELETE FROM answers WHERE submission_id = ANY(%s)', (sub_ids,))
                c.execute('DELETE FROM submissions WHERE id = ANY(%s)', (sub_ids,))

        c.execute('DELETE FROM questions WHERE id=%s', (question_id,))

def _archive_question_rows_for_wipe(c, question_ids, progress_callback=None, total=0):
    """Archive used questions and re-point answers to their archived record."""
    if not question_ids:
        return {}
    rows = c.execute('SELECT * FROM questions WHERE id = ANY(%s) ORDER BY id', (question_ids,)).fetchall()
    archive_map = {}
    for index, row in enumerate(rows, 1):
        archived_id = c.execute(
            """
            INSERT INTO archived_questions(
                source_question_id, discipline, q_type, question_text, options, correct_answer, rubric,
                max_points, active, subject, sub_subject, is_scored, difficulty, topic_group, delivery_stage, candidate_role
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            (
                row['id'], row['discipline'], row['q_type'], row['question_text'], row['options'], row['correct_answer'],
                row['rubric'], row['max_points'], row['active'], row['subject'], row['sub_subject'], row['is_scored'],
                row['difficulty'], row['topic_group'], row['delivery_stage'], row['candidate_role'],
            ),
        ).fetchone()['id']
        archive_map[row['id']] = archived_id
        if progress_callback:
            progress_callback(index, total, f"Archiving used questions: {index} of {total}...")
    for original_id, archive_id in archive_map.items():
        c.execute('UPDATE answers SET question_id=%s WHERE question_id=%s', (archive_id, original_id))
    c.execute('DELETE FROM questions WHERE id = ANY(%s)', (list(archive_map),))
    return archive_map


def wipe_questions(actor, discipline=None, candidate_role=None, progress_callback=None):
    """Remove active bank entries and archive only the questions already used in submissions."""
    with connection() as c:
        require(c, actor, ('Admin',))
        conditions = []
        joined_conditions = []
        params = []
        if discipline and discipline != 'All Disciplines':
            conditions.append('discipline = %s')
            joined_conditions.append('q.discipline = %s')
            params.append(discipline)
        if candidate_role and candidate_role != 'All Roles':
            if candidate_role not in ('Coordinator', 'Inspector', 'Specialist', 'Supervisor'):
                raise ValueError('Invalid candidate role.')
            if candidate_role in ('Coordinator', 'Inspector', 'Specialist'):
                if candidate_role == 'Coordinator':
                    conditions.append("(candidate_role = 'Coordinator' OR (candidate_role IN ('All', '') AND discipline = 'NDT QC'))")
                    joined_conditions.append("(q.candidate_role = 'Coordinator' OR (q.candidate_role IN ('All', '') AND q.discipline = 'NDT QC'))")
                elif candidate_role == 'Specialist':
                    conditions.append("(candidate_role = 'Specialist' OR (candidate_role IN ('All', '') AND discipline = 'PQCS'))")
                    joined_conditions.append("(q.candidate_role = 'Specialist' OR (q.candidate_role IN ('All', '') AND q.discipline = 'PQCS'))")
                else:
                    conditions.append("(candidate_role = 'Inspector' OR (candidate_role IN ('All', '') AND discipline <> 'NDT QC' AND discipline <> 'PQCS'))")
                    joined_conditions.append("(q.candidate_role = 'Inspector' OR (q.candidate_role IN ('All', '') AND q.discipline <> 'NDT QC' AND q.discipline <> 'PQCS'))")
            else:
                conditions.append('candidate_role = %s')
                joined_conditions.append('q.candidate_role = %s')
                params.append(candidate_role)
            
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        q_where = f"WHERE {' AND '.join(joined_conditions)}" if joined_conditions else ""
        
        all_question_ids = [row['id'] for row in c.execute(f'SELECT id FROM questions {where} ORDER BY id', params).fetchall()]
        total = len(all_question_ids)
        if total == 0:
            if progress_callback:
                progress_callback(0, 0, "No questions match the selected criteria for wipe.")
            return

        if progress_callback:
            progress_callback(0, total, "Preparing question bank wipe...")
            
        question_ids = [row['id'] for row in c.execute(f'SELECT DISTINCT q.id FROM questions q JOIN answers a ON a.question_id = q.id {q_where} ORDER BY q.id', params).fetchall()]
        if question_ids:
            _archive_question_rows_for_wipe(c, question_ids, progress_callback, total)
            
        remaining_ids = [row['id'] for row in c.execute(f'SELECT id FROM questions {where} ORDER BY id', params).fetchall()]
        if remaining_ids:
            if progress_callback:
                progress_callback(total - len(remaining_ids), total, "Removing unanswered questions...")
            c.execute('DELETE FROM questions WHERE id = ANY(%s)', (remaining_ids,))
            
        if progress_callback:
            progress_callback(total, total, "Question bank wipe complete.")


def wipe_archived_questions(actor, progress_callback=None):
    """Permanently remove archived question records and any submissions that still reference them."""
    with connection() as c:
        require(c, actor, ('Admin',))
        archived_question_ids = [row['id'] for row in c.execute('SELECT id FROM archived_questions ORDER BY id').fetchall()]
        archived_in_questions = [row['id'] for row in c.execute('SELECT id FROM questions WHERE active=0 ORDER BY id').fetchall()]
        all_archived_ids = list(dict.fromkeys(archived_question_ids + archived_in_questions))
        total = len(all_archived_ids)
        if not all_archived_ids:
            return 0
        if progress_callback:
            progress_callback(0, total)
        submission_ids = [
            row['submission_id']
            for row in c.execute(
                'SELECT DISTINCT submission_id FROM answers WHERE question_id = ANY(%s)',
                (all_archived_ids,),
            ).fetchall()
        ]
        if submission_ids:
            c.execute('DELETE FROM answers WHERE submission_id = ANY(%s)', (submission_ids,))
            c.execute('DELETE FROM submissions WHERE id = ANY(%s)', (submission_ids,))
        if archived_in_questions:
            c.execute('DELETE FROM questions WHERE id = ANY(%s)', (archived_in_questions,))
        if archived_question_ids:
            c.execute('DELETE FROM archived_questions WHERE id = ANY(%s)', (archived_question_ids,))
        if progress_callback:
            progress_callback(total, total)
        return total

def submit(actor, discipline, responses, token, candidate_details=None, question_ids=None, point_settings=None, expected_counts=None):
    if not isinstance(token, str) or not token.strip():
        raise ValueError('A submission reference is required.')
    with connection() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (token,))
        user = require(c, actor, ('Candidate',))
        existing = c.execute('SELECT id,user_id FROM submissions WHERE token=%s', (token,)).fetchone()
        if existing:
            if existing['user_id'] != actor:
                raise ValueError('Invalid submission reference.')
            return existing['id']
        if question_ids is None:
            qs = c.execute('SELECT * FROM questions WHERE discipline=%s AND active=1 ORDER BY id FOR SHARE', (discipline,)).fetchall()
        else:
            if len(question_ids) != len(set(question_ids)):
                raise ValueError('The assessment contains duplicate questions.')
            qs = c.execute('SELECT * FROM questions WHERE discipline=%s AND active=1 AND id=ANY(%s) ORDER BY id FOR SHARE', (discipline, list(question_ids))).fetchall()
        type_order = {kind: index for index, kind in enumerate(QUESTION_TYPES)}
        id_order = {qid: index for index, qid in enumerate(question_ids or ())}
        qs = sorted(qs, key=lambda q: (type_order.get(q['q_type'], len(QUESTION_TYPES)), id_order.get(q['id'], q['id'])))
        if point_settings:
            qs = [dict(q, max_points=(1 if q['q_type'] == 'mcq' else point_settings.get(q['q_type'], q['max_points']))) for q in qs]
        candidate_question_ids = {q['id'] for q in qs if q['q_type'] != 'oral_practical'}
        if not qs or set(responses) != candidate_question_ids:
            raise ValueError('The question set changed. Reload the assessment before submitting.')
        if question_ids is not None:
            settings = expected_counts
            counts = {kind: sum(q['q_type'] == kind for q in qs) for kind in QUESTION_TYPES}
            if settings is not None and counts != settings:
                raise ValueError('The assessment question counts do not match the settings used when this assessment started.')
        candidate_qs = [q for q in qs if q['q_type'] != 'oral_practical']
        if not any(isinstance(responses.get(q['id']), str) and responses.get(q['id'], '').strip() for q in candidate_qs):
            raise ValueError('Answer every question (maximum 20,000 characters per answer).')
        for q in qs:
            answer = responses.get(q['id'], '')
            if q['q_type'] == 'oral_practical':
                continue
            if not isinstance(answer, str) or len(answer) > 20000:
                raise ValueError('Answer every question (maximum 20,000 characters per answer).')
            if q['q_type'] == 'mcq' and answer and not answer.startswith('[') and answer not in json.loads(q['options']):
                raise ValueError('Choose a valid option for every MCQ.')
        details = candidate_details or {}
        candidate_name = str(details.get('name', user['name'])).strip()
        if not candidate_name:
            raise ValueError('Candidate name is required.')
        status = 'Pending Review' if any(q['q_type'] in REVIEWER_SCORED_TYPES for q in qs) else 'Graded'
        project_assignment = str(user.get('project_assignment') or '').strip()
        max_points = sum(1 if q['q_type'] == 'mcq' else min(q['max_points'], 10) for q in qs)
        maxima = {kind: sum(1 if q['q_type'] == 'mcq' else min(q['max_points'], 10) for q in qs if q['q_type'] == kind) for kind in QUESTION_TYPES}
        
        acc = c.execute("SELECT id FROM confidentiality_acceptances WHERE user_id = %s", (actor,)).fetchone()
        acc_id = acc['id'] if acc else None
        
        sid = c.execute("INSERT INTO submissions(designation,max_possible_points,mcq_max,essay_max,oral_practical_max,status,user_id,token,created_at,confidentiality_acceptance_id,project_assignment) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,%s,%s) RETURNING id",
                        (str(details.get('designation', '')).strip(), max_points, maxima['mcq'], maxima['essay'], maxima['oral_practical'], status, actor, token, acc_id, project_assignment)).fetchone()['id']
        answer_rows = []
        for q in qs:
            score = q['max_points'] if q['q_type'] == 'mcq' and responses[q['id']] == q['correct_answer'] else 0
            submitted_answer = responses.get(q['id']) or ''
            answer_rows.append(
                (sid, q['id'], submitted_answer, score, json.dumps(dict(q)))
            )
        c.cursor().executemany(
            'INSERT INTO answers(submission_id,question_id,submitted_answer,awarded_score,snapshot) VALUES (%s,%s,%s,%s,%s)',
            answer_rows,
        )
        c.execute(
            "UPDATE users SET test_date=NULL, username=NULL, password=%s, active_login_token=NULL "
            "WHERE id=%s AND role='Candidate'",
            (password_hash(secrets.token_urlsafe(32)), actor),
        )
        return sid


def submit_candidate_draft(actor, candidate_id):
    """Allow an Admin to recover and submit a Candidate's saved assessment."""
    with connection() as c:
        require(c, actor, ('Admin',))
        require(c, candidate_id, ('Candidate',))
        row = c.execute(
            'SELECT payload FROM assessment_drafts WHERE user_id=%s FOR UPDATE',
            (candidate_id,),
        ).fetchone()
        if not row:
            raise ValueError('No saved assessment answers were found for this candidate.')
        payload = row['payload']
        payload = payload if isinstance(payload, dict) else json.loads(payload)

        try:
            token = payload['attempt_token']
            discipline = payload['assessment_discipline']
            mcq_ids = list(payload['assessment_mcq_ids'])
            essay_ids = list(payload['assessment_essay_ids'])
            reviewer_ids = list(payload.get('assessment_reviewer_ids', []))
        except (KeyError, TypeError, ValueError):
            raise ValueError('The saved assessment is incomplete and cannot be submitted.') from None

        raw_responses = payload.get('assessment_responses', {})
        if not isinstance(raw_responses, dict):
            raise ValueError('The saved assessment answers are invalid and cannot be submitted.')
        responses = {int(question_id): answer for question_id, answer in raw_responses.items()}
        for question_id in mcq_ids + essay_ids:
            answer = responses.get(int(question_id))
            if not isinstance(answer, str) or not answer.strip():
                responses[int(question_id)] = '[Unanswered]'
        details = payload.get('candidate_details') or {}
        expected_counts = payload.get('assessment_counts')

    settings = assessment_settings(actor)
    point_settings = {
        kind: settings[f'{kind}_points'] for kind in QUESTION_TYPES
    }
    submission_id = submit(
        candidate_id,
        discipline,
        responses,
        token,
        details,
        mcq_ids + essay_ids + reviewer_ids,
        point_settings=point_settings,
        expected_counts=expected_counts,
    )
    with connection() as c:
        require(c, actor, ('Admin',))
        c.execute('DELETE FROM assessment_drafts WHERE user_id=%s', (candidate_id,))
    return submission_id


def issue_candidate_retest(actor, candidate_id, test_date):
    """Delete previous results and drafts, then schedule a fresh candidate attempt."""
    if not isinstance(test_date, date) or test_date < date.today():
        raise ValueError('Retest date must be today or a future date.')
    with connection() as c:
        require(c, actor, ('Admin',))
        candidate = c.execute(
            "SELECT id FROM users WHERE id=%s AND role='Candidate' FOR UPDATE",
            (candidate_id,),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')
        submissions = c.execute(
            'SELECT id FROM submissions WHERE user_id=%s FOR UPDATE', (candidate_id,)
        ).fetchall()
        if not submissions:
            raise ValueError('A previous submission is required to issue a retest.')
        submission_ids = [row['id'] for row in submissions]
        c.execute('DELETE FROM answers WHERE submission_id = ANY(%s)', (submission_ids,))
        c.execute('DELETE FROM submissions WHERE id = ANY(%s)', (submission_ids,))
        c.execute('DELETE FROM assessment_drafts WHERE user_id=%s', (candidate_id,))
        c.execute(
            "UPDATE users SET test_date=%s, invitation_sent_at=NULL, active_login_token=NULL "
            "WHERE id=%s",
            (test_date, candidate_id),
        )


def assessment_draft(actor):
    with connection() as c:
        require(c, actor, ('Candidate',))
        row = c.execute('SELECT payload FROM assessment_drafts WHERE user_id=%s', (actor,)).fetchone()
        if not row:
            return None
        payload = row['payload']
        return payload if isinstance(payload, dict) else json.loads(payload)


def assessment_drafts_for_review(actor):
    """List saved candidate drafts visible to a Reviewer or Admin."""
    with connection() as c:
        user = require(c, actor, ('Reviewer', 'Admin'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        rows = c.execute("""
            SELECT u.id AS candidate_id, u.name AS candidate_name,
                   COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline) AS discipline,
                   d.payload, d.updated_at
            FROM assessment_drafts d
            JOIN users u ON u.id=d.user_id
            WHERE u.role='Candidate'
              AND (
                  %s='Admin'
                  OR (%s='Reviewer' AND (
                      COALESCE(NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')='Unassigned'
                      OR ((cardinality(%s::text[])=0 OR u.project_assignment=ANY(%s::text[]))
                          AND ('All Disciplines'=ANY(%s::text[])
                               OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline)=ANY(%s::text[])))
                  ))
              )
            ORDER BY d.updated_at DESC
        """, (user['role'], user['role'], assigned_projects, assigned_projects,
              assigned_disciplines, assigned_disciplines)).fetchall()
    return [dict(row) for row in rows]


def restart_candidate_assessment(actor, candidate_id):
    """Discard an unfinished attempt and require the Candidate to sign in again."""
    with connection() as c:
        require(c, actor, ('Admin',))
        candidate = c.execute(
            "SELECT id, name FROM users WHERE id=%s AND role='Candidate' FOR UPDATE",
            (candidate_id,),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')
        deleted = c.execute(
            'DELETE FROM assessment_drafts WHERE user_id=%s RETURNING user_id',
            (candidate_id,),
        ).fetchone()
        c.execute('UPDATE users SET active_login_token=NULL WHERE id=%s', (candidate_id,))
        return candidate['name'], bool(deleted)


def delete_candidate_assessment_draft(actor, candidate_id):
    """Backward-compatible alias for restarting an unfinished assessment."""
    candidate_name, deleted = restart_candidate_assessment(actor, candidate_id)
    return candidate_name if deleted else None


def save_assessment_draft(actor, payload):
    with connection() as c:
        require(c, actor, ('Candidate',))
        c.execute(
            """INSERT INTO assessment_drafts(user_id, payload, updated_at) VALUES (%s, %s::jsonb, CURRENT_TIMESTAMP)
               ON CONFLICT (user_id) DO UPDATE SET payload=EXCLUDED.payload, updated_at=CURRENT_TIMESTAMP""",
            (actor, json.dumps(payload, default=str)),
        )


def delete_assessment_draft(actor):
    with connection() as c:
        require(c, actor, ('Candidate',))
        c.execute('DELETE FROM assessment_drafts WHERE user_id=%s', (actor,))


def review_draft(actor, submission_id):
    """Return the saved in-progress grading draft for a submission, if any."""
    with connection() as c:
        require(c, actor, ('Reviewer', 'Admin'))
        row = c.execute(
            'SELECT payload, updated_at FROM review_drafts WHERE submission_id=%s',
            (submission_id,),
        ).fetchone()
        if not row:
            return None
        payload = row['payload']
        data = payload if isinstance(payload, dict) else json.loads(payload)
        return {'payload': data, 'updated_at': row['updated_at']}


def save_review_draft(actor, submission_id, payload):
    """Persist an in-progress grading draft for an ungraded submission."""
    with connection() as c:
        require(c, actor, ('Reviewer', 'Admin'))
        sub = c.execute('SELECT status FROM submissions WHERE id=%s', (submission_id,)).fetchone()
        if not sub or sub['status'] == 'Graded':
            return False
        c.execute(
            """INSERT INTO review_drafts(submission_id, reviewer_id, payload, updated_at)
               VALUES (%s, %s, %s::jsonb, CURRENT_TIMESTAMP)
               ON CONFLICT (submission_id) DO UPDATE
               SET reviewer_id=EXCLUDED.reviewer_id,
                   payload=EXCLUDED.payload,
                   updated_at=CURRENT_TIMESTAMP""",
            (submission_id, actor, json.dumps(payload, default=str)),
        )
        return True


def delete_review_draft(actor, submission_id):
    """Remove any saved in-progress grading draft for a submission."""
    with connection() as c:
        require(c, actor, ('Reviewer', 'Admin'))
        c.execute('DELETE FROM review_drafts WHERE submission_id=%s', (submission_id,))


def submissions(actor):
    with connection() as c:
        user = require(c, actor, ('Candidate', 'Reviewer', 'Admin'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        return [dict(r) for r in c.execute("""
            SELECT s.*, u.name AS candidate_name, u.email, u.username, u.iqama_no, u.employee_no,
                   COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline) AS discipline,
                   COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned') AS project_assignment,
                   u.test_date AS scheduled_test_date,
                   (s.created_at AT TIME ZONE 'Asia/Riyadh')::date AS exam_date,
                   CASE WHEN s.has_stored_scores THEN s.mcq_score ELSE calculated.mcq_score END AS calculated_mcq_score,
                   CASE WHEN s.has_stored_scores THEN s.essay_score ELSE calculated.essay_score END AS calculated_essay_score,
                   CASE WHEN s.has_stored_scores THEN s.oral_practical_score ELSE calculated.oral_practical_score END AS calculated_oral_practical_score,
                   CASE WHEN s.has_stored_scores THEN s.mcq_max ELSE calculated.mcq_max END AS calculated_mcq_max,
                   CASE WHEN s.has_stored_scores THEN s.essay_max ELSE calculated.essay_max END AS calculated_essay_max,
                   CASE WHEN s.has_stored_scores THEN s.oral_practical_max ELSE calculated.oral_practical_max END AS calculated_oral_practical_max,
                   ca.agreement_version AS conf_agreement_version,
                   ca.acceptance_time AS conf_acceptance_time
            FROM submissions s LEFT JOIN users u ON u.id=s.user_id
            LEFT JOIN confidentiality_acceptances ca ON ca.id = s.confidentiality_acceptance_id
            LEFT JOIN LATERAL (
                SELECT
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type' = 'mcq' THEN awarded_score ELSE 0 END), 0) AS mcq_score,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type' = 'essay' THEN awarded_score ELSE 0 END), 0) AS essay_score,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type' = 'oral_practical' THEN awarded_score ELSE 0 END), 0) AS oral_practical_score,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type' = 'mcq' THEN 1 ELSE 0 END), 0) AS mcq_max,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type' = 'essay' THEN LEAST((snapshot::json->>'max_points')::double precision, 10) ELSE 0 END), 0) AS essay_max,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type' = 'oral_practical' THEN LEAST((snapshot::json->>'max_points')::double precision, 10) ELSE 0 END), 0) AS oral_practical_max
                FROM answers
                WHERE answers.submission_id = s.id
            ) calculated ON TRUE
            WHERE s.user_id=%s OR %s = 'Admin'
               OR (%s = 'Reviewer' AND (
                    COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned') = 'Unassigned'
                    OR ((cardinality(%s::text[]) = 0 OR COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned') = ANY(%s::text[]))
                        AND ('All Disciplines' = ANY(%s::text[])
                             OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline) = ANY(%s::text[])))
               ))
            ORDER BY s.id DESC
        """, (actor, user['role'], user['role'], assigned_projects, assigned_projects,
              assigned_disciplines, assigned_disciplines))]


def submission_status_counts(actor):
    """Return visible submission counts without aggregating answer details."""
    with connection() as c:
        user = require(c, actor, ('Candidate', 'Reviewer', 'Admin'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        rows = c.execute("""
            SELECT s.status, COUNT(*) AS submission_count
            FROM submissions s
            LEFT JOIN users u ON u.id=s.user_id
            WHERE s.user_id=%s OR %s='Admin'
               OR (%s='Reviewer' AND (
                    COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')='Unassigned'
                    OR ((cardinality(%s::text[])=0 OR COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')=ANY(%s::text[]))
                        AND ('All Disciplines'=ANY(%s::text[])
                             OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline)=ANY(%s::text[])))
               ))
            GROUP BY s.status
        """, (actor, user['role'], user['role'], assigned_projects, assigned_projects,
              assigned_disciplines, assigned_disciplines)).fetchall()
    return {row['status']: row['submission_count'] for row in rows}


def submission_review_candidates(actor):
    """Return lightweight assessment choices visible to the reviewing user."""
    with connection() as c:
        user = require(c, actor, ('Candidate', 'Reviewer', 'Admin'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        return [dict(row) for row in c.execute("""
            SELECT s.id, s.status, u.name AS candidate_name,
                   COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned') AS project_assignment,
                   COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline) AS discipline,
                   (s.created_at AT TIME ZONE 'Asia/Riyadh')::date AS exam_date
            FROM submissions s
            LEFT JOIN users u ON u.id=s.user_id
            WHERE s.user_id=%s OR %s='Admin'
               OR (%s='Reviewer' AND (
                    COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')='Unassigned'
                    OR ((cardinality(%s::text[])=0 OR COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')=ANY(%s::text[]))
                        AND ('All Disciplines'=ANY(%s::text[])
                             OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline)=ANY(%s::text[])))
               ))
            ORDER BY s.id DESC
        """, (
            actor, user['role'], user['role'], assigned_projects, assigned_projects,
            assigned_disciplines, assigned_disciplines,
        ))]


EMPLOYMENT_VERIFICATION_STATUSES = (
    'Not checked', 'Pending', 'Verified', 'Adverse finding',
)


def employment_verification_candidates(actor):
    """Return candidate accounts and their latest verification for Admin management."""
    with connection() as c:
        require(c, actor, ('Admin',))
        return [dict(row) for row in c.execute("""
            SELECT u.id, u.name, u.username, u.employee_no, u.discipline,
                   verification.status, verification.verification_date,
                   verification.evidence_source, verification.notes,
                   verification.outcome, verification.recorded_by_name,
                   verification.created_at
            FROM users u
            LEFT JOIN LATERAL (
                SELECT status, verification_date, evidence_source, notes, outcome,
                       recorded_by_name, created_at
                FROM employment_verifications
                WHERE candidate_user_id=u.id
                ORDER BY id DESC
                LIMIT 1
            ) verification ON TRUE
            WHERE u.role='Candidate'
            ORDER BY u.name, u.id
        """)]


def employment_verification_history_for_candidate(actor, candidate_user_id):
    """Return a candidate's verification audit history to Admins."""
    with connection() as c:
        require(c, actor, ('Admin',))
        candidate = c.execute(
            "SELECT id FROM users WHERE id=%s AND role='Candidate'",
            (candidate_user_id,),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')
        return [dict(row) for row in c.execute("""
            SELECT id, status, verification_date, evidence_source, notes, outcome,
                   recorded_by_name, created_at
            FROM employment_verifications
            WHERE candidate_user_id=%s
            ORDER BY id DESC
        """, (candidate_user_id,))]


def record_employment_verification(
    actor, candidate_user_id, status, verification_date,
    evidence_source='', notes='', outcome='',
):
    """Append an employment verification audit entry. Only Admins may record findings."""
    if status not in EMPLOYMENT_VERIFICATION_STATUSES:
        raise ValueError('Choose a valid employment verification status.')
    if not isinstance(verification_date, date):
        raise ValueError('Enter a valid verification date.')
    evidence_source = str(evidence_source or '').strip()
    notes = str(notes or '').strip()
    outcome = str(outcome or '').strip()
    if len(evidence_source) > 1000 or len(notes) > 5000 or len(outcome) > 2000:
        raise ValueError('Evidence source, notes, or outcome exceeds the allowed length.')
    if status == 'Adverse finding' and not all((evidence_source, notes, outcome)):
        raise ValueError(
            'Adverse findings require an evidence source, review notes, and an outcome.'
        )

    with connection() as c:
        user = require(c, actor, ('Admin',))
        candidate = c.execute(
            "SELECT id FROM users WHERE id=%s AND role='Candidate'",
            (candidate_user_id,),
        ).fetchone()
        if not candidate:
            raise ValueError('Candidate account not found.')
        row = c.execute("""
            INSERT INTO employment_verifications (
                candidate_user_id, status, verification_date, evidence_source,
                notes, outcome, recorded_by, recorded_by_name
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            candidate_user_id, status, verification_date, evidence_source,
            notes, outcome, user['id'], user['name'],
        )).fetchone()
        if row is None:
            raise DatabaseError('Employment verification update was not recorded.')
        return row['id']


def employment_verification_history_for_assessment(actor, submission_id):
    """Return verification history only when the actor can review the assessment."""
    with connection() as c:
        user = require(c, actor, ('Reviewer', 'Admin'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        candidate = c.execute("""
            SELECT s.user_id
            FROM submissions s
            LEFT JOIN users u ON u.id=s.user_id
            WHERE s.id=%s AND (
                %s='Admin' OR (
                    %s='Reviewer' AND (
                        COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')='Unassigned'
                        OR ((cardinality(%s::text[])=0 OR COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')=ANY(%s::text[]))
                            AND ('All Disciplines'=ANY(%s::text[])
                                 OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline)=ANY(%s::text[])))
                    )
                )
            )
        """, (
            submission_id, user['role'], user['role'], assigned_projects,
            assigned_projects, assigned_disciplines, assigned_disciplines,
        )).fetchone()
        if not candidate:
            raise ValueError('Assessment not found or unavailable.')
        if candidate['user_id'] is None:
            return []
        return [dict(row) for row in c.execute("""
            SELECT id, status, verification_date, evidence_source, notes, outcome,
                   recorded_by_name, created_at
            FROM employment_verifications
            WHERE candidate_user_id=%s
            ORDER BY id DESC
        """, (candidate['user_id'],))]


def submission_page(actor, status=None, limit=15, offset=0, submission_id=None):
    """Return a filtered submission page with calculated score summaries."""
    if status not in (None, 'Pending Review', 'Graded'):
        raise ValueError('Invalid assessment status.')
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    if submission_id is not None:
        submission_id = int(submission_id)
        if submission_id < 1:
            raise ValueError('Invalid assessment ID.')
    with connection() as c:
        user = require(c, actor, ('Candidate', 'Reviewer', 'Admin'))
        assigned_projects = user.get('assigned_projects') or []
        assigned_disciplines = user.get('assigned_disciplines') or ['All Disciplines']
        visibility_params = (
            actor, user['role'], user['role'], assigned_projects, assigned_projects,
            assigned_disciplines, assigned_disciplines,
        )
        status_sql = ' AND s.status=%s' if status else ''
        submission_sql = ' AND s.id=%s' if submission_id is not None else ''
        query_params = [*visibility_params]
        if status:
            query_params.append(status)
        if submission_id is not None:
            query_params.append(submission_id)
        visibility_sql = """
            (s.user_id=%s OR %s='Admin'
             OR (%s='Reviewer' AND (
                  COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')='Unassigned'
                  OR ((cardinality(%s::text[])=0 OR COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned')=ANY(%s::text[]))
                      AND ('All Disciplines'=ANY(%s::text[])
                           OR COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline)=ANY(%s::text[])))
             )))
        """
        total = c.execute(
            f'''SELECT COUNT(*) AS submission_count
                FROM submissions s LEFT JOIN users u ON u.id=s.user_id
                WHERE {visibility_sql}{status_sql}{submission_sql}''',
            query_params,
        ).fetchone()['submission_count']
        rows = c.execute(f'''
            SELECT s.*, u.name AS candidate_name, u.email, u.username, u.iqama_no, u.employee_no,
                   COALESCE(NULLIF(u.scheduled_discipline, ''), u.discipline) AS discipline,
                   COALESCE(NULLIF(BTRIM(s.project_assignment), ''), NULLIF(BTRIM(u.project_assignment), ''), 'Unassigned') AS project_assignment,
                   u.test_date AS scheduled_test_date,
                   (s.created_at AT TIME ZONE 'Asia/Riyadh')::date AS exam_date,
                   CASE WHEN s.has_stored_scores THEN s.mcq_score ELSE calculated.mcq_score END AS calculated_mcq_score,
                   CASE WHEN s.has_stored_scores THEN s.essay_score ELSE calculated.essay_score END AS calculated_essay_score,
                   CASE WHEN s.has_stored_scores THEN s.oral_practical_score ELSE calculated.oral_practical_score END AS calculated_oral_practical_score,
                   CASE WHEN s.has_stored_scores THEN s.mcq_max ELSE calculated.mcq_max END AS calculated_mcq_max,
                   CASE WHEN s.has_stored_scores THEN s.essay_max ELSE calculated.essay_max END AS calculated_essay_max,
                   CASE WHEN s.has_stored_scores THEN s.oral_practical_max ELSE calculated.oral_practical_max END AS calculated_oral_practical_max,
                   ca.agreement_version AS conf_agreement_version,
                   ca.acceptance_time AS conf_acceptance_time
            FROM submissions s
            LEFT JOIN users u ON u.id=s.user_id
            LEFT JOIN confidentiality_acceptances ca ON ca.id=s.confidentiality_acceptance_id
            LEFT JOIN LATERAL (
                SELECT
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='mcq' THEN awarded_score ELSE 0 END), 0) AS mcq_score,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='essay' THEN awarded_score ELSE 0 END), 0) AS essay_score,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='oral_practical' THEN awarded_score ELSE 0 END), 0) AS oral_practical_score,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='mcq' THEN 1 ELSE 0 END), 0) AS mcq_max,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='essay' THEN LEAST((snapshot::json->>'max_points')::double precision, 10) ELSE 0 END), 0) AS essay_max,
                    COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='oral_practical' THEN LEAST((snapshot::json->>'max_points')::double precision, 10) ELSE 0 END), 0) AS oral_practical_max
                FROM answers WHERE answers.submission_id=s.id
            ) calculated ON TRUE
            WHERE {visibility_sql}{status_sql}{submission_sql}
            ORDER BY s.id DESC LIMIT %s OFFSET %s
        ''', [*query_params, limit, offset]).fetchall()
    return total, [dict(row) for row in rows]

def delete_assessment(actor, submission_id):
    with connection() as c:
        require(c, actor, ('Admin',))
        row = c.execute('SELECT id FROM submissions WHERE id=%s FOR UPDATE', (submission_id,)).fetchone()
        if not row:
            raise ValueError('Assessment not found.')
        c.execute('DELETE FROM answers WHERE submission_id=%s', (submission_id,))
        c.execute('DELETE FROM submissions WHERE id=%s', (submission_id,))

def _order_answers_by_question_type(rows):
    type_order = {kind: index for index, kind in enumerate(QUESTION_TYPES)}
    def _sort_key(row):
        snapshot = row.get('snapshot') or {}
        if isinstance(snapshot, str):
            try:
                snapshot = json.loads(snapshot)
            except ValueError:
                snapshot = {}
        return (type_order.get(snapshot.get('q_type'), len(QUESTION_TYPES)), row.get('id', 0))
    return sorted((dict(r) for r in rows), key=_sort_key)

def answer_details(actor, sid):
    with connection() as c:
        require(c, actor, ('Reviewer', 'Admin'))
        return _order_answers_by_question_type(c.execute('SELECT * FROM answers WHERE submission_id=%s ORDER BY id', (sid,)))

def candidate_submission_answers(actor, sid):
    with connection() as c:
        user = require(c, actor, ('Candidate', 'Reviewer', 'Admin'))
        if user['role'] == 'Candidate':
            sub = c.execute('SELECT id FROM submissions WHERE id=%s AND user_id=%s', (sid, actor)).fetchone()
            if not sub:
                raise ValueError('Assessment not found.')
        return _order_answers_by_question_type(c.execute('SELECT * FROM answers WHERE submission_id=%s ORDER BY id', (sid,)))

def assessment_report(actor, submission):
    """Persist the first report per assessment status, shared by every result view.

    Grading starts a new report phase. Existing reports remain immutable across
    reruns, sessions, and future changes to the analysis implementation.
    """
    from assessment_analysis import analyze_assessment

    sid = submission["id"]
    with connection() as c:
        user = require(c, actor, ('Candidate', 'Reviewer', 'Admin'))
        row = c.execute('SELECT * FROM submissions WHERE id=%s FOR UPDATE', (sid,)).fetchone()
        if not row or (user['role'] == 'Candidate' and row['user_id'] != actor):
            raise ValueError('Assessment not found.')
        reports = row.get('analysis_reports') or {}
        if isinstance(reports, str):
            reports = json.loads(reports)
        phase = row['status']
        if phase in reports:
            return reports[phase]
        answers = [dict(a) for a in c.execute(
            'SELECT * FROM answers WHERE submission_id=%s ORDER BY id', (sid,))]
        report = analyze_assessment(dict(submission, **dict(row)), answers)
        reports[phase] = report
        serialized_reports = json.dumps(reports, allow_nan=False, default=str)
        reports = json.loads(serialized_reports)
        c.execute('UPDATE submissions SET analysis_reports=%s::jsonb WHERE id=%s',
                  (serialized_reports, sid))
        return reports[phase]


def _store_completed_submission_scores(connection, submission_id):
    """Store final weighted category scores alongside the completed assessment."""
    totals = connection.execute(
        '''SELECT
               COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='mcq' THEN awarded_score ELSE 0 END), 0) AS mcq_score,
               COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='essay' THEN awarded_score ELSE 0 END), 0) AS essay_score,
               COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='oral_practical' THEN awarded_score ELSE 0 END), 0) AS oral_practical_score,
               COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='mcq' THEN 1 ELSE 0 END), 0) AS mcq_max,
               COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='essay' THEN LEAST((snapshot::json->>'max_points')::double precision, 10) ELSE 0 END), 0) AS essay_max,
               COALESCE(SUM(CASE WHEN snapshot::json->>'q_type'='oral_practical' THEN LEAST((snapshot::json->>'max_points')::double precision, 10) ELSE 0 END), 0) AS oral_practical_max
           FROM answers
           WHERE submission_id=%s''',
        (submission_id,),
    ).fetchone()

    def weighted_score(score, maximum, weight):
        return float(score) * weight / float(maximum) if maximum else 0.0

    stored_scores = (
        weighted_score(totals['mcq_score'], totals['mcq_max'], GRADE_WEIGHTS['mcq']),
        weighted_score(totals['essay_score'], totals['essay_max'], GRADE_WEIGHTS['essay']),
        weighted_score(
            totals['oral_practical_score'],
            totals['oral_practical_max'],
            GRADE_WEIGHTS['oral_practical'],
        ),
    )
    connection.execute(
        '''UPDATE submissions
           SET mcq_score=%s,
               essay_score=%s,
               oral_practical_score=%s,
               mcq_max=%s,
               essay_max=%s,
               oral_practical_max=%s,
               max_possible_points=100,
               has_stored_scores=TRUE
           WHERE id=%s''',
        (*stored_scores, GRADE_WEIGHTS['mcq'], GRADE_WEIGHTS['essay'],
         GRADE_WEIGHTS['oral_practical'], submission_id),
    )


def grade(actor, sid, scores, comments, observed_responses=None):
    with connection() as c:
        require(c, actor, ('Reviewer', 'Admin'))
        sub = c.execute('SELECT * FROM submissions WHERE id=%s FOR UPDATE', (sid,)).fetchone()
        if not sub or sub['status'] == 'Graded':
            raise ValueError('This assessment has already been graded or is unavailable.')
        essays = [dict(a) for a in c.execute('SELECT * FROM answers WHERE submission_id=%s', (sid,)) if json.loads(a['snapshot'])['q_type'] in REVIEWER_SCORED_TYPES]
        if set(scores) != {a['id'] for a in essays}:
            raise ValueError('Score every essay before finalizing.')
        for a in essays:
            score = scores[a['id']]
            if (not isinstance(score, (int, float)) or not math.isfinite(score)
                    or not math.isclose(score * 10, round(score * 10), abs_tol=1e-9)
                    or not 0 <= score <= min(json.loads(a['snapshot'])['max_points'], 10)):
                raise ValueError("Each score must be within the question's point range.")
            c.execute('UPDATE answers SET awarded_score=%s WHERE id=%s', (score, a['id']))
        for answer_id, response in (observed_responses or {}).items():
            if not isinstance(response, str) or len(response) > 20000:
                raise ValueError('Observed responses must be 20,000 characters or fewer.')
            c.execute("UPDATE answers SET submitted_answer=%s WHERE id=%s AND submission_id=%s", (response.strip(), answer_id, sid))
        _store_completed_submission_scores(c, sid)
        c.execute("UPDATE submissions SET status='Graded',reviewer_comments=%s,reviewer_id=%s,graded_at=CURRENT_TIMESTAMP WHERE id=%s",
                  (comments.strip(), actor, sid))
        c.execute('DELETE FROM review_drafts WHERE submission_id=%s', (sid,))

GRADE_WEIGHTS = {'mcq': 60, 'essay': 20, 'oral_practical': 20}


def weighted_category_percentage(sub, kind):
    return category_percentage(sub, kind) * GRADE_WEIGHTS[kind] / 100


def final_percentage(sub):
    return sum(weighted_category_percentage(sub, kind) for kind in QUESTION_TYPES)


def result(sub):
    if sub['status'] != 'Graded':
        return 'Pending Review'
    percentage = final_percentage(sub)
    return f"{'PASS' if percentage >= 70 else 'FAIL'} ({percentage:.1f}%)"

def category_percentage(sub, kind):
    score = sub.get(f'calculated_{kind}_score', sub.get(f'{kind}_score', 0))
    maximum = sub.get(f'calculated_{kind}_max', sub.get(f'{kind}_max', 0))
    return 100 * score / maximum if maximum else 0

def category_result(sub, kind):
    if sub['status'] != 'Graded':
        return 'Pending Review'
    weighted_pct = weighted_category_percentage(sub, kind)
    return f'{weighted_pct:.1f}% of {GRADE_WEIGHTS[kind]}%'

def weakness_summary(submission):
    """Return deterministic taxonomy results from immutable answer snapshots."""
    if submission.get('status') != 'Graded':
        return {'status': 'Pending Review', 'weaknesses': [], 'message': 'Pending Review'}
    grouped = {}
    for answer in submission.get('answers', []):
        snap = answer.get('snapshot') or {}
        if isinstance(snap, str):
            snap = json.loads(snap)
        if not snap.get('is_scored', True):
            continue
        subject = snap.get('subject', 'General')
        sub_subject = snap.get('sub_subject', 'General')
        key = (subject, sub_subject)
        item = grouped.setdefault(key, {'subject': subject, 'sub_subject': sub_subject, 'awarded': 0.0, 'possible': 0.0, 'count': 0})
        item['awarded'] += float(answer.get('awarded_score') or 0)
        item['possible'] += float(snap.get('max_points') or 0)
        item['count'] += 1
    rows = []
    for item in grouped.values():
        pct = 100 * item['awarded'] / item['possible'] if item['possible'] else 0
        item['percentage'] = pct
        item['status'] = 'Critical development area' if pct < 50 else ('Development area' if pct < 70 else 'Demonstrated strength')
        item['evidence_status'] = 'Limited evidence' if item['count'] < 2 else 'Sufficient evidence'
        rows.append(item)
    weaknesses = sorted((r for r in rows if r['percentage'] < 70), key=lambda r: (r['percentage'], -r['possible'], r['subject'], r['sub_subject']))[:3]
    return {'status': 'Graded', 'weaknesses': weaknesses, 'categories': rows, 'message': 'No scored technical weakness was identified.' if not weaknesses else 'Development areas identified.'}

def active_confidentiality_agreement():
    with connection() as c:
        return c.execute("SELECT version, agreement_text, text_fingerprint FROM confidentiality_agreements WHERE is_active = TRUE ORDER BY effective_date DESC LIMIT 1").fetchone()

def check_confidentiality_acceptance(user_id):
    with connection() as c:
        return c.execute("SELECT id, agreement_version, acceptance_time FROM confidentiality_acceptances WHERE user_id = %s", (user_id,)).fetchone()

def record_confidentiality_acceptance(user_id, role, version, fingerprint, login_token):
    with connection() as c:
        c.execute(
            """INSERT INTO confidentiality_acceptances 
               (user_id, role_at_acceptance, agreement_version, text_fingerprint, login_session_reference)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (user_id) DO NOTHING""",
            (user_id, role, version, fingerprint, login_token)
        )
        return c.execute("SELECT id FROM confidentiality_acceptances WHERE user_id = %s", (user_id,)).fetchone()['id']

def fetch_confidentiality_acceptances():
    with connection() as c:
        return c.execute("""
            SELECT ca.id, u.username, u.name, ca.role_at_acceptance, ca.agreement_version, ca.acceptance_time
            FROM confidentiality_acceptances ca
            JOIN users u ON ca.user_id = u.id
            ORDER BY ca.acceptance_time DESC
        """).fetchall()
