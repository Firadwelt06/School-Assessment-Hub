import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

import pandas as pd
from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from local_backup import LocalBackupError, build_local_backup, restore_local_backup
from cloud_sync import (
    PortalSyncError,
    resolve_teacher_account_conflict,
    set_portal_admin as provision_portal_admin,
    set_portal_teacher_password_hash as send_portal_teacher_password_hash,
    set_portal_teacher_active as send_portal_teacher_status,
    sync_teacher_accounts,
    teacher_account_fingerprint,
    get_portal_teacher_directory,
    get_portal_admin_directory,
    sync_question_submissions,
    sync_exam_results,
    sync_school_branding,
)
from lan_discovery import LanDiscoveryError, LanServiceDiscovery

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:
    genai = None
    genai_types = None

try:
    from docx import Document
except ImportError:
    Document = None

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

try:
    import pymysql
    from pymysql.cursors import DictCursor
except ImportError:
    pymysql = None
    DictCursor = None

DBIntegrityError = (sqlite3.IntegrityError, pymysql.err.IntegrityError) if pymysql else (sqlite3.IntegrityError,)
DB_OPERATION_ERRORS = (sqlite3.Error, pymysql.MySQLError) if pymysql else (sqlite3.Error,)
LOCAL_BACKUP_ERRORS = (LocalBackupError, OSError) + DB_OPERATION_ERRORS


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DB_ENGINE = os.getenv("DB_ENGINE", "sqlite").lower()
DB_PATH = os.getenv("DATABASE_PATH", str(BASE_DIR / "assessment.db"))
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
LOCAL_BACKUP_DIR = Path(os.getenv("LOCAL_BACKUP_DIR", str(BASE_DIR / "local_backups")))
ALLOWED_NOTES = {"pdf", "docx"}
ALLOWED_LOGOS = {"png", "jpg", "jpeg", "webp"}
ALLOWED_IMAGES = {"png", "jpg", "jpeg", "webp", "gif"}
EXAM_TYPES = ("midterm", "final", "quiz", "practice", "mock", "assignment", "other")
DATA_CLEAR_PASSWORD = os.getenv("DATA_CLEAR_PASSWORD", "change-this-clear-password")
THEMES = {"ocean", "forest", "royal", "sunset", "slate"}
APP_PORT = int(os.getenv("PORT", "5000"))
APP_HOSTNAME = os.getenv("APP_HOSTNAME", "school-assessment.local").strip()
ZEROCONF_ENABLED = os.getenv("ZEROCONF_ENABLED", "1").lower() in {"1", "true", "yes"}
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "change-this-development-secret")


def db():
    if DB_ENGINE == "mysql":
        if pymysql is None:
            raise RuntimeError("DB_ENGINE=mysql requires the PyMySQL package. Run: python -m pip install PyMySQL")
        return pymysql.connect(
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER", "root"),
            password=os.getenv("MYSQL_PASSWORD", ""),
            database=os.getenv("MYSQL_DATABASE", "school_assessment"),
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=False,
        )
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def sql_params(sql):
    return sql.replace("?", "%s") if DB_ENGINE == "mysql" else sql


def query(sql, params=(), one=False):
    connection = db()
    if DB_ENGINE == "mysql":
        with connection.cursor() as cursor:
            cursor.execute(sql_params(sql), params)
            rows = cursor.fetchall()
    else:
        rows = connection.execute(sql, params).fetchall()
    connection.close()
    return (rows[0] if rows else None) if one else rows


def execute(sql, params=()):
    connection = db()
    if DB_ENGINE == "mysql":
        cursor = connection.cursor()
        cursor.execute(sql_params(sql), params)
    else:
        cursor = connection.execute(sql, params)
    connection.commit()
    last_id = cursor.lastrowid
    connection.close()
    return last_id


def execute_on_connection(connection, sql, params=()):
    if DB_ENGINE == "mysql":
        cursor = connection.cursor()
        cursor.execute(sql_params(sql), params)
        return cursor
    return connection.execute(sql, params)


def save_attempt_answers(attempt_id, answers, questions, submit=False):
    connection = db()
    try:
        if DB_ENGINE == "mysql":
            connection.begin()
            attempt = execute_on_connection(
                connection,
                "SELECT id, submitted_at FROM attempts WHERE id = ? FOR UPDATE",
                (attempt_id,),
            ).fetchone()
        else:
            connection.execute("BEGIN IMMEDIATE")
            attempt = execute_on_connection(
                connection,
                "SELECT id, submitted_at FROM attempts WHERE id = ?",
                (attempt_id,),
            ).fetchone()
        if not attempt:
            connection.rollback()
            return "missing"
        if attempt["submitted_at"]:
            connection.commit()
            return "submitted"

        for question_id, answer in answers.items():
            if DB_ENGINE == "mysql":
                save_sql = """INSERT INTO responses(attempt_id, question_id, answer, correct)
                    VALUES (?, ?, ?, 0) ON DUPLICATE KEY UPDATE answer=VALUES(answer), correct=0"""
            else:
                save_sql = """INSERT INTO responses(attempt_id, question_id, answer, correct)
                    VALUES (?, ?, ?, 0) ON CONFLICT(attempt_id, question_id)
                    DO UPDATE SET answer=excluded.answer, correct=0"""
            execute_on_connection(connection, save_sql, (attempt_id, question_id, answer))

        if submit:
            stored_answers = {
                row["question_id"]: row["answer"]
                for row in execute_on_connection(
                    connection,
                    "SELECT question_id, answer FROM responses WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchall()
            }
            score = 0
            for question in questions:
                answer = stored_answers.get(question["id"], "")
                correct = int(answer == question["correct_option"])
                score += correct
                if DB_ENGINE == "mysql":
                    save_sql = """INSERT INTO responses(attempt_id, question_id, answer, correct)
                        VALUES (?, ?, ?, ?) ON DUPLICATE KEY UPDATE answer=VALUES(answer), correct=VALUES(correct)"""
                else:
                    save_sql = """INSERT INTO responses(attempt_id, question_id, answer, correct)
                        VALUES (?, ?, ?, ?) ON CONFLICT(attempt_id, question_id)
                        DO UPDATE SET answer=excluded.answer, correct=excluded.correct"""
                execute_on_connection(
                    connection, save_sql, (attempt_id, question["id"], answer, correct)
                )
            execute_on_connection(
                connection,
                "UPDATE attempts SET score = ?, total = ?, submitted_at = ? WHERE id = ? AND submitted_at = ''",
                (score, len(questions), datetime.now().isoformat(timespec="seconds"), attempt_id),
            )

        connection.commit()
        return "submitted" if submit else "saved"
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def attempt_status(attempt):
    if attempt["submitted_at"]:
        return "Submitted"
    try:
        started = datetime.fromisoformat(attempt["started_at"])
    except (TypeError, ValueError):
        return "In progress"
    if (datetime.now() - started).total_seconds() >= attempt["duration_minutes"] * 60:
        return "Time elapsed · awaiting reconnection"
    return "In progress"


def upsert_setting(key, value):
    if DB_ENGINE == "mysql":
        execute(
            "INSERT INTO settings(`key`, `value`) VALUES (?, ?) ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)",
            (key, value),
        )
    else:
        execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000).hex()
    return f"pbkdf2$100000${salt.hex()}${digest}"


def check_password(password, stored):
    try:
        if stored.startswith("pbkdf2$"):
            algorithm, iterations, salt, digest = stored.split("$", 3)
            if algorithm != "pbkdf2" or int(iterations) != 100_000:
                return False
            candidate = hashlib.pbkdf2_hmac(
                "sha256", password.encode(), bytes.fromhex(salt), int(iterations)
            ).hex()
            return secrets.compare_digest(candidate, digest)
        salt, digest = stored.split("$", 1)
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()
        return secrets.compare_digest(candidate, digest)
    except (ValueError, TypeError):
        return False


def init_mysql_db():
    connection = db()
    statements = [
        """CREATE TABLE IF NOT EXISTS users (
            id INT PRIMARY KEY AUTO_INCREMENT, username VARCHAR(255) UNIQUE NOT NULL,
            full_name VARCHAR(255) NOT NULL, password_hash TEXT NOT NULL,
            role ENUM('admin', 'teacher', 'student') NOT NULL,
            class_name VARCHAR(255) NOT NULL DEFAULT '', subjects VARCHAR(2000) NOT NULL DEFAULT '',
            active TINYINT NOT NULL DEFAULT 1, created_at VARCHAR( forty ) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""".replace("VARCHAR( forty )", "VARCHAR(40)"),
        """CREATE TABLE IF NOT EXISTS questions (
            id INT PRIMARY KEY AUTO_INCREMENT, subject VARCHAR(255) NOT NULL DEFAULT 'General',
            topic TEXT NOT NULL, class_name VARCHAR(255) NOT NULL DEFAULT '', image_path TEXT NOT NULL,
            stem TEXT NOT NULL, option_a TEXT NOT NULL, option_b TEXT NOT NULL,
            option_c TEXT NOT NULL, option_d TEXT NOT NULL, correct_option VARCHAR(10) NOT NULL,
            difficulty VARCHAR(20) NOT NULL DEFAULT 'medium', explanation TEXT, standard TEXT,
            created_by INT NULL, created_at VARCHAR(40) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS question_submissions (
            id INT PRIMARY KEY AUTO_INCREMENT, remote_id VARCHAR(36) NOT NULL UNIQUE,
            teacher_name VARCHAR(255) NOT NULL, teacher_username VARCHAR(255) NOT NULL,
            subject VARCHAR(255) NOT NULL, topic TEXT NOT NULL, class_name VARCHAR(255) NOT NULL DEFAULT '',
            image_path TEXT NOT NULL, stem TEXT NOT NULL, option_a TEXT NOT NULL, option_b TEXT NOT NULL,
            option_c TEXT NOT NULL, option_d TEXT NOT NULL, correct_option VARCHAR(10) NOT NULL,
            difficulty VARCHAR(20) NOT NULL, explanation TEXT NOT NULL, standard TEXT NOT NULL,
            status ENUM('pending', 'approved', 'rejected') NOT NULL DEFAULT 'pending',
            feedback TEXT NOT NULL, submitted_at VARCHAR(40) NOT NULL, reviewed_at VARCHAR(40) NOT NULL DEFAULT '',
            decision_synced TINYINT NOT NULL DEFAULT 0
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS exams (
            id INT PRIMARY KEY AUTO_INCREMENT, title VARCHAR(255) NOT NULL,
            subject VARCHAR(255) NOT NULL DEFAULT 'General', class_name VARCHAR(255) NOT NULL DEFAULT '',
            exam_type VARCHAR(40) NOT NULL DEFAULT 'other', instructions TEXT,
            duration_minutes INT NOT NULL DEFAULT 60, created_by INT NOT NULL,
            published TINYINT NOT NULL DEFAULT 0, created_at VARCHAR(40) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS exam_questions (
            exam_id INT NOT NULL, question_id INT NOT NULL, position INT NOT NULL,
            PRIMARY KEY (exam_id, question_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS attempts (
            id INT PRIMARY KEY AUTO_INCREMENT, exam_id INT NOT NULL, student_id INT NOT NULL,
            score DOUBLE NOT NULL, total INT NOT NULL, started_at VARCHAR(40) NOT NULL,
            submitted_at VARCHAR(40) NOT NULL, fullscreen_exits INT NOT NULL DEFAULT 0,
            UNIQUE KEY unique_attempt (exam_id, student_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS fullscreen_exit_events (
            attempt_id INT NOT NULL, event_id VARCHAR(80) NOT NULL,
            PRIMARY KEY (attempt_id, event_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS responses (
            attempt_id INT NOT NULL, question_id INT NOT NULL, answer VARCHAR(10),
            correct TINYINT NOT NULL, PRIMARY KEY (attempt_id, question_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS rewrite_permissions (
            id INT PRIMARY KEY AUTO_INCREMENT, attempt_id INT NOT NULL, granted_by INT NOT NULL,
            granted_at VARCHAR(40) NOT NULL, UNIQUE KEY unique_permission (attempt_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS settings (
            `key` VARCHAR(255) PRIMARY KEY, `value` TEXT NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS subject_access_codes (
            id INT PRIMARY KEY AUTO_INCREMENT, subject VARCHAR(255) NOT NULL,
            role ENUM('teacher', 'student') NOT NULL DEFAULT 'student', code VARCHAR(100) NOT NULL,
            expires_at VARCHAR(40) NOT NULL, active TINYINT NOT NULL DEFAULT 1,
            created_by INT NOT NULL, created_at VARCHAR(40) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS teacher_class_assignments (
            teacher_id INT NOT NULL, class_name VARCHAR(255) NOT NULL,
            PRIMARY KEY (teacher_id, class_name)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS teacher_sync_state (
            username VARCHAR(255) PRIMARY KEY, synced_fingerprint CHAR(64) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS teacher_sync_conflicts (
            username VARCHAR(255) PRIMARY KEY, detected_at VARCHAR(40) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS portal_result_sync_state (
            result_id VARCHAR(64) PRIMARY KEY
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    ]
    try:
        with connection.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
            cursor.execute("SHOW COLUMNS FROM subject_access_codes LIKE 'role'")
            if not cursor.fetchone():
                cursor.execute(
                    "ALTER TABLE subject_access_codes ADD COLUMN role "
                    "ENUM('teacher', 'student') NOT NULL DEFAULT 'student' AFTER subject"
                )
            cursor.execute("SHOW COLUMNS FROM attempts LIKE 'fullscreen_exits'")
            if not cursor.fetchone():
                cursor.execute(
                    "ALTER TABLE attempts ADD COLUMN fullscreen_exits INT NOT NULL DEFAULT 0"
                )
            cursor.execute("SELECT COUNT(*) AS count FROM users")
            if cursor.fetchone()["count"] == 0:
                now = datetime.now().isoformat(timespec="seconds")
                cursor.executemany(
                    """INSERT INTO users(username, full_name, password_hash, role, class_name, subjects, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [
                        ("admin", "System Administrator", hash_password("admin123"), "admin", "", "", now),
                        ("teacher", "Demo Teacher", hash_password("teacher123"), "teacher", "", "", now),
                        ("student", "Demo Student", hash_password("student123"), "student", "Demo Class", "", now),
                    ],
                )
        connection.commit()
    finally:
        connection.close()


def init_db():
    if DB_ENGINE == "mysql":
        init_mysql_db()
        return
    connection = db()
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
            full_name TEXT NOT NULL, password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'teacher', 'student')),
            class_name TEXT NOT NULL DEFAULT '', subjects TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL DEFAULT 'General',
            topic TEXT NOT NULL, class_name TEXT NOT NULL DEFAULT '', image_path TEXT NOT NULL DEFAULT '',
            stem TEXT NOT NULL, option_a TEXT NOT NULL,
            option_b TEXT NOT NULL, option_c TEXT NOT NULL, option_d TEXT NOT NULL,
            correct_option TEXT NOT NULL, difficulty TEXT NOT NULL DEFAULT 'medium',
            explanation TEXT, standard TEXT,
            created_by INTEGER, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS question_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, remote_id TEXT NOT NULL UNIQUE,
            teacher_name TEXT NOT NULL, teacher_username TEXT NOT NULL,
            subject TEXT NOT NULL, topic TEXT NOT NULL, class_name TEXT NOT NULL DEFAULT '',
            image_path TEXT NOT NULL DEFAULT '', stem TEXT NOT NULL, option_a TEXT NOT NULL,
            option_b TEXT NOT NULL, option_c TEXT NOT NULL, option_d TEXT NOT NULL,
            correct_option TEXT NOT NULL, difficulty TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT '', standard TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
            feedback TEXT NOT NULL DEFAULT '', submitted_at TEXT NOT NULL, reviewed_at TEXT NOT NULL DEFAULT '',
            decision_synced INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS question_submissions_status_idx ON question_submissions(status, id);
        CREATE TABLE IF NOT EXISTS exams (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            subject TEXT NOT NULL DEFAULT 'General', class_name TEXT NOT NULL DEFAULT '',
            exam_type TEXT NOT NULL DEFAULT 'other', instructions TEXT,
            duration_minutes INTEGER NOT NULL DEFAULT 60, created_by INTEGER NOT NULL,
            published INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS exam_questions (
            exam_id INTEGER NOT NULL, question_id INTEGER NOT NULL,
            position INTEGER NOT NULL, PRIMARY KEY (exam_id, question_id)
        );
        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, exam_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL, score REAL NOT NULL, total INTEGER NOT NULL,
            started_at TEXT NOT NULL, submitted_at TEXT NOT NULL,
            fullscreen_exits INTEGER NOT NULL DEFAULT 0, UNIQUE(exam_id, student_id)
        );
        CREATE TABLE IF NOT EXISTS fullscreen_exit_events (
            attempt_id INTEGER NOT NULL, event_id TEXT NOT NULL,
            PRIMARY KEY (attempt_id, event_id)
        );
        CREATE TABLE IF NOT EXISTS responses (
            attempt_id INTEGER NOT NULL, question_id INTEGER NOT NULL,
            answer TEXT, correct INTEGER NOT NULL, PRIMARY KEY (attempt_id, question_id)
        );
        CREATE TABLE IF NOT EXISTS rewrite_permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id INTEGER NOT NULL,
            granted_by INTEGER NOT NULL, granted_at TEXT NOT NULL,
            UNIQUE(attempt_id)
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subject_access_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'student' CHECK(role IN ('teacher', 'student')),
            code TEXT NOT NULL, expires_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS teacher_class_assignments (
            teacher_id INTEGER NOT NULL, class_name TEXT NOT NULL,
            PRIMARY KEY (teacher_id, class_name)
        );
        CREATE TABLE IF NOT EXISTS teacher_sync_state (
            username TEXT PRIMARY KEY, synced_fingerprint TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS teacher_sync_conflicts (
            username TEXT PRIMARY KEY, detected_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS portal_result_sync_state (
            result_id TEXT PRIMARY KEY
        );
        """
    )
    access_code_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(subject_access_codes)").fetchall()
    }
    if "role" not in access_code_columns:
        connection.execute(
            "ALTER TABLE subject_access_codes ADD COLUMN role TEXT NOT NULL DEFAULT 'student' "
            "CHECK(role IN ('teacher', 'student'))"
        )
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(questions)").fetchall()}
    if "subject" not in columns:
        connection.execute("ALTER TABLE questions ADD COLUMN subject TEXT NOT NULL DEFAULT 'General'")
    if "difficulty" not in columns:
        connection.execute("ALTER TABLE questions ADD COLUMN difficulty TEXT NOT NULL DEFAULT 'medium'")
    if "class_name" not in columns:
        connection.execute("ALTER TABLE questions ADD COLUMN class_name TEXT NOT NULL DEFAULT ''")
    if "image_path" not in columns:
        connection.execute("ALTER TABLE questions ADD COLUMN image_path TEXT NOT NULL DEFAULT ''")
    user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
    if "class_name" not in user_columns:
        try:
            connection.execute("ALTER TABLE users ADD COLUMN class_name TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
    if "subjects" not in user_columns:
        try:
            connection.execute("ALTER TABLE users ADD COLUMN subjects TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
    exam_columns = {row["name"] for row in connection.execute("PRAGMA table_info(exams)").fetchall()}
    attempt_columns = {row["name"] for row in connection.execute("PRAGMA table_info(attempts)").fetchall()}
    if "started_at" not in attempt_columns:
        connection.execute("ALTER TABLE attempts ADD COLUMN started_at TEXT NOT NULL DEFAULT ''")
    if "fullscreen_exits" not in attempt_columns:
        connection.execute("ALTER TABLE attempts ADD COLUMN fullscreen_exits INTEGER NOT NULL DEFAULT 0")
    if "subject" not in exam_columns:
        connection.execute("ALTER TABLE exams ADD COLUMN subject TEXT NOT NULL DEFAULT 'General'")
    if "duration_minutes" not in exam_columns:
        connection.execute("ALTER TABLE exams ADD COLUMN duration_minutes INTEGER NOT NULL DEFAULT 60")
    if "exam_type" not in exam_columns:
        connection.execute("ALTER TABLE exams ADD COLUMN exam_type TEXT NOT NULL DEFAULT 'other'")
    if "class_name" not in exam_columns:
        try:
            connection.execute("ALTER TABLE exams ADD COLUMN class_name TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
    connection.execute(
        """UPDATE exams SET class_name = (
            SELECT q.class_name FROM exam_questions eq
            JOIN questions q ON q.id = eq.question_id
            WHERE eq.exam_id = exams.id AND q.class_name != ''
            ORDER BY eq.position LIMIT 1
        ) WHERE class_name = '' AND EXISTS (
            SELECT 1 FROM exam_questions eq2
            JOIN questions q2 ON q2.id = eq2.question_id
            WHERE eq2.exam_id = exams.id AND q2.class_name != ''
        )"""
    )
    for exam_row in connection.execute("SELECT id, class_name FROM exams WHERE class_name != ''").fetchall():
        normalized_class = class_group(exam_row["class_name"])
        if normalized_class != exam_row["class_name"]:
            connection.execute("UPDATE exams SET class_name = ? WHERE id = ?", (normalized_class, exam_row["id"]))
    if connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        now = datetime.now().isoformat(timespec="seconds")
        connection.executemany(
            "            INSERT INTO users(username, full_name, password_hash, role, class_name, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("admin", "System Administrator", hash_password("admin123"), "admin", "", now),
                ("teacher", "Demo Teacher", hash_password("teacher123"), "teacher", "", now),
                ("student", "Demo Student", hash_password("student123"), "student", "Demo Class", now),
            ],
        )
    connection.commit()
    connection.close()


def current_user():
    user_id = session.get("user_id")
    return query("SELECT * FROM users WHERE id = ? AND active = 1", (user_id,), one=True) if user_id else None


def teacher_subjects(user=None):
    user = user or current_user()
    if not user or user["role"] != "teacher":
        return []
    return [value.strip() for value in (user["subjects"] or "").split(",") if value.strip()]


def scoped_question_sql(user):
    if user["role"] == "teacher" and teacher_subjects(user):
        placeholders = ",".join("?" for _ in teacher_subjects(user))
        return f" AND (created_by = ? OR subject IN ({placeholders}))", [user["id"], *teacher_subjects(user)]
    if user["role"] == "teacher":
        return " AND created_by = ?", [user["id"]]
    return "", []


def login_required(*roles):
    def decorator(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            user = current_user()
            if not user:
                return redirect(url_for("login"))
            if roles and user["role"] not in roles:
                flash("You do not have permission to access that page.", "error")
                return redirect(url_for("dashboard"))
            return function(*args, **kwargs)
        return wrapped
    return decorator


def school_settings():
    values = {
        "school_name": "School Assessment Hub", "school_address": "", "school_logo": "",
        "theme": "ocean", "theme_image": "",
    }
    values.update({row["key"]: row["value"] for row in query("SELECT `key`, `value` FROM settings")})
    return values


def category_values(key, fallback_sql):
    configured = [value.strip() for value in school_settings().get(key, "").split(",") if value.strip()]
    if configured:
        return sorted(set(configured))
    return [row["value"] for row in query(fallback_sql)]


def extract_notes(file_storage):
    filename = secure_filename(file_storage.filename or "")
    extension = Path(filename).suffix.lower().lstrip(".")
    if extension not in ALLOWED_NOTES:
        raise ValueError("Only PDF and DOCX lesson notes are supported.")
    path = UPLOAD_DIR / f"{secrets.token_hex(8)}-{filename}"
    file_storage.save(path)
    if extension == "pdf":
        if PdfReader is None:
            raise RuntimeError("Install pypdf to read PDF notes.")
        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    else:
        if Document is None:
            raise RuntimeError("Install python-docx to read DOCX notes.")
        document = Document(str(path))
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        tables = [
            " | ".join(cell.text.strip() for cell in row.cells)
            for table in document.tables
            for row in table.rows
        ]
        text = "\n".join(paragraphs + tables)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 40:
        raise ValueError("The uploaded document did not contain readable text.")
    return text


def save_question_image(file_storage):
    if not file_storage or not file_storage.filename:
        return ""
    filename = secure_filename(file_storage.filename)
    extension = Path(filename).suffix.lower().lstrip(".")
    if extension not in ALLOWED_IMAGES:
        raise ValueError("Question images must be PNG, JPG, JPEG, WEBP, or GIF.")
    stored_name = f"question-{secrets.token_hex(10)}.{extension}"
    file_storage.save(UPLOAD_DIR / stored_name)
    return stored_name


def class_group(class_name):
    value = (class_name or "").strip()
    match = re.match(r"([A-Za-z]+\s*\d+)", value)
    return match.group(1).replace(" ", "").upper() if match else value


def class_options():
    configured = [value.strip() for value in school_settings().get("managed_classes", "").split(",") if value.strip()]
    if configured:
        return sorted(set(configured))
    stored = [row["value"] for row in query("SELECT DISTINCT class_name AS value FROM users WHERE role = 'student' AND class_name != '' ORDER BY class_name")]
    return sorted(set(stored))


def class_group_options():
    return sorted(set(class_group(value) for value in class_options() if value))


def class_arm_options():
    return sorted(value for value in class_options() if re.search(r"[A-Za-z]\s*$", value))


def class_matches(value, selected):
    return not selected or value == selected or class_group(value) == selected


def normalized_name(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def format_person_name(value):
    name = " ".join(unicodedata.normalize("NFKC", value or "").split())
    formatted_words = []
    for word in name.split(" "):
        if word.isupper() or word.islower():
            parts = re.split(r"([-'\u2019])", word)
            word = "".join(part.capitalize() if part not in {"-", "'", "\u2019"} else part for part in parts)
        formatted_words.append(word)
    return " ".join(formatted_words)


def teacher_classes(user=None):
    user = user or current_user()
    if not user or user["role"] != "teacher":
        return []
    return [
        row["class_name"]
        for row in query(
            "SELECT class_name FROM teacher_class_assignments WHERE teacher_id = ? ORDER BY class_name",
            (user["id"],),
        )
    ]


def teacher_username(full_name):
    ascii_name = unicodedata.normalize("NFKD", full_name).encode("ascii", "ignore").decode("ascii").lower()
    base = re.sub(r"[^a-z0-9]+", ".", ascii_name).strip(".") or "teacher"
    candidate = base
    suffix = 2
    while query("SELECT 1 FROM users WHERE username = ?", (candidate,), one=True):
        candidate = f"{base}{suffix}"
        suffix += 1
    return candidate


def valid_access_code(code, role):
    delete_expired_access_codes()
    record = query(
        "SELECT * FROM subject_access_codes WHERE UPPER(code) = ? AND role = ? AND active = 1 ORDER BY id DESC",
        (code.strip().upper(), role), one=True,
    )
    if not record:
        return False
    return not access_code_is_expired(record["expires_at"])


def generate_access_code():
    adjectives = (
        "amber", "bright", "calm", "clever", "cool", "crisp", "eager", "gentle",
        "golden", "happy", "keen", "kind", "lucky", "merry", "mighty", "neat",
        "noble", "patient", "quick", "quiet", "rapid", "ready", "rustic", "shiny",
        "silent", "silver", "steady", "sunny", "tidy", "vivid", "warm", "witty",
        "bold", "brave", "clear", "cosmic", "fuzzy", "grand", "jolly", "lively",
        "magic", "nimble", "polite", "proud", "smooth", "soft", "stellar", "swift",
        "tender", "tiny", "urban", "velvet", "wild", "wise", "young", "zesty",
        "breezy", "cloudy", "daring", "fresh", "helpful", "musical", "playful", "wooden",
    )
    nouns = (
        "badger", "beacon", "bison", "breeze", "canyon", "comet", "coral", "crane",
        "daisy", "dolphin", "eagle", "falcon", "fern", "finch", "forest", "fox",
        "galaxy", "garden", "glacier", "harbor", "heron", "island", "jasmine", "lantern",
        "lemon", "lilac", "maple", "meadow", "meteor", "moon", "otter", "panda",
        "pebble", "penguin", "phoenix", "piano", "planet", "rabbit", "rainbow", "raven",
        "river", "robin", "sailor", "sequoia", "shadow", "sparrow", "stream", "spring",
        "summit", "tiger", "timber", "tulip", "valley", "violet", "willow", "winter",
        "wizard", "yak", "yonder", "zephyr", "acorn", "anchor", "bluebird", "copper",
    )
    suffix_alphabet = "23456789abcdefghjkmnpqrstuvwxyz"

    for _ in range(10):
        name = f"{secrets.choice(adjectives)}-{secrets.choice(nouns)}"
        suffix = "".join(secrets.choice(suffix_alphabet) for _ in range(3))
        code = f"{name}-{suffix}"
        if not query("SELECT 1 FROM subject_access_codes WHERE UPPER(code) = ?", (code.upper(),), one=True):
            return code
    raise RuntimeError("Could not generate a unique access code.")


def access_code_is_expired(expires_at):
    try:
        expiry = datetime.fromisoformat(expires_at)
        now = datetime.now(expiry.tzinfo) if expiry.tzinfo else datetime.now()
        return now >= expiry
    except (TypeError, ValueError):
        return True


def delete_expired_access_codes():
    expired_ids = [
        row["id"]
        for row in query("SELECT id, expires_at FROM subject_access_codes")
        if access_code_is_expired(row["expires_at"])
    ]
    for code_id in expired_ids:
        execute("DELETE FROM subject_access_codes WHERE id = ?", (code_id,))
    return len(expired_ids)


def start_access_code_cleanup_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler()
    scheduler.add_job(
        delete_expired_access_codes,
        trigger="interval",
        minutes=10,
        id="delete-expired-access-codes",
        replace_existing=True,
        next_run_time=datetime.now(),
        coalesce=True,
        max_instances=1,
    )
    scheduler.start()
    return scheduler


def find_student_by_name(full_name):
    target = normalized_name(full_name)
    return next(
        (row for row in query("SELECT * FROM users WHERE role='student'") if normalized_name(row["full_name"]) == target),
        None,
    )


def generate_local_questions(subject, topic, notes, count, difficulty):
    sentences = [
        part.strip(" -:;")
        for part in re.split(r"(?<=[.!?])\s+|\n+", notes)
        if len(part.strip()) >= 25
    ]
    sentences = list(dict.fromkeys(sentences))
    if not sentences:
        sentences = [f"Key concepts and foundational principles of {topic}."]
    stems = [
        "According to the lesson notes, which statement is correct?",
        f"Which idea about {topic} is supported by the lesson notes?",
        f"What is the best description of {topic} based on the lesson?",
        f"Which statement accurately applies the lesson on {topic}?",
        f"Which conclusion can be drawn from the notes about {topic}?",
    ]
    if difficulty == "easy":
        stems = [
            "Which statement is directly stated in the lesson notes?",
            f"Which basic fact about {topic} appears in the lesson?",
        ]
    elif difficulty == "hard":
        stems = [
            f"Which conclusion about {topic} is best supported by the lesson?",
            f"Which application of the lesson on {topic} is most accurate?",
            f"Based on the notes, which interpretation of {topic} is most defensible?",
        ]
    questions = []
    for index in range(count):
        answer = sentences[index % len(sentences)]
        distractors = [
            sentences[(index + offset) % len(sentences)]
            for offset in range(1, min(4, len(sentences)))
        ]
        distractors += [
            f"{topic} is unrelated to the ideas in the lesson.",
            f"The lesson says that {topic} should never be studied.",
            f"{topic} only applies outside the classroom.",
        ]
        options = [answer] + list(dict.fromkeys(distractors))[:3]
        while len(options) < 4:
            options.append(f"This statement is not supported by the notes about {topic}.")
        questions.append(
            {
                "subject": subject, "topic": topic,
                "stem": f"{stems[index % len(stems)]} (Question {index + 1})",
                "option_a": options[0], "option_b": options[1],
                "option_c": options[2], "option_d": options[3],
                "correct_option": "A",
                "difficulty": difficulty,
                "explanation": "The correct answer is taken directly from the uploaded lesson notes.",
                "standard": "Teacher-defined curriculum standard",
            }
        )
    return questions


def generate_questions(subject, topic, notes, count, difficulty):
    if not notes or len(notes.strip()) < 40:
        raise ValueError("The lesson notes were empty or too short to generate grounded questions.")
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return generate_local_questions(subject, topic, notes, count, difficulty), "local (GEMINI_API_KEY is not set)"
    if genai is None:
        return generate_local_questions(subject, topic, notes, count, difficulty), "local (google-genai is not installed)"
    prompt = f"""Create exactly {count} curriculum-aligned MCQs for the subject {subject}.
Lesson topic: {topic}
Lesson notes (use only this source; do not invent facts):
{notes[:50000]}
Requested difficulty: {difficulty}
Return only valid JSON array items with subject, topic, stem, option_a, option_b,
option_c, option_d, correct_option (A/B/C/D), explanation, and standard.
Use different concepts from the notes for different questions. Make every stem
meaningfully different, use plausible distractors, and clear age-appropriate wording."""
    attempts = 0
    try:
        model_name = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
        with genai.Client(api_key=api_key) as client:
            config = genai_types.GenerateContentConfig(
                automatic_function_calling=genai_types.AutomaticFunctionCallingConfig(
                    disable=True
                )
            )
            for retry in range(3):
                attempts += 1
                try:
                    response = client.models.generate_content(
                        model=model_name, contents=prompt, config=config
                    )
                    break
                except Exception as error:
                    if getattr(error, "code", None) not in {429, 500, 502, 503, 504} or retry == 2:
                        raise
                    time.sleep(retry + 1)
        text = response.text.strip().replace("```json", "").replace("```", "").strip()
        generated = json.loads(text)
        if not isinstance(generated, list) or len(generated) != count:
            raise ValueError("Gemini returned an incomplete question set.")
        required = {"stem", "option_a", "option_b", "option_c", "option_d", "correct_option"}
        if any(not required.issubset(item) for item in generated):
            raise ValueError("Gemini returned an invalid question structure.")
        for item in generated:
            item["subject"] = subject
            item["topic"] = topic
            item["difficulty"] = difficulty
        return generated, "Gemini"
    except Exception as error:
        reason = str(error).replace("\n", " ")[:180]
        return generate_local_questions(subject, topic, notes, count, difficulty), f"local fallback after {attempts} Gemini attempt(s) (Gemini error: {reason})"


def save_questions(questions, user_id):
    for question_number, item in enumerate(questions, start=1):
        execute(
            """INSERT INTO questions
            (subject, topic, class_name, image_path, stem, option_a, option_b, option_c, option_d,
             correct_option, difficulty, explanation, standard, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item.get("subject", "General"), item["topic"], item.get("class_name", ""),
                item.get("image_path", ""), item["stem"],
                item["option_a"], item["option_b"], item["option_c"], item["option_d"],
                item.get("correct_option", "A").upper(), item.get("difficulty", "medium"),
                item.get("explanation", ""),
                item.get("standard", ""), user_id, datetime.now().isoformat(timespec="seconds"),
            ),
        )


def ranking_tables():
    rows = query(
        """SELECT a.id, a.score, a.total, e.subject, e.exam_type, u.full_name, u.class_name
        FROM attempts a JOIN exams e ON e.id = a.exam_id
        JOIN users u ON u.id = a.student_id WHERE u.role = 'student' AND a.submitted_at != ''"""
    )
    class_filter = request.args.get("class_name", "").strip()
    subject_filter = request.args.get("subject", "").strip()
    exam_type_filter = request.args.get("exam_type", "").strip()
    rows = [
        {**dict(row), "class_group": class_group(row["class_name"])}
        for row in rows
    ]
    user = current_user()
    if user and user["role"] == "teacher":
        allowed = teacher_subjects(user)
        assigned_classes = set(teacher_classes(user))
        rows = [
            row for row in rows
            if row["subject"] in allowed and row["class_name"] in assigned_classes
        ]
    if class_filter:
        rows = [row for row in rows if row["class_name"] == class_filter or row["class_group"] == class_filter]
    if subject_filter:
        rows = [row for row in rows if row["subject"] == subject_filter]
    if exam_type_filter in EXAM_TYPES:
        rows = [row for row in rows if row["exam_type"] == exam_type_filter]
    if not rows:
        return []
    data = pd.DataFrame([dict(row) for row in rows])
    if class_filter and any(row["class_name"] != class_filter for row in rows):
        data["ranking_class"] = data["class_group"]
    else:
        data["ranking_class"] = data["class_name"]
    data["percentage"] = (data["score"] / data["total"] * 100).round(1)
    overall = data.groupby(["ranking_class", "full_name"], as_index=False).agg(
        score=("score", "sum"), total=("total", "sum")
    )
    overall = overall.rename(columns={"ranking_class": "class_name"})
    overall["percentage"] = (overall["score"] / overall["total"] * 100).round(1)
    overall["rank"] = overall.groupby("class_name")["percentage"].rank(
        method="min", ascending=False
    ).astype(int)
    overall = overall.sort_values(["class_name", "rank", "full_name"])
    return overall.to_dict("records")


@app.context_processor
def inject_globals():
    settings = school_settings()
    return {
        "user": current_user(),
        "school": settings,
        "themes": sorted(THEMES),
        "app_hostname": APP_HOSTNAME,
        "app_port": APP_PORT,
    }


@app.route("/")
def index():
    return redirect(url_for("dashboard") if current_user() else url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = query("SELECT * FROM users WHERE username = ? AND active = 1", (request.form["username"].strip(),), one=True)
        if user and check_password(request.form["password"], user["password_hash"]):
            session["user_id"] = user["id"]
            return redirect(url_for("dashboard"))
        flash("Invalid username or password.", "error")
    return render_template("login.html")


@app.route("/register/teacher", methods=["GET", "POST"])
def register_teacher():
    if request.method == "POST":
        try:
            full_name = format_person_name(request.form["full_name"])
        except ValueError as error:
            flash(str(error), "error")
            return render_template("register_teacher.html")
        subjects = request.form["subjects"].strip()
        access_code = request.form["access_code"].strip()
        teacher_password_hash = school_settings().get("teacher_default_password_hash", "")
        if not teacher_password_hash:
            flash("Teacher registration is not configured yet. Ask the administrator for the teacher password.", "error")
        elif not full_name or not subjects or not valid_access_code(access_code, "teacher"):
            flash("Name, subjects, and a valid, unexpired teacher access code are required.", "error")
        else:
            username = teacher_username(full_name)
            user_id = execute(
                "INSERT INTO users(username, full_name, password_hash, role, class_name, subjects, created_at) VALUES (?, ?, ?, 'teacher', ?, ?, ?)",
                (username, full_name, teacher_password_hash, "", subjects, datetime.now().isoformat(timespec="seconds")),
            )
            session["user_id"] = user_id
            flash("Teacher registration completed. Your sign-in username is shown on your dashboard.", "success")
            return redirect(url_for("dashboard"))
    return render_template("register_teacher.html")


@app.route("/register/student", methods=["GET", "POST"])
def register_student():
    classes = class_arm_options()
    if request.method == "POST":
        try:
            full_name = format_person_name(request.form["full_name"])
        except ValueError as error:
            flash(str(error), "error")
            return render_template("register_student.html", classes=classes)
        class_name = request.form["class_name"].strip()
        access_code = request.form["access_code"].strip()
        if not full_name or class_name not in classes or not valid_access_code(access_code, "student"):
            flash("Enter your name, valid class, and a valid, unexpired student access code.", "error")
        else:
            existing = find_student_by_name(full_name)
            if existing:
                execute("UPDATE users SET full_name=?, class_name=?, active=1 WHERE id=?", (full_name, class_name, existing["id"]))
                user_id = existing["id"]
            else:
                username = "student." + secrets.token_hex(5)
                user_id = execute(
                    "INSERT INTO users(username, full_name, password_hash, role, class_name, created_at) VALUES (?, ?, ?, 'student', ?, ?)",
                    (username, full_name, hash_password(secrets.token_urlsafe(18)), class_name, datetime.now().isoformat(timespec="seconds")),
                )
            session["user_id"] = user_id
            flash("Student record updated. Continue to your examinations.", "success")
            return redirect(url_for("dashboard"))
    return render_template("register_student.html", classes=classes)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/dashboard")
@login_required()
def dashboard():
    user = current_user()
    stats = {
        "questions": query("SELECT COUNT(*) AS count FROM questions", one=True)["count"],
        "exams": query("SELECT COUNT(*) AS count FROM exams", one=True)["count"],
        "attempts": query("SELECT COUNT(*) AS count FROM attempts", one=True)["count"],
    }
    if user["role"] == "teacher":
        assigned_subjects = teacher_subjects(user)
        assigned_classes = teacher_classes(user)
        if assigned_subjects and assigned_classes:
            stats["attempts"] = query(
                """SELECT COUNT(*) AS count FROM attempts a
                JOIN users u ON u.id = a.student_id
                JOIN exams e ON e.id = a.exam_id
                WHERE u.role = 'student'
                AND e.subject IN (""" + ",".join("?" for _ in assigned_subjects) + """)
                AND u.class_name IN (""" + ",".join("?" for _ in assigned_classes) + ")",
                [*assigned_subjects, *assigned_classes],
                one=True,
            )["count"]
        else:
            stats["attempts"] = 0
    subject_filter = request.args.get("subject", "").strip()
    class_filter = request.args.get("class_name", "").strip()
    exam_type_filter = request.args.get("exam_type", "").strip()
    status_filter = request.args.get("status", "").strip()
    exam_sql = "SELECT e.*, COUNT(eq.question_id) AS question_count FROM exams e LEFT JOIN exam_questions eq ON eq.exam_id=e.id WHERE 1=1"
    exam_params = []
    if user["role"] != "student":
        if subject_filter:
            exam_sql += " AND e.subject = ?"
            exam_params.append(subject_filter)
        if exam_type_filter in EXAM_TYPES:
            exam_sql += " AND e.exam_type = ?"
            exam_params.append(exam_type_filter)
        if status_filter in ("published", "draft"):
            exam_sql += " AND e.published = ?"
            exam_params.append(int(status_filter == "published"))
    if user["role"] == "student":
        exam_sql += " AND e.published = 1"
        exam_sql += " AND (e.class_name = '' OR e.class_name = ? OR e.class_name = ?)"
        exam_params.extend([user["class_name"], class_group(user["class_name"])])
    elif user["role"] == "teacher":
        subjects = teacher_subjects(user)
        if subjects:
            exam_sql += " AND e.subject IN (" + ",".join("?" for _ in subjects) + ")"
            exam_params.extend(subjects)
        else:
            exam_sql += " AND e.created_by = ?"
            exam_params.append(user["id"])
    exam_sql += " GROUP BY e.id ORDER BY e.id DESC"
    exams = query(exam_sql, exam_params)
    if class_filter and user["role"] != "student":
        exams = [exam for exam in exams if class_matches(exam["class_name"], class_filter)]
    recent_attempts = []
    if user["role"] in ("admin", "teacher"):
        attempt_sql = """SELECT a.id, a.score, a.total, a.started_at, a.submitted_at,
            e.duration_minutes, u.full_name, u.class_name, e.title
            FROM attempts a JOIN users u ON u.id = a.student_id
            JOIN exams e ON e.id = a.exam_id WHERE u.role = 'student'"""
        attempt_params = []
        if user["role"] == "teacher":
            subjects = teacher_subjects(user)
            assigned_classes = teacher_classes(user)
            if subjects and assigned_classes:
                attempt_sql += " AND e.subject IN (" + ",".join("?" for _ in subjects) + ")"
                attempt_sql += " AND u.class_name IN (" + ",".join("?" for _ in assigned_classes) + ")"
                attempt_params.extend([*subjects, *assigned_classes])
            else:
                attempt_sql = ""
        if attempt_sql:
            attempt_sql += " ORDER BY a.started_at DESC LIMIT 25"
            recent_attempts = [
                {**dict(attempt), "status": attempt_status(attempt)}
                for attempt in query(attempt_sql, attempt_params)
            ]
    subjects = [row["subject"] for row in query("SELECT DISTINCT subject FROM exams ORDER BY subject")]
    classes = class_options()
    return render_template(
        "dashboard.html", stats=stats, exams=exams, recent_attempts=recent_attempts,
        user=user, subjects=subjects, classes=classes, exam_classes=class_group_options(),
        subject_filter=subject_filter, class_filter=class_filter,
        status_filter=status_filter, exam_type_filter=exam_type_filter, exam_types=EXAM_TYPES,
    )


@app.route("/questions", methods=["GET", "POST"])
@login_required("admin", "teacher")
def questions():
    if request.method == "POST":
        try:
            subject = request.form["subject"].strip()
            if current_user()["role"] == "teacher" and subject not in teacher_subjects():
                raise ValueError("You can only create questions for your assigned subjects.")
            topic = request.form["topic"].strip()
            notes = request.form.get("notes", "").strip()
            if request.files.get("notes_file") and request.files["notes_file"].filename:
                notes = extract_notes(request.files["notes_file"])
            if not subject or not topic or not notes:
                raise ValueError("Subject, lesson topic, and notes are required.")
            difficulty = request.form.get("difficulty", "medium")
            generated, source = generate_questions(subject, topic, notes, int(request.form["count"]), difficulty)
            for item in generated:
                item["class_name"] = request.form.get("class_name", "").strip()
            save_questions(generated, current_user()["id"])
            if source.startswith("local fallback"):
                flash(
                    f"Gemini was unavailable after retries. Saved {len(generated)} locally generated questions; review them carefully before using them in an exam. {source}",
                    "warning",
                )
            else:
                flash(f"Read {len(notes):,} characters from the lesson source and saved {len(generated)} questions using {source}.", "success")
        except (ValueError, RuntimeError, json.JSONDecodeError) as error:
            flash(str(error), "error")
        except Exception as error:
            flash(f"Question generation failed: {error}", "error")
        return redirect(url_for("questions"))
    subject_filter = request.args.get("subject", "").strip()
    class_filter = request.args.get("class_name", "").strip()
    sql = "SELECT * FROM questions WHERE 1=1"
    params = []
    if subject_filter:
        sql += " AND subject = ?"
        params.append(subject_filter)
    scope_sql, scope_params = scoped_question_sql(current_user())
    sql += scope_sql
    params.extend(scope_params)
    sql += " ORDER BY id DESC"
    return render_template(
        "questions.html", questions=[row for row in query(sql, params) if class_matches(row["class_name"], class_filter)],
        subjects=teacher_subjects() if current_user()["role"] == "teacher" else category_values("managed_subjects", "SELECT DISTINCT subject AS value FROM questions ORDER BY subject"),
        classes=class_group_options(),
        subject_filter=subject_filter, class_filter=class_filter,
        teacher_subjects=teacher_subjects(),
    )


@app.post("/questions/clear")
@login_required("admin", "teacher")
def clear_questions():
    user = current_user()
    if user["role"] == "admin":
        scope_sql = "1=1"
        scope_params = []
    else:
        subjects = teacher_subjects(user)
        if subjects:
            placeholders = ",".join("?" for _ in subjects)
            scope_sql = f"(created_by = ? OR subject IN ({placeholders}))"
            scope_params = [user["id"], *subjects]
        else:
            scope_sql = "created_by = ?"
            scope_params = [user["id"]]
    protected_sql = "NOT EXISTS (SELECT 1 FROM exam_questions eq WHERE eq.question_id = questions.id)"
    eligible = query(
        f"SELECT COUNT(*) AS count FROM questions WHERE {scope_sql} AND {protected_sql}",
        scope_params, one=True,
    )["count"]
    visible = query(
        f"SELECT COUNT(*) AS count FROM questions WHERE {scope_sql}",
        scope_params, one=True,
    )["count"]
    execute(f"DELETE FROM questions WHERE {scope_sql} AND {protected_sql}", scope_params)
    preserved = visible - eligible
    if preserved:
        flash(f"Cleared {eligible} unused question(s). Kept {preserved} question(s) already used in exams.", "success")
    else:
        flash(f"Cleared {eligible} unused question(s).", "success")
    return redirect(url_for("questions"))


@app.get("/questions/offline-template")
def offline_question_template():
    return send_file(
        BASE_DIR / "static" / "teacher-question-form.html",
        as_attachment=True,
        download_name="teacher-question-form.html",
        mimetype="text/html",
    )


@app.post("/questions/import-offline")
@login_required("admin", "teacher")
def import_offline_questions():
    upload = request.files.get("question_file")
    pasted_json = request.form.get("question_json", "").strip()
    if (not upload or not upload.filename) and not pasted_json:
        flash("Choose an exported question file first.", "error")
        return redirect(url_for("questions"))
    try:
        payload = json.loads(pasted_json) if pasted_json else json.load(upload.stream)
        questions = payload.get("questions") if isinstance(payload, dict) else payload
        if not isinstance(questions, list) or not questions:
            raise ValueError("The question file does not contain any questions.")
        metadata = payload if isinstance(payload, dict) else {}
        user = current_user()
        records = []
        for question_number, item in enumerate(questions, start=1):
            if not isinstance(item, dict):
                raise ValueError("Every saved question must be an object.")
            subject = str(item.get("subject", metadata.get("subject", ""))).strip()
            if user["role"] == "teacher" and subject not in teacher_subjects(user):
                raise ValueError(f"You cannot import questions for {subject or 'an unassigned subject'}.")
            values = (
                subject,
                str(item.get("topic", metadata.get("topic", ""))).strip(),
                str(item.get("class_name", metadata.get("class_name", ""))).strip(),
                "",
                str(item.get("stem", "")).strip(),
                str(item.get("option_a", "")).strip(),
                str(item.get("option_b", "")).strip(),
                str(item.get("option_c", "")).strip(),
                str(item.get("option_d", "")).strip(),
                str(item.get("correct_option", "")).strip().upper(),
                str(item.get("difficulty", metadata.get("difficulty", "medium"))).strip().lower(),
                str(item.get("explanation", "")).strip(),
                str(item.get("standard", "")).strip(),
                user["id"],
                datetime.now().isoformat(timespec="seconds"),
            )
            required_fields = (
                ("subject", values[0]),
                ("topic", values[1]),
                ("question text", values[4]),
                ("option A", values[5]),
                ("option B", values[6]),
                ("option C", values[7]),
                ("option D", values[8]),
            )
            missing_fields = [label for label, value in required_fields if not value]
            if missing_fields:
                raise ValueError(
                    f"Question {question_number} is missing: {', '.join(missing_fields)}."
                )
            if values[9] not in {"A", "B", "C", "D"}:
                raise ValueError("Each question must have a correct answer of A, B, C, or D.")
            if values[10] not in {"easy", "medium", "hard"}:
                raise ValueError("Difficulty must be Easy, Medium, or Hard.")
            records.append(values)

        def duplicate_key(subject, stem):
            return normalized_name(subject), normalized_name(stem)

        existing_keys = {
            duplicate_key(row["subject"], row["stem"])
            for row in query("SELECT subject, stem FROM questions")
        }
        unique_records = []
        skipped_duplicates = 0
        for values in records:
            key = duplicate_key(values[0], values[4])
            if key in existing_keys:
                skipped_duplicates += 1
                continue
            existing_keys.add(key)
            unique_records.append(values)

        for values in unique_records:
            execute(
                """INSERT INTO questions
                (subject, topic, class_name, image_path, stem, option_a, option_b, option_c, option_d,
                 correct_option, difficulty, explanation, standard, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                values,
            )
        imported = len(unique_records)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        flash(f"Could not import questions: {error}", "error")
    else:
        flash(
            f"Imported {imported} question{'s' if imported != 1 else ''}; "
            f"skipped {skipped_duplicates} duplicate{'s' if skipped_duplicates != 1 else ''}.",
            "success",
        )
    return redirect(url_for("questions"))


@app.route("/questions/manual", methods=["GET", "POST"])
@login_required("admin", "teacher")
def manual_question():
    if request.method == "POST":
        if current_user()["role"] == "teacher" and request.form.get("subject", "").strip() not in teacher_subjects():
            flash("You can only create questions for your assigned subjects.", "error")
            return redirect(url_for("manual_question"))
        stems = request.form.getlist("stem[]") or [request.form.get("stem", "")]
        option_a = request.form.getlist("option_a[]") or [request.form.get("option_a", "")]
        option_b = request.form.getlist("option_b[]") or [request.form.get("option_b", "")]
        option_c = request.form.getlist("option_c[]") or [request.form.get("option_c", "")]
        option_d = request.form.getlist("option_d[]") or [request.form.get("option_d", "")]
        correct_options = request.form.getlist("correct_option[]") or [request.form.get("correct_option", "")]
        images = request.files.getlist("question_image[]") or [request.files.get("question_image")]
        fields = [stems, option_a, option_b, option_c, option_d, correct_options]
        if not all(len(field) == len(stems) for field in fields):
            flash("Each manual question must include all four answer choices and a correct option.", "error")
            return redirect(url_for("manual_question"))
        if not stems or not all(stem.strip() for stem in stems):
            flash("Add at least one complete manual question.", "error")
            return redirect(url_for("manual_question"))
        try:
            for index, stem in enumerate(stems):
                image_path = save_question_image(images[index] if index < len(images) else None)
                values = (
                    request.form["subject"].strip(), request.form["topic"].strip(),
                    request.form.get("class_name", "").strip(), image_path, stem.strip(),
                    option_a[index].strip(), option_b[index].strip(),
                    option_c[index].strip(), option_d[index].strip(),
                    correct_options[index], request.form["difficulty"],
                    request.form.get("explanation", "").strip(), request.form.get("standard", "").strip(),
                    current_user()["id"], datetime.now().isoformat(timespec="seconds"),
                )
                if not all((values[0], values[1], values[2], values[4], values[5], values[6], values[7], values[8], values[9])):
                    raise ValueError("Subject, topic, question, all answers, and correct option are required.")
                execute(
                """INSERT INTO questions
                (subject, topic, class_name, image_path, stem, option_a, option_b, option_c, option_d,
                 correct_option, difficulty, explanation, standard, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                values,
                )
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("manual_question"))
        flash(f"Added {len(stems)} manual question{'s' if len(stems) != 1 else ''}.", "success")
        return redirect(url_for("questions"))
    return render_template(
        "question_manual.html",
        subjects=teacher_subjects() if current_user()["role"] == "teacher" else category_values("managed_subjects", "SELECT DISTINCT subject AS value FROM questions ORDER BY subject"),
        classes=class_group_options(),
    )


@app.route("/questions/<int:question_id>/edit", methods=["GET", "POST"])
@login_required("admin", "teacher")
def edit_question(question_id):
    question = query("SELECT * FROM questions WHERE id = ?", (question_id,), one=True)
    if not question:
        flash("Question not found.", "error")
        return redirect(url_for("questions"))
    if current_user()["role"] == "teacher" and question["subject"] not in teacher_subjects():
        flash("Teachers can edit only questions in their assigned subjects.", "error")
        return redirect(url_for("questions"))
    if request.method == "POST":
        submitted = {
            "subject": request.form.get("subject", "").strip(),
            "topic": request.form.get("topic", "").strip(),
            "class_name": request.form.get("class_name", "").strip(),
            "stem": request.form.get("stem", "").strip(),
            "option_a": request.form.get("option_a", "").strip(),
            "option_b": request.form.get("option_b", "").strip(),
            "option_c": request.form.get("option_c", "").strip(),
            "option_d": request.form.get("option_d", "").strip(),
            "correct_option": request.form.get("correct_option", "").strip().upper(),
            "difficulty": request.form.get("difficulty", "").strip().lower(),
            "explanation": request.form.get("explanation", "").strip(),
            "standard": request.form.get("standard", "").strip(),
        }
        required_fields = (
            ("subject", submitted["subject"]),
            ("topic", submitted["topic"]),
            ("question stem", submitted["stem"]),
            ("option A", submitted["option_a"]),
            ("option B", submitted["option_b"]),
            ("option C", submitted["option_c"]),
            ("option D", submitted["option_d"]),
        )
        missing_fields = [label for label, value in required_fields if not value]
        if missing_fields:
            flash(f"Please provide: {', '.join(missing_fields)}.", "error")
            return render_template("question_edit.html", question={**dict(question), **submitted})
        user = current_user()
        if user["role"] == "teacher" and submitted["subject"] not in teacher_subjects(user):
            flash("You can only save questions for your assigned subjects.", "error")
            return render_template("question_edit.html", question={**dict(question), **submitted})
        if submitted["correct_option"] not in {"A", "B", "C", "D"}:
            flash("Choose a correct option from A, B, C, or D.", "error")
            return render_template("question_edit.html", question={**dict(question), **submitted})
        if submitted["difficulty"] not in {"easy", "medium", "hard"}:
            flash("Choose a valid difficulty.", "error")
            return render_template("question_edit.html", question={**dict(question), **submitted})
        try:
            uploaded_image = save_question_image(request.files.get("question_image"))
        except ValueError as error:
            flash(str(error), "error")
            return render_template("question_edit.html", question={**dict(question), **submitted})
        image_path = uploaded_image or question["image_path"]
        values = (
            submitted["subject"], submitted["topic"], submitted["class_name"], image_path,
            submitted["stem"], submitted["option_a"], submitted["option_b"],
            submitted["option_c"], submitted["option_d"], submitted["correct_option"],
            submitted["difficulty"], submitted["explanation"], submitted["standard"],
            question_id,
        )
        execute(
            """UPDATE questions SET subject=?, topic=?, class_name=?, image_path=?, stem=?, option_a=?, option_b=?,
            option_c=?, option_d=?, correct_option=?, difficulty=?, explanation=?, standard=? WHERE id=?""",
            values,
        )
        flash("Question updated.", "success")
        return redirect(url_for("questions"))
    return render_template("question_edit.html", question=question)


@app.post("/questions/<int:question_id>/delete")
@login_required("admin", "teacher")
def delete_question(question_id):
    question = query("SELECT created_by, subject FROM questions WHERE id = ?", (question_id,), one=True)
    user = current_user()
    if not question or (user["role"] == "teacher" and question["subject"] not in teacher_subjects(user)):
        flash("Teachers can delete only questions in their assigned subjects.", "error")
        return redirect(url_for("questions"))
    if query("SELECT 1 FROM exam_questions WHERE question_id = ?", (question_id,), one=True):
        flash("This question is part of an exam and cannot be deleted.", "error")
        return redirect(url_for("questions"))
    execute("DELETE FROM questions WHERE id = ?", (question_id,))
    flash("Question deleted.", "success")
    return redirect(url_for("questions"))


@app.post("/admin/users/<int:user_id>/delete")
@login_required("admin")
def delete_user(user_id):
    account = query("SELECT username, role FROM users WHERE id = ?", (user_id,), one=True)
    if not account or account["role"] == "admin":
        flash("Only teacher and student accounts can be deleted here.", "error")
    elif user_id == current_user()["id"]:
        flash("You cannot delete your own account.", "error")
    else:
        execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))
        flash(f"{account['role'].capitalize()} access removed.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/users/<int:user_id>/status")
@login_required("admin")
def update_user_status(user_id):
    account = query("SELECT role, active FROM users WHERE id = ?", (user_id,), one=True)
    if not account or account["role"] == "admin":
        flash("Only teacher and student accounts can be managed here.", "error")
    else:
        execute("UPDATE users SET active = ? WHERE id = ?", (int(request.form.get("active") == "1"), user_id))
        flash("User access updated.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/users/<int:user_id>/classes")
@login_required("admin")
def update_teacher_classes(user_id):
    teacher = query("SELECT id FROM users WHERE id = ? AND role = 'teacher'", (user_id,), one=True)
    selected = list(dict.fromkeys(request.form.getlist("class_names")))
    allowed = set(class_options())
    if not teacher:
        flash("Teacher account not found.", "error")
        return redirect(url_for("admin", role="teacher", _anchor="users"))
    if any(class_name not in allowed for class_name in selected):
        flash("Choose only classes configured by the school administrator.", "error")
        return redirect(url_for("admin", role="teacher", _anchor="users"))
    connection = db()
    try:
        if DB_ENGINE == "mysql":
            connection.begin()
        else:
            connection.execute("BEGIN IMMEDIATE")
        execute_on_connection(
            connection,
            "DELETE FROM teacher_class_assignments WHERE teacher_id = ?",
            (user_id,),
        )
        for class_name in selected:
            execute_on_connection(
                connection,
                "INSERT INTO teacher_class_assignments(teacher_id, class_name) VALUES (?, ?)",
                (user_id, class_name),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    flash(f"Saved {len(selected)} assigned class(es) for the teacher.", "success")
    return redirect(url_for("admin", role="teacher", _anchor="users"))


@app.post("/admin/users/<int:user_id>/remove")
@login_required("admin")
def remove_user(user_id):
    account = query("SELECT role FROM users WHERE id = ?", (user_id,), one=True)
    if not account or account["role"] == "admin" or user_id == current_user()["id"]:
        flash("This administrator account cannot be permanently removed here.", "error")
    else:
        execute("DELETE FROM responses WHERE attempt_id IN (SELECT id FROM attempts WHERE student_id = ?)", (user_id,))
        execute("DELETE FROM rewrite_permissions WHERE attempt_id IN (SELECT id FROM attempts WHERE student_id = ?)", (user_id,))
        execute("DELETE FROM fullscreen_exit_events WHERE attempt_id IN (SELECT id FROM attempts WHERE student_id = ?)", (user_id,))
        execute("DELETE FROM attempts WHERE student_id = ?", (user_id,))
        execute("DELETE FROM users WHERE id = ?", (user_id,))
        flash("User permanently removed.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/exams/<int:exam_id>/publish")
@login_required("admin")
def publish_exam(exam_id):
    exam = query("SELECT published, title FROM exams WHERE id = ?", (exam_id,), one=True)
    if not exam:
        flash("Exam not found.", "error")
    else:
        execute("UPDATE exams SET published = ? WHERE id = ?", (int(not exam["published"]), exam_id))
        flash(f"{exam['title']} is now {'published' if not exam['published'] else 'unpublished'}.", "success")
    if request.form.get("return_to") == "dashboard":
        return redirect(url_for("dashboard"))
    return redirect(url_for("admin"))


@app.post("/admin/exams/<int:exam_id>/remove")
@login_required("admin")
def remove_exam(exam_id):
    exam = query("SELECT title FROM exams WHERE id = ?", (exam_id,), one=True)
    if not exam:
        flash("Exam not found.", "error")
    else:
        execute("DELETE FROM responses WHERE attempt_id IN (SELECT id FROM attempts WHERE exam_id = ?)", (exam_id,))
        execute("DELETE FROM rewrite_permissions WHERE attempt_id IN (SELECT id FROM attempts WHERE exam_id = ?)", (exam_id,))
        execute("DELETE FROM fullscreen_exit_events WHERE attempt_id IN (SELECT id FROM attempts WHERE exam_id = ?)", (exam_id,))
        execute("DELETE FROM attempts WHERE exam_id = ?", (exam_id,))
        execute("DELETE FROM exam_questions WHERE exam_id = ?", (exam_id,))
        execute("DELETE FROM exams WHERE id = ?", (exam_id,))
        flash(f"{exam['title']} was permanently removed.", "success")
    return redirect(url_for("admin"))


@app.route("/exams/new", methods=["GET", "POST"])
@login_required("admin", "teacher")
def new_exam():
    subject_filter = request.args.get("subject", "").strip()
    class_filter = request.args.get("class_name", "").strip()
    question_sql = "SELECT * FROM questions WHERE 1=1"
    question_params = []
    if subject_filter:
        question_sql += " AND subject = ?"
        question_params.append(subject_filter)
    scope_sql, scope_params = scoped_question_sql(current_user())
    question_sql += scope_sql
    question_params.extend(scope_params)
    question_sql += " ORDER BY subject, topic, id"
    available = [row for row in query(question_sql, question_params) if class_matches(row["class_name"], class_filter)]
    if request.method == "POST":
        selected = request.form.getlist("question_ids")
        title = request.form.get("title", "").strip()
        subject = request.form.get("subject", "").strip()
        if not title or not subject or not selected:
            flash("Provide an exam title and subject, and select at least one question.", "error")
        elif current_user()["role"] == "teacher" and subject not in teacher_subjects():
            flash("You can only create exams for your assigned subjects.", "error")
        else:
            exam_id = execute(
                """INSERT INTO exams(title, subject, class_name, exam_type, instructions, duration_minutes, created_by, published, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    title, subject,
                    request.form["class_name"].strip(), request.form["exam_type"], request.form["instructions"], int(request.form["duration_minutes"]),
                    current_user()["id"], int("published" in request.form),
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            for position, question_id in enumerate(selected, 1):
                execute("INSERT INTO exam_questions(exam_id, question_id, position) VALUES (?, ?, ?)", (exam_id, int(question_id), position))
            flash("Exam created.", "success")
            return redirect(url_for("dashboard"))
    return render_template(
        "exam_new.html", questions=available, exam_types=EXAM_TYPES,
        subjects=category_values("managed_subjects", "SELECT DISTINCT subject AS value FROM questions ORDER BY subject"),
        teacher_subjects=teacher_subjects(),
        classes=class_group_options(),
        subject_filter=subject_filter, class_filter=class_filter,
    )


@app.route("/exams/<int:exam_id>/take", methods=["GET", "POST"])
@login_required("student")
def take_exam(exam_id):
    exam = query("SELECT * FROM exams WHERE id = ? AND published = 1", (exam_id,), one=True)
    if not exam:
        flash("Exam is not available.", "error")
        return redirect(url_for("dashboard"))
    existing = query(
        "SELECT id, started_at, submitted_at FROM attempts WHERE exam_id = ? AND student_id = ?",
        (exam_id, current_user()["id"]), one=True,
    )
    permission = query(
        "SELECT id FROM rewrite_permissions WHERE attempt_id = ?",
        (existing["id"],), one=True,
    ) if existing else None
    if existing and existing["submitted_at"] and not permission:
        flash("You have already submitted this exam.", "error")
        return redirect(url_for("dashboard"))
    if existing and existing["submitted_at"] and permission:
        # Reuse the attempt row with a fresh timer. This avoids a unique-key
        # collision if the student opens the rewrite link more than once.
        now = datetime.now().isoformat(timespec="seconds")
        execute("DELETE FROM responses WHERE attempt_id = ?", (existing["id"],))
        execute("DELETE FROM fullscreen_exit_events WHERE attempt_id = ?", (existing["id"],))
        execute("DELETE FROM rewrite_permissions WHERE id = ?", (permission["id"],))
        execute(
            "UPDATE attempts SET score = 0, total = 0, started_at = ?, submitted_at = '', fullscreen_exits = 0 WHERE id = ?",
            (now, existing["id"]),
        )
        existing = query(
            "SELECT id, started_at, submitted_at FROM attempts WHERE id = ?",
            (existing["id"],), one=True,
        )
        permission = None
    if existing:
        try:
            started = datetime.fromisoformat(existing["started_at"])
        except (TypeError, ValueError):
            started = datetime.now()
            execute(
                "UPDATE attempts SET started_at = ?, submitted_at = '', fullscreen_exits = 0 WHERE id = ?",
                (started.isoformat(timespec="seconds"), existing["id"]),
            )
            execute("DELETE FROM fullscreen_exit_events WHERE attempt_id = ?", (existing["id"],))
            existing = query(
                "SELECT id, started_at, submitted_at FROM attempts WHERE id = ?",
                (existing["id"],), one=True,
            )
    questions = query("SELECT q.* FROM questions q JOIN exam_questions eq ON eq.question_id=q.id WHERE eq.exam_id=? ORDER BY eq.position", (exam_id,))
    if request.method == "POST":
        if not existing:
            flash("Start the exam before submitting answers.", "error")
            return redirect(url_for("dashboard"))
        if (datetime.now() - started).total_seconds() >= exam["duration_minutes"] * 60:
            save_attempt_answers(existing["id"], {}, questions, submit=True)
            return redirect(url_for("exam_result", exam_id=exam_id))
        answers = {}
        for question in questions:
            field = f"question_{question['id']}"
            if field in request.form:
                answer = request.form[field]
                if answer not in ("A", "B", "C", "D"):
                    flash("An answer was invalid. Please review your responses and try again.", "error")
                    return redirect(url_for("take_exam", exam_id=exam_id))
                answers[question["id"]] = answer
        save_attempt_answers(existing["id"], answers, questions, submit=True)
        return redirect(url_for("exam_result", exam_id=exam_id))
    if not existing:
        now = datetime.now().isoformat(timespec="seconds")
        try:
            execute(
                "INSERT INTO attempts(exam_id, student_id, score, total, started_at, submitted_at) VALUES (?, ?, 0, ?, ?, '')",
                (exam_id, current_user()["id"], len(questions), now),
            )
        except DBIntegrityError:
            pass
        existing = query(
            "SELECT id, started_at, submitted_at FROM attempts WHERE exam_id = ? AND student_id = ?",
            (exam_id, current_user()["id"]), one=True,
        )
    started = datetime.fromisoformat(existing["started_at"])
    elapsed = max(0, int((datetime.now() - started).total_seconds()))
    remaining_seconds = max(0, exam["duration_minutes"] * 60 - elapsed)
    if remaining_seconds == 0:
        save_attempt_answers(existing["id"], {}, questions, submit=True)
        return redirect(url_for("exam_result", exam_id=exam_id))
    saved_answers = {
        row["question_id"]: row["answer"]
        for row in query(
            "SELECT question_id, answer FROM responses WHERE attempt_id = ?",
            (existing["id"],),
        )
    }
    return render_template(
        "take_exam.html", exam=exam, questions=questions,
        remaining_seconds=remaining_seconds, attempt_id=existing["id"],
        attempt_started_at=existing["started_at"], saved_answers=saved_answers,
    )


@app.post("/exams/<int:exam_id>/save")
@login_required("student")
def save_exam_answers(exam_id):
    attempt = query(
        """SELECT a.id, a.started_at, a.submitted_at, e.duration_minutes
        FROM attempts a JOIN exams e ON e.id = a.exam_id
        WHERE a.exam_id = ? AND a.student_id = ?""",
        (exam_id, current_user()["id"]), one=True,
    )
    if not attempt:
        return jsonify(error="No active attempt was found for this examination."), 404
    if not request.is_json:
        return jsonify(error="Answer updates must use JSON."), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        return jsonify(error="The answer update is invalid."), 400
    questions = query(
        """SELECT q.id, q.correct_option FROM questions q
        JOIN exam_questions eq ON eq.question_id = q.id
        WHERE eq.exam_id = ? ORDER BY eq.position""",
        (exam_id,),
    )
    valid_question_ids = {question["id"] for question in questions}
    answers = {}
    try:
        for raw_id, answer in payload["answers"].items():
            question_id = int(raw_id)
            if question_id not in valid_question_ids or answer not in ("", "A", "B", "C", "D"):
                return jsonify(error="An answer update contained an invalid question or choice."), 400
            answers[question_id] = answer
        started = datetime.fromisoformat(attempt["started_at"])
    except (TypeError, ValueError):
        return jsonify(error="The answer update or attempt timer is invalid."), 400
    expired = (datetime.now() - started).total_seconds() >= attempt["duration_minutes"] * 60
    if attempt["submitted_at"]:
        return jsonify(status="submitted", result_url=url_for("exam_result", exam_id=exam_id))
    if expired:
        answers = {}
    result = save_attempt_answers(
        attempt["id"], answers, questions,
        submit=payload.get("submit") is True or expired,
    )
    if result == "missing":
        return jsonify(error="The exam attempt could not be found."), 404
    if result == "submitted":
        return jsonify(status="submitted", result_url=url_for("exam_result", exam_id=exam_id))
    return jsonify(status="saved")


@app.post("/exams/<int:exam_id>/fullscreen-exit")
@login_required("student")
def record_fullscreen_exit(exam_id):
    attempt = query(
        """SELECT a.id, a.started_at, a.submitted_at, a.fullscreen_exits, e.duration_minutes
        FROM attempts a JOIN exams e ON e.id = a.exam_id
        WHERE a.exam_id = ? AND a.student_id = ?""",
        (exam_id, current_user()["id"]), one=True,
    )
    if not attempt:
        return jsonify(error="No active attempt was found for this examination."), 404
    if attempt["submitted_at"]:
        return jsonify(
            status="submitted", reason="already_submitted",
            violations=attempt["fullscreen_exits"],
            result_url=url_for("exam_result", exam_id=exam_id),
        )
    payload = request.get_json(silent=True)
    event_id = payload.get("event_id") if isinstance(payload, dict) else None
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", event_id):
        return jsonify(error="The fullscreen violation event is invalid."), 400
    try:
        started = datetime.fromisoformat(attempt["started_at"])
    except (TypeError, ValueError):
        return jsonify(error="The attempt timer is invalid."), 400
    questions = query(
        """SELECT q.id, q.correct_option FROM questions q
        JOIN exam_questions eq ON eq.question_id = q.id
        WHERE eq.exam_id = ? ORDER BY eq.position""",
        (exam_id,),
    )
    expired = (datetime.now() - started).total_seconds() >= attempt["duration_minutes"] * 60
    if expired:
        save_attempt_answers(attempt["id"], {}, questions, submit=True)
        return jsonify(
            status="submitted", reason="time_expired",
            violations=attempt["fullscreen_exits"],
            result_url=url_for("exam_result", exam_id=exam_id),
        )

    insert_event_sql = (
        "INSERT IGNORE INTO fullscreen_exit_events(attempt_id, event_id) VALUES (?, ?)"
        if DB_ENGINE == "mysql"
        else "INSERT OR IGNORE INTO fullscreen_exit_events(attempt_id, event_id) VALUES (?, ?)"
    )
    execute(insert_event_sql, (attempt["id"], event_id))
    execute(
        """UPDATE attempts SET fullscreen_exits = (
            SELECT COUNT(*) FROM fullscreen_exit_events WHERE attempt_id = ?
        ) WHERE id = ? AND submitted_at = ''""",
        (attempt["id"], attempt["id"]),
    )
    violations = query(
        "SELECT fullscreen_exits FROM attempts WHERE id = ?",
        (attempt["id"],), one=True,
    )["fullscreen_exits"]
    if violations >= 4:
        save_attempt_answers(attempt["id"], {}, questions, submit=True)
        return jsonify(
            status="submitted", reason="fullscreen_limit", violations=violations,
            result_url=url_for("exam_result", exam_id=exam_id),
        )
    return jsonify(status="warning", violations=violations, remaining=4 - violations)


@app.get("/exams/<int:exam_id>/result")
@login_required("student")
def exam_result(exam_id):
    result = query(
        """SELECT e.*, a.started_at, a.submitted_at FROM attempts a
        JOIN exams e ON e.id = a.exam_id
        WHERE a.exam_id = ? AND a.student_id = ? AND a.submitted_at != ''""",
        (exam_id, current_user()["id"]), one=True,
    )
    if not result:
        flash("No submitted result was found for this examination.", "error")
        return redirect(url_for("dashboard"))
    try:
        started = datetime.fromisoformat(result["started_at"])
        submitted = datetime.fromisoformat(result["submitted_at"])
        force_submitted = (submitted - started).total_seconds() >= result["duration_minutes"] * 60
    except (TypeError, ValueError):
        force_submitted = False
    return render_template("result.html", exam=result, force_submitted=force_submitted)


@app.post("/admin/rewrite/<int:attempt_id>")
@login_required("admin")
def grant_rewrite(attempt_id):
    attempt = query(
        "SELECT a.id, u.full_name, e.title FROM attempts a JOIN users u ON u.id=a.student_id JOIN exams e ON e.id=a.exam_id WHERE a.id=?",
        (attempt_id,), one=True
    )
    if not attempt:
        flash("Attempt not found.", "error")
    else:
        if DB_ENGINE == "mysql":
            execute(
                """INSERT INTO rewrite_permissions(attempt_id, granted_by, granted_at)
                VALUES (?, ?, ?) ON DUPLICATE KEY UPDATE granted_by = VALUES(granted_by), granted_at = VALUES(granted_at)""",
                (attempt_id, current_user()["id"], datetime.now().isoformat(timespec="seconds")),
            )
        else:
            execute(
                "INSERT OR REPLACE INTO rewrite_permissions(attempt_id, granted_by, granted_at) VALUES (?, ?, ?)",
                (attempt_id, current_user()["id"], datetime.now().isoformat(timespec="seconds")),
            )
        flash(f"Rewrite access granted to {attempt['full_name']} for {attempt['title']}.", "success")
    return redirect(url_for("admin"))


@app.route("/rankings")
@login_required("admin", "teacher")
def rankings():
    overall_rows = ranking_tables()
    class_values = [row["class_name"] for row in query("SELECT DISTINCT class_name FROM users WHERE role='student' AND class_name != ''")]
    user = current_user()
    if user["role"] == "teacher":
        class_values = [name for name in class_values if name in teacher_classes(user)]
    return render_template(
        "rankings.html", overall_rows=overall_rows,
        classes=sorted(set(class_values + [class_group(value) for value in class_values])),
        subjects=teacher_subjects(user) if user["role"] == "teacher" else [row["subject"] for row in query("SELECT DISTINCT subject FROM exams ORDER BY subject")],
        exam_types=EXAM_TYPES, exam_type_filter=request.args.get("exam_type", ""),
        class_filter=request.args.get("class_name", ""), subject_filter=request.args.get("subject", ""),
    )


@app.route("/analytics")
@login_required("admin", "teacher")
def analytics():
    class_filter = request.args.get("class_name", "").strip()
    subject_filter = request.args.get("subject", "").strip()
    exam_type_filter = request.args.get("exam_type", "").strip()
    rows = query(
        """SELECT u.full_name, u.class_name, e.subject, e.exam_type,
        a.score, a.total
        FROM attempts a
        JOIN users u ON u.id = a.student_id
        JOIN exams e ON e.id = a.exam_id
        WHERE u.role = 'student' AND a.submitted_at != ''"""
    )
    records = [dict(row) for row in rows]
    user = current_user()
    if user["role"] == "teacher":
        assigned_classes = set(teacher_classes(user))
        records = [
            row for row in records
            if row["subject"] in teacher_subjects(user) and row["class_name"] in assigned_classes
        ]
    if class_filter:
        records = [row for row in records if class_matches(row["class_name"], class_filter)]
    if subject_filter:
        records = [row for row in records if row["subject"] == subject_filter]
    if exam_type_filter in EXAM_TYPES:
        records = [row for row in records if row["exam_type"] == exam_type_filter]
    frame = pd.DataFrame(records)
    if frame.empty:
        class_chart, subject_chart, type_chart, distribution = [], [], [], []
        stats = {"students": 0, "submissions": 0, "average": 0, "pass_rate": 0}
    else:
        frame["percentage"] = (frame["score"] / frame["total"] * 100).round(1)
        class_chart = frame.groupby(frame["class_name"].map(class_group), as_index=False).agg(
            average=("percentage", "mean"), submissions=("percentage", "count")
        ).round(1).to_dict("records")
        class_chart = [{"label": row["class_name"], "average": row["average"], "submissions": row["submissions"]} for row in class_chart]
        subject_chart = frame.groupby("subject", as_index=False).agg(
            average=("percentage", "mean"), submissions=("percentage", "count")
        ).round(1).to_dict("records")
        type_chart = frame.groupby("exam_type", as_index=False).agg(
            average=("percentage", "mean"), submissions=("percentage", "count")
        ).round(1).to_dict("records")
        bins = pd.cut(frame["percentage"], bins=[-1, 39, 49, 59, 69, 100], labels=["0-39", "40-49", "50-59", "60-69", "70-100"])
        distribution = [{"label": str(label), "count": int((bins == label).sum())} for label in bins.cat.categories]
        stats = {
            "students": int(frame["full_name"].nunique()),
            "submissions": int(len(frame)),
            "average": round(float(frame["percentage"].mean()), 1),
            "pass_rate": round(float((frame["percentage"] >= 50).mean() * 100), 1),
        }
    return render_template(
        "analytics.html",
        class_chart=class_chart, subject_chart=subject_chart,
        type_chart=type_chart, distribution=distribution, stats=stats,
        classes=(
            teacher_classes(user)
            if user["role"] == "teacher"
            else sorted(set([row["class_name"] for row in query("SELECT DISTINCT class_name FROM users WHERE role='student' AND class_name != ''")] + class_group_options()))
        ),
        subjects=teacher_subjects(user) if user["role"] == "teacher" else category_values("managed_subjects", "SELECT DISTINCT subject AS value FROM questions ORDER BY subject"),
        exam_types=EXAM_TYPES, class_filter=class_filter,
        subject_filter=subject_filter, exam_type_filter=exam_type_filter,
    )


@app.get("/reports/results.csv")
@login_required("admin", "teacher")
def results_csv():
    class_filter = request.args.get("class_name", "").strip()
    exam_type_filter = request.args.get("exam_type", "").strip()
    rows = query(
        """SELECT u.full_name, u.username, u.class_name, e.title, e.subject, e.exam_type,
        a.score, a.total, a.submitted_at
        FROM attempts a
        JOIN users u ON u.id = a.student_id
        JOIN exams e ON e.id = a.exam_id
        WHERE u.role = 'student' AND a.submitted_at != ''
        ORDER BY u.class_name, u.full_name, e.exam_type, e.title"""
    )
    records = [dict(row) for row in rows]
    if current_user()["role"] == "teacher":
        allowed_subjects = set(teacher_subjects())
        allowed_classes = set(teacher_classes())
        records = [
            row for row in records
            if row["subject"] in allowed_subjects and row["class_name"] in allowed_classes
        ]
    if class_filter:
        records = [row for row in records if row["class_name"] == class_filter or class_group(row["class_name"]) == class_filter]
        if any(row["class_name"] != class_filter for row in records):
            for row in records:
                row["class_name"] = class_filter
    if exam_type_filter in EXAM_TYPES:
        records = [row for row in records if row["exam_type"] == exam_type_filter]
    frame = pd.DataFrame(records)
    if frame.empty:
        frame = pd.DataFrame(columns=["class_name", "full_name", "username", "overall_score", "overall_total", "overall_percentage"])
    else:
        summary = frame.groupby(["class_name", "full_name", "username"], as_index=False).agg(
            overall_score=("score", "sum"), overall_total=("total", "sum")
        )
        summary["overall_percentage"] = (
            summary["overall_score"] / summary["overall_total"] * 100
        ).round(1)
        for exam_type in sorted(frame["exam_type"].dropna().unique()):
            type_frame = frame[frame["exam_type"] == exam_type]
            type_summary = type_frame.groupby(
                ["class_name", "full_name", "username"], as_index=False
            ).agg(score=("score", "sum"), total=("total", "sum"))
            key = re.sub(r"[^a-z0-9]+", "_", exam_type.lower()).strip("_")
            type_summary[f"{key}_score"] = type_summary["score"]
            type_summary[f"{key}_total"] = type_summary["total"]
            type_summary[f"{key}_percentage"] = (
                type_summary["score"] / type_summary["total"] * 100
            ).round(1)
            summary = summary.merge(
                type_summary.drop(columns=["score", "total"]),
                on=["class_name", "full_name", "username"], how="left",
            )
        frame = summary
    output = io.StringIO()
    frame.to_csv(output, index=False)
    output.seek(0)
    download = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    suffix = re.sub(r"[^a-z0-9]+", "-", class_filter.lower()).strip("-") or "all-classes"
    return send_file(download, mimetype="text/csv", as_attachment=True, download_name=f"student-results-{suffix}.csv")


def completed_result_records(user, class_filter="", subject_filter="", exam_type_filter=""):
    rows = query(
        """SELECT a.id, u.full_name, u.username, u.class_name, e.title, e.subject,
        e.exam_type, a.score, a.total, a.submitted_at
        FROM attempts a
        JOIN users u ON u.id = a.student_id
        JOIN exams e ON e.id = a.exam_id
        WHERE u.role = 'student' AND a.submitted_at != ''
        ORDER BY a.submitted_at DESC, u.class_name, u.full_name"""
    )
    records = [dict(row) for row in rows]
    if user["role"] == "teacher":
        allowed_subjects = set(teacher_subjects(user))
        allowed_classes = set(teacher_classes(user))
        records = [
            row for row in records
            if row["subject"] in allowed_subjects and row["class_name"] in allowed_classes
        ]
    if class_filter:
        records = [row for row in records if class_matches(row["class_name"], class_filter)]
    if subject_filter:
        records = [row for row in records if row["subject"] == subject_filter]
    if exam_type_filter in EXAM_TYPES:
        records = [row for row in records if row["exam_type"] == exam_type_filter]
    for record in records:
        record["percentage"] = round(record["score"] / record["total"] * 100, 1) if record["total"] else 0
    return records


@app.get("/reports/results")
@login_required("admin", "teacher")
def staff_results():
    user = current_user()
    class_filter = request.args.get("class_name", "").strip()
    subject_filter = request.args.get("subject", "").strip()
    exam_type_filter = request.args.get("exam_type", "").strip()
    records = completed_result_records(user, class_filter, subject_filter, exam_type_filter)
    if user["role"] == "teacher":
        classes = teacher_classes(user)
        subjects = teacher_subjects(user)
    else:
        classes = class_options()
        subjects = [row["subject"] for row in query(
            """SELECT DISTINCT e.subject FROM exams e JOIN attempts a ON a.exam_id = e.id
            WHERE a.submitted_at != '' ORDER BY e.subject"""
        )]
    classes = sorted(set(classes + [class_group(value) for value in classes]))
    return render_template(
        "results.html",
        results=records,
        classes=classes,
        subjects=subjects,
        exam_types=EXAM_TYPES,
        class_filter=class_filter,
        subject_filter=subject_filter,
        exam_type_filter=exam_type_filter,
    )


@app.get("/reports/results/details.csv")
@login_required("admin", "teacher")
def results_detail_csv():
    user = current_user()
    records = completed_result_records(
        user,
        request.args.get("class_name", "").strip(),
        request.args.get("subject", "").strip(),
        request.args.get("exam_type", "").strip(),
    )
    output = io.StringIO()
    columns = [
        "submitted_at", "class_name", "full_name", "username", "title",
        "subject", "exam_type", "score", "total", "percentage",
    ]
    frame = pd.DataFrame(records, columns=["id", *columns])
    frame[columns].to_csv(output, index=False)
    download = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(
        download,
        mimetype="text/csv",
        as_attachment=True,
        download_name="student-results-detail.csv",
    )


def available_local_backups():
    if not LOCAL_BACKUP_DIR.is_dir():
        return []
    backup_pattern = re.compile(r"assessment-local-backup-\d{8}T\d{12}Z\.zip")
    backups = []
    for path in LOCAL_BACKUP_DIR.iterdir():
        if path.is_file() and not path.is_symlink() and backup_pattern.fullmatch(path.name):
            backups.append({"name": path.name, "size": path.stat().st_size})
    return sorted(backups, key=lambda item: item["name"], reverse=True)


def local_backup_path(filename):
    if not re.fullmatch(r"assessment-local-backup-\d{8}T\d{12}Z\.zip", filename):
        return None
    path = LOCAL_BACKUP_DIR / filename
    if path.is_symlink() or not path.is_file() or path.parent.resolve() != LOCAL_BACKUP_DIR.resolve():
        return None
    return path


@app.post("/admin/backups/create")
@login_required("admin")
def create_local_backup():
    if DB_ENGINE not in {"sqlite", "mysql"}:
        flash("In-app local backup is not available for this database engine.", "error")
        return redirect(url_for("admin", _anchor="local-backups"))
    LOCAL_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"assessment-local-backup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}.zip"
    destination = LOCAL_BACKUP_DIR / filename
    try:
        build_local_backup(DB_ENGINE, DB_PATH, db, UPLOAD_DIR, destination)
    except LOCAL_BACKUP_ERRORS as error:
        if destination.exists():
            destination.unlink()
        flash(f"Local backup could not be created: {error}", "error")
    else:
        flash(f"Local backup created: {filename}", "success")
    return redirect(url_for("admin", _anchor="local-backups"))


@app.get("/admin/backups/<filename>")
@login_required("admin")
def download_local_backup(filename):
    path = local_backup_path(filename)
    if path is None:
        flash("Local backup not found.", "error")
        return redirect(url_for("admin", _anchor="local-backups"))
    return send_file(path, mimetype="application/zip", as_attachment=True, download_name=path.name)


@app.post("/admin/backups/restore")
@login_required("admin")
def restore_school_backup():
    if DB_ENGINE not in {"sqlite", "mysql"}:
        flash("In-app local restore is not available for this database engine.", "error")
        return redirect(url_for("admin", _anchor="local-backups"))
    if not secrets.compare_digest(request.form.get("restore_confirmation", ""), "RESTORE"):
        flash("Type RESTORE to confirm before replacing school data.", "error")
        return redirect(url_for("admin", _anchor="local-backups"))
    filename = request.form.get("backup_name", "")
    source = local_backup_path(filename)
    if source is None:
        flash("Choose an available local backup.", "error")
        return redirect(url_for("admin", _anchor="local-backups"))

    LOCAL_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    safety_filename = f"assessment-local-backup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}.zip"
    safety_path = LOCAL_BACKUP_DIR / safety_filename
    safety_backup_created = False
    try:
        build_local_backup(DB_ENGINE, DB_PATH, db, UPLOAD_DIR, safety_path)
        safety_backup_created = True
        restore_local_backup(DB_ENGINE, DB_PATH, db, UPLOAD_DIR, source)
    except LOCAL_BACKUP_ERRORS as error:
        if not safety_backup_created and safety_path.exists():
            safety_path.unlink()
        recovery_error = None
        if safety_backup_created and DB_ENGINE == "mysql":
            try:
                restore_local_backup(DB_ENGINE, DB_PATH, db, UPLOAD_DIR, safety_path)
            except LOCAL_BACKUP_ERRORS as restore_error:
                recovery_error = restore_error
        message = f"Restore did not complete: {error}. Pre-restore backup: {safety_filename}."
        if safety_backup_created and DB_ENGINE == "mysql" and not recovery_error:
            message += " The pre-restore database and uploads were restored automatically."
        elif recovery_error:
            message += f" Automatic recovery also failed: {recovery_error}."
        flash(message, "error")
        return redirect(url_for("admin", _anchor="local-backups"))

    session.clear()
    flash(
        f"Restore completed. A pre-restore safety copy was saved as {safety_filename}. Sign in again.",
        "success",
    )
    return redirect(url_for("login"))


@app.route("/admin", methods=["GET", "POST"])
@login_required("admin")
def admin():
    if request.method == "POST":
        action = request.form["action"]
        if action == "admin_password":
            admin_user = current_user()
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")
            if not check_password(current_password, admin_user["password_hash"]):
                flash("Your current password is incorrect.", "error")
            elif len(new_password) < 8 or len(new_password) > 128:
                flash("Your new password must be between 8 and 128 characters.", "error")
            elif new_password != confirm_password:
                flash("The new password and confirmation do not match.", "error")
            else:
                execute(
                    "UPDATE users SET password_hash = ? WHERE id = ? AND role = 'admin'",
                    (hash_password(new_password), admin_user["id"]),
                )
                flash("Your administrator password has been changed.", "success")
        elif action == "branding":
            logo = request.files.get("logo")
            logo_name = school_settings().get("school_logo", "")
            if logo and logo.filename:
                extension = Path(secure_filename(logo.filename)).suffix.lower().lstrip(".")
                if extension not in ALLOWED_LOGOS:
                    flash("Logo must be PNG, JPG, JPEG, or WEBP.", "error")
                    return redirect(url_for("admin"))
                logo_name = f"school-logo.{extension}"
                logo.save(UPLOAD_DIR / logo_name)
            theme = request.form.get("theme", "ocean")
            if theme not in THEMES:
                theme = "ocean"
            theme_image = school_settings().get("theme_image", "")
            theme_upload = request.files.get("theme_image")
            if theme_upload and theme_upload.filename:
                extension = Path(secure_filename(theme_upload.filename)).suffix.lower().lstrip(".")
                if extension not in ALLOWED_LOGOS:
                    flash("Theme image must be PNG, JPG, JPEG, or WEBP.", "error")
                    return redirect(url_for("admin"))
                theme_image = f"theme-image.{extension}"
                theme_upload.save(UPLOAD_DIR / theme_image)
                theme = "image"
            for key in ("school_name", "school_address"):
                upsert_setting(key, request.form[key].strip())
                upsert_setting("school_logo", logo_name)
                upsert_setting("theme", theme)
                upsert_setting("theme_image", theme_image)
            flash("School branding updated.", "success")
        elif action == "user":
            try:
                role = request.form["role"]
                class_name = request.form.get("class_name", "").strip() if role == "student" else ""
                full_name = format_person_name(request.form["full_name"])
                teacher_classes_selected = list(dict.fromkeys(
                    value.strip() for value in request.form.getlist("teacher_classes") if value.strip()
                ))
                if role == "teacher":
                    if not teacher_classes_selected:
                        raise ValueError("Assign at least one class to the new teacher.")
                    if any(value not in set(class_options()) for value in teacher_classes_selected):
                        raise ValueError("Choose only classes configured by the school administrator.")
                connection = db()
                try:
                    if DB_ENGINE == "mysql":
                        connection.begin()
                    else:
                        connection.execute("BEGIN IMMEDIATE")
                    cursor = execute_on_connection(
                        connection,
                        """INSERT INTO users
                        (username, full_name, password_hash, role, class_name, subjects, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            request.form["username"].strip(),
                            full_name,
                            hash_password(request.form["password"]),
                            role,
                            class_name,
                            request.form.get("subjects", "").strip() if role == "teacher" else "",
                            datetime.now().isoformat(timespec="seconds"),
                        ),
                    )
                    if role == "teacher":
                        for assigned_class in teacher_classes_selected:
                            execute_on_connection(
                                connection,
                                "INSERT INTO teacher_class_assignments(teacher_id, class_name) VALUES (?, ?)",
                                (cursor.lastrowid, assigned_class),
                            )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
                finally:
                    connection.close()
                flash("User created.", "success")
            except ValueError as error:
                flash(str(error), "error")
            except DBIntegrityError:
                flash("Username already exists.", "error")
        elif action == "students_csv":
            upload = request.files.get("students_csv")
            if not upload or not upload.filename.lower().endswith(".csv"):
                flash("Choose a CSV file containing student details.", "error")
            else:
                try:
                    frame = pd.read_csv(upload).fillna("")
                    required = {"full_name", "password", "class_name"}
                    if not required.issubset(frame.columns):
                        raise ValueError("CSV columns must include full_name, password, and class_name. username is optional.")
                    names = [format_person_name(str(row["full_name"])) for row in frame.to_dict("records")]
                    created = 0
                    for row, full_name in zip(frame.to_dict("records"), names):
                        username = str(row.get("username", "")).strip()
                        class_name = str(row["class_name"]).strip()
                        existing = find_student_by_name(full_name)
                        if existing:
                            execute("UPDATE users SET full_name=?, class_name=?, active=1 WHERE id=?", (full_name, class_name, existing["id"]))
                            created += 1
                            continue
                        if not username:
                            username = re.sub(r"[^a-z0-9]+", ".", full_name.lower()).strip(".")
                        execute(
                            """INSERT INTO users(username, full_name, password_hash, role, class_name, created_at)
                            VALUES (?, ?, ?, 'student', ?, ?)""",
                            (username, full_name, hash_password(str(row["password"])), class_name, datetime.now().isoformat(timespec="seconds")),
                        )
                        created += 1
                    flash(f"Imported {created} students.", "success")
                except (ValueError, KeyError) as error:
                    flash(f"Student CSV import failed: {error}", "error")
                except DBIntegrityError as error:
                    flash(f"Student CSV import failed: {error}", "error")
        elif action == "teachers_csv":
            upload = request.files.get("teachers_csv")
            if not upload or not upload.filename.lower().endswith(".csv"):
                flash("Choose a CSV file containing teacher details.", "error")
            else:
                try:
                    frame = pd.read_csv(upload).fillna("")
                    required = {"full_name", "password"}
                    if not required.issubset(frame.columns):
                        raise ValueError("Teacher CSV columns must include full_name and password.")
                    if not {"classes", "class_name"}.intersection(frame.columns):
                        raise ValueError("Teacher CSV must include a classes or class_name column.")
                    names = [format_person_name(str(row["full_name"])) for row in frame.to_dict("records")]
                    prepared = []
                    allowed_classes = set(class_options())
                    for row, full_name in zip(frame.to_dict("records"), names):
                        username = str(row.get("username", "")).strip() or re.sub(r"[^a-z0-9]+", ".", full_name.lower()).strip(".")
                        class_values = []
                        for column in ("classes", "class_name"):
                            if column in row:
                                class_values.extend(
                                    value.strip()
                                    for value in str(row[column]).split("|")
                                    if value.strip()
                                )
                        assigned_classes = list(dict.fromkeys(class_values))
                        if not assigned_classes:
                            raise ValueError(f"Teacher {username} must have at least one assigned class.")
                        if any(value not in allowed_classes for value in assigned_classes):
                            raise ValueError(f"Teacher {username} has a class not configured in school settings.")
                        prepared.append((row, full_name, username, assigned_classes))
                    created = 0
                    for row, full_name, username, assigned_classes in prepared:
                        teacher_id = execute(
                            """INSERT INTO users(username, full_name, password_hash, role, class_name, subjects, created_at)
                            VALUES (?, ?, ?, 'teacher', ?, ?, ?)""",
                            (username, full_name, hash_password(str(row["password"])), "", str(row.get("subjects", "")).strip(), datetime.now().isoformat(timespec="seconds")),
                        )
                        for class_name in assigned_classes:
                            execute(
                                "INSERT INTO teacher_class_assignments(teacher_id, class_name) VALUES (?, ?)",
                                (teacher_id, class_name),
                            )
                        created += 1
                    flash(f"Imported {created} teachers.", "success")
                except (ValueError, KeyError) as error:
                    flash(f"Teacher CSV import failed: {error}", "error")
                except DBIntegrityError as error:
                    flash(f"Teacher CSV import failed: {error}", "error")
        elif action == "exam_settings":
            try:
                duration = int(request.form["duration_minutes"])
                if duration < 1:
                    raise ValueError("Timer must be at least one minute.")
                execute(
                    "UPDATE exams SET duration_minutes = ?, exam_type = ?, class_name = ? WHERE id = ?",
                    (duration, request.form["exam_type"], request.form["class_name"].strip(), int(request.form["exam_id"])),
                )
                flash("Exam timer and type updated.", "success")
            except (ValueError, KeyError):
                flash("Enter a valid exam timer and type.", "error")
        elif action == "categories":
            subjects = ",".join(sorted({value.strip() for value in request.form.get("subjects", "").split(",") if value.strip()}))
            classes = ",".join(sorted({value.strip() for value in request.form.get("classes", "").split(",") if value.strip()}))
            upsert_setting("managed_subjects", subjects)
            upsert_setting("managed_classes", classes)
            flash("Subject and class categories updated.", "success")
        elif action == "teacher_default_password":
            password = request.form.get("teacher_default_password", "")
            if len(password) < 8 or len(password) > 128:
                flash("The shared teacher password must be between 8 and 128 characters.", "error")
            else:
                password_hash = hash_password(password)
                upsert_setting("teacher_default_password_hash", password_hash)
                execute("UPDATE users SET password_hash = ? WHERE role = 'teacher'", (password_hash,))
                teacher_count = query("SELECT COUNT(*) AS count FROM users WHERE role = 'teacher'", one=True)["count"]
                flash(
                    f"Shared teacher password updated for {teacher_count} existing teacher account(s) and future registrations. Share it with teachers securely.",
                    "success",
                )
        elif action == "access_code":
            role = request.form.get("access_role", "").strip()
            try:
                duration_hours = float(request.form.get("duration_hours", "24"))
                if role not in {"teacher", "student"} or duration_hours < 0.5 or duration_hours > 720:
                    raise ValueError
                code = generate_access_code()
                expires_at = datetime.now() + timedelta(hours=duration_hours)
                execute(
                    "INSERT INTO subject_access_codes(subject, role, code, expires_at, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    ("", role, code, expires_at.isoformat(timespec="seconds"), current_user()["id"], datetime.now().isoformat(timespec="seconds")),
                )
                flash(f"{role.capitalize()} access code: {code} (expires {expires_at.strftime('%Y-%m-%d %H:%M')}).", "success")
            except ValueError:
                flash("Choose a role and enter a duration between 0.5 and 720 hours.", "error")
            except RuntimeError:
                flash("A unique access code could not be generated. Please try again.", "error")
        elif action == "clear_data":
            if not secrets.compare_digest(request.form.get("clear_password", ""), DATA_CLEAR_PASSWORD):
                flash("The special data-clear password is incorrect.", "error")
            else:
                admin_id = current_user()["id"]
                connection = db()
                statements = [
                    "DELETE FROM responses",
                    "DELETE FROM rewrite_permissions",
                    "DELETE FROM fullscreen_exit_events",
                    "DELETE FROM attempts",
                    "DELETE FROM exam_questions",
                    "DELETE FROM exams",
                    "DELETE FROM questions",
                    "DELETE FROM question_submissions",
                    "DELETE FROM subject_access_codes",
                    "DELETE FROM teacher_class_assignments",
                    "DELETE FROM teacher_sync_state",
                    "DELETE FROM teacher_sync_conflicts",
                    "DELETE FROM users WHERE id != ?",
                    "DELETE FROM settings",
                ]
                if DB_ENGINE == "mysql":
                    with connection.cursor() as cursor:
                        for statement in statements:
                            cursor.execute(sql_params(statement), (admin_id,) if "users WHERE" in statement else ())
                else:
                    connection.executescript(
                        """
                        DELETE FROM responses;
                        DELETE FROM rewrite_permissions;
                        DELETE FROM fullscreen_exit_events;
                        DELETE FROM attempts;
                        DELETE FROM exam_questions;
                        DELETE FROM exams;
                        DELETE FROM questions;
                        DELETE FROM question_submissions;
                        DELETE FROM subject_access_codes;
                        DELETE FROM teacher_class_assignments;
                        DELETE FROM teacher_sync_state;
                        DELETE FROM teacher_sync_conflicts;
                        DELETE FROM users WHERE id != %d;
                        DELETE FROM settings;
                        """ % admin_id
                    )
                connection.commit()
                connection.close()
                flash("All application data was cleared. The current administrator account was retained.", "success")
        return redirect(url_for("admin"))

    role_filter = request.args.get("role", "").strip()
    delete_expired_access_codes()
    class_filter = request.args.get("class_name", "").strip()
    exam_subject_filter = request.args.get("exam_subject", "").strip()
    exam_class_filter = request.args.get("exam_class", "").strip()
    exam_status_filter = request.args.get("exam_status", "").strip()
    attempt_class_filter = request.args.get("attempt_class", "").strip()
    attempt_exam_filter = request.args.get("attempt_exam", "").strip()
    attempt_status_filter = request.args.get("attempt_status", "").strip()
    attempt_permission_filter = request.args.get("attempt_permission", "").strip()
    if not attempt_exam_filter.isdigit():
        attempt_exam_filter = ""
    if attempt_status_filter not in {"submitted", "in_progress", "elapsed"}:
        attempt_status_filter = ""
    if attempt_permission_filter not in {"needed", "granted"}:
        attempt_permission_filter = ""
    user_sql = "SELECT id, username, full_name, role, class_name, subjects, active, created_at FROM users WHERE role != 'admin'"
    user_params = []
    if role_filter in ("teacher", "student"):
        user_sql += " AND role = ?"
        user_params.append(role_filter)
    if class_filter and role_filter == "teacher":
        user_sql += """ AND EXISTS (
            SELECT 1 FROM teacher_class_assignments tca
            WHERE tca.teacher_id = users.id AND tca.class_name = ?
        )"""
        user_params.append(class_filter)
    elif class_filter and role_filter == "student":
        user_sql += " AND class_name = ?"
        user_params.append(class_filter)
    elif class_filter:
        user_sql += """ AND (
            (role = 'student' AND class_name = ?)
            OR (role = 'teacher' AND EXISTS (
                SELECT 1 FROM teacher_class_assignments tca
                WHERE tca.teacher_id = users.id AND tca.class_name = ?
            ))
        )"""
        user_params.extend((class_filter, class_filter))
    user_sql += " ORDER BY id"
    exam_sql = "SELECT id, title, subject, class_name, exam_type, duration_minutes, published FROM exams WHERE 1=1"
    exam_params = []
    if exam_subject_filter:
        exam_sql += " AND subject = ?"
        exam_params.append(exam_subject_filter)
    if exam_status_filter in ("published", "draft"):
        exam_sql += " AND published = ?"
        exam_params.append(int(exam_status_filter == "published"))
    exam_sql += " ORDER BY id DESC"
    exams = query(exam_sql, exam_params)
    if exam_class_filter:
        exams = [exam for exam in exams if class_matches(exam["class_name"], exam_class_filter)]
    users = query(user_sql, user_params)
    teacher_sync_baselines = {
        row["username"]: row["synced_fingerprint"]
        for row in query("SELECT username, synced_fingerprint FROM teacher_sync_state")
    }
    teacher_sync_conflicts = {
        row["username"]
        for row in query("SELECT username FROM teacher_sync_conflicts")
    }
    teacher_portal_status = {}
    for teacher in query(
        "SELECT username, full_name, password_hash, active FROM users WHERE role = 'teacher'"
    ):
        username = teacher["username"]
        if username in teacher_sync_conflicts:
            status = "Conflict"
        elif username not in teacher_sync_baselines:
            status = "Needs sync"
        elif teacher_account_fingerprint(dict(teacher)) == teacher_sync_baselines[username]:
            status = "Synced"
        else:
            status = "Changes need sync"
        teacher_portal_status[username] = status
    teacher_class_assignments = {}
    for assignment in query(
        "SELECT teacher_id, class_name FROM teacher_class_assignments ORDER BY class_name"
    ):
        teacher_class_assignments.setdefault(assignment["teacher_id"], []).append(assignment["class_name"])
    all_attempts = [
        {**dict(attempt), "status": attempt_status(attempt)}
        for attempt in query(
        """SELECT a.id, a.score, a.total, a.started_at, a.submitted_at, a.exam_id,
        e.duration_minutes, u.full_name, u.class_name, e.title,
        EXISTS(SELECT 1 FROM rewrite_permissions rp WHERE rp.attempt_id=a.id) AS rewrite_granted
        FROM attempts a JOIN users u ON u.id=a.student_id JOIN exams e ON e.id=a.exam_id
        ORDER BY CASE WHEN a.submitted_at = '' THEN 0 ELSE 1 END, a.submitted_at DESC"""
        )
    ]
    attempts = [
        attempt for attempt in all_attempts
        if (
            not attempt_class_filter
            or class_matches(attempt["class_name"], attempt_class_filter)
        )
        and (not attempt_exam_filter or str(attempt["exam_id"]) == attempt_exam_filter)
        and (
            not attempt_status_filter
            or (
                attempt_status_filter == "submitted" and attempt["status"] == "Submitted"
            )
            or (
                attempt_status_filter == "in_progress" and attempt["status"] == "In progress"
            )
            or (
                attempt_status_filter == "elapsed"
                and attempt["status"] == "Time elapsed · awaiting reconnection"
            )
        )
        and (
            not attempt_permission_filter
            or attempt["rewrite_granted"] == (attempt_permission_filter == "granted")
        )
    ]
    return render_template(
        "admin.html",
        users=users,
        teacher_portal_status=teacher_portal_status,
        teacher_class_assignments=teacher_class_assignments,
        attempts=attempts,
        attempt_class_filter=attempt_class_filter,
        attempt_exam_filter=attempt_exam_filter,
        attempt_status_filter=attempt_status_filter,
        attempt_permission_filter=attempt_permission_filter,
        attempt_classes=class_group_options(),
        attempt_exams=query(
            """SELECT DISTINCT e.id, e.title FROM exams e JOIN attempts a ON a.exam_id = e.id
            ORDER BY e.title"""
        ),
        role_filter=role_filter, class_filter=class_filter,
        exam_subject_filter=exam_subject_filter, exam_class_filter=exam_class_filter,
        exam_status_filter=exam_status_filter,
        exam_subjects=[row["subject"] for row in query("SELECT DISTINCT subject FROM exams ORDER BY subject")],
        exam_classes=class_group_options(),
        exam_class_values=sorted(
            set(class_options() + class_group_options() + [
                str(exam["class_name"]) for exam in exams if exam["class_name"]
            ])
        ),
        classes=class_options(),
        managed_subjects=category_values("managed_subjects", "SELECT DISTINCT subject AS value FROM questions ORDER BY subject"),
        managed_classes=class_options(),
        access_codes=[
            {**dict(row), "expired": access_code_is_expired(row["expires_at"])}
            for row in query("SELECT * FROM subject_access_codes ORDER BY id DESC")
        ],
        exams=exams,
        exam_types=EXAM_TYPES,
        local_backups=available_local_backups(),
        local_backup_supported=DB_ENGINE in {"sqlite", "mysql"},
    )


@app.post("/admin/access-codes/<int:code_id>/toggle")
@login_required("admin")
def toggle_access_code(code_id):
    record = query("SELECT active, role FROM subject_access_codes WHERE id = ?", (code_id,), one=True)
    if not record:
        flash("Access code not found.", "error")
    else:
        execute("UPDATE subject_access_codes SET active = ? WHERE id = ?", (int(not record["active"]), code_id))
        flash(f"{record['role'].capitalize()} access code {'enabled' if not record['active'] else 'disabled'}.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/rewrite/batch")
@login_required("admin")
def grant_rewrite_batch():
    raw_ids = request.form.getlist("attempt_ids")
    try:
        attempt_ids = list(dict.fromkeys(int(value) for value in raw_ids))
    except ValueError:
        flash("The selected attempts were invalid. No rewrite permissions were changed.", "error")
        return redirect(url_for("admin", _anchor="exam-tools"))
    if not attempt_ids or len(attempt_ids) > 500 or any(attempt_id <= 0 for attempt_id in attempt_ids):
        flash("Select between 1 and 500 valid attempts to grant rewrites.", "error")
        return redirect(url_for("admin", _anchor="exam-tools"))

    placeholders = ", ".join("?" for _ in attempt_ids)
    valid_ids = {
        row["id"]
        for row in query(
            f"""SELECT a.id FROM attempts a JOIN users u ON u.id = a.student_id
            WHERE u.role = 'student' AND a.id IN ({placeholders})""",
            tuple(attempt_ids),
        )
    }
    if valid_ids != set(attempt_ids):
        flash("One or more selected student attempts no longer exist. No rewrite permissions were changed.", "error")
        return redirect(url_for("admin", _anchor="exam-tools"))

    connection = db()
    granted_at = datetime.now().isoformat(timespec="seconds")
    try:
        if DB_ENGINE == "mysql":
            connection.begin()
        else:
            connection.execute("BEGIN IMMEDIATE")
        for attempt_id in attempt_ids:
            if DB_ENGINE == "mysql":
                execute_on_connection(
                    connection,
                    """INSERT INTO rewrite_permissions(attempt_id, granted_by, granted_at)
                    VALUES (?, ?, ?) ON DUPLICATE KEY UPDATE
                    granted_by = VALUES(granted_by), granted_at = VALUES(granted_at)""",
                    (attempt_id, current_user()["id"], granted_at),
                )
            else:
                execute_on_connection(
                    connection,
                    """INSERT OR REPLACE INTO rewrite_permissions
                    (attempt_id, granted_by, granted_at) VALUES (?, ?, ?)""",
                    (attempt_id, current_user()["id"], granted_at),
                )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    flash(f"Granted rewrite access for {len(attempt_ids)} student attempt(s).", "success")
    return redirect(url_for(
        "admin",
        attempt_class=request.form.get("attempt_class", ""),
        attempt_exam=request.form.get("attempt_exam", ""),
        attempt_status=request.form.get("attempt_status", ""),
        attempt_permission=request.form.get("attempt_permission", ""),
        _anchor="exam-tools",
    ))


@app.get("/admin/question-submissions")
@login_required("admin")
def admin_question_submissions():
    status_filter = request.args.get("status", "pending").strip()
    if status_filter not in {"pending", "approved", "rejected", "all"}:
        status_filter = "pending"
    sql = "SELECT * FROM question_submissions"
    params = []
    if status_filter != "all":
        sql += " WHERE status = ?"
        params.append(status_filter)
    sql += " ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC"
    portal_configured = bool(
        os.getenv("CLOUD_PORTAL_URL", "").strip()
        and os.getenv("CLOUD_PORTAL_SYNC_TOKEN", "")
    )
    portal_teacher_accounts = []
    portal_admin_accounts = []
    portal_teacher_directory_error = ""
    if portal_configured:
        try:
            local_teacher_usernames = {
                row["username"]
                for row in query("SELECT username FROM users WHERE role = 'teacher'")
            }
            conflicted_usernames = {
                row["username"]
                for row in query("SELECT username FROM teacher_sync_conflicts")
            }
            portal_teacher_accounts = [
                {
                    **account,
                    "local_status": (
                        "Conflict — review below"
                        if account["username"] in conflicted_usernames
                        else "Present locally"
                        if account["username"] in local_teacher_usernames
                        else "Not synced locally",
                    ),
                }
                for account in get_portal_teacher_directory()
            ]
            portal_admin_accounts = get_portal_admin_directory()
        except PortalSyncError as error:
            portal_teacher_directory_error = str(error)
    return render_template(
        "question_submissions.html",
        submissions=query(sql, params),
        status_filter=status_filter,
        counts={
            row["status"]: row["count"]
            for row in query(
                "SELECT status, COUNT(*) AS count FROM question_submissions GROUP BY status"
            )
        },
        teacher_sync_conflicts=query(
            "SELECT username, detected_at FROM teacher_sync_conflicts ORDER BY detected_at DESC"
        ),
        portal_configured=portal_configured,
        portal_teacher_accounts=portal_teacher_accounts,
        portal_admin_accounts=portal_admin_accounts,
        portal_teacher_directory_error=portal_teacher_directory_error,
    )


@app.post("/admin/question-submissions/portal-admin")
@login_required("admin")
def configure_portal_admin():
    username = request.form.get("username", "").strip().lower()
    full_name = request.form.get("full_name", "").strip()
    password = request.form.get("password", "")
    if not re.fullmatch(r"[a-z0-9._-]{3,64}", username):
        flash("Portal admin username must be 3–64 letters, numbers, dots, underscores, or hyphens.", "error")
    elif len(full_name) < 2 or len(full_name) > 100:
        flash("Enter a portal admin name between 2 and 100 characters.", "error")
    elif len(password) < 12 or len(password) > 128:
        flash("Use a unique portal admin password between 12 and 128 characters.", "error")
    else:
        try:
            provision_portal_admin(username, full_name, password)
        except PortalSyncError as error:
            flash(str(error), "error")
        else:
            flash(
                f"Online portal admin account '{username}' is ready. Sign in at the portal URL followed by /admin/login.",
                "success",
            )
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/question-submissions/sync")
@login_required("admin")
def sync_admin_question_submissions():
    try:
        teachers = sync_teacher_accounts(DB_ENGINE, db)
        result = sync_question_submissions(DB_ENGINE, db, UPLOAD_DIR)
        results = sync_exam_results(DB_ENGINE, db)
        synced_school_name = sync_school_branding(school_settings(), UPLOAD_DIR)
    except PortalSyncError as error:
        flash(str(error), "error")
    else:
        message = (
            f"Sync complete: downloaded {result['imported']} new question submission(s), "
            f"sent {result['decisions_synced']} review decision(s), "
            f"applied {result['online_reviews_applied']} online review decision(s), "
            f"synced {results['synced']} exam result snapshot(s), "
            f"imported {teachers['imported']} teacher account(s), and updated {teachers['pushed']} online account(s)."
            f" School branding for {synced_school_name} was synced to the portal."
        )
        if result["online_review_conflicts"]:
            message += f" {result['online_review_conflicts']} online review decision(s) conflict with local decisions."
        if teachers["conflicts"]:
            message += " Teacher account conflicts need admin resolution: " + ", ".join(teachers["conflicts"]) + "."
        if result["conflicts"]:
            message += f" {len(result['conflicts'])} decision(s) need attention because the portal status changed."
        flash(
            message,
            "warning" if result["conflicts"] or teachers["conflicts"] or result["online_review_conflicts"] else "success",
        )
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/question-submissions/teacher-conflicts/<username>/resolve")
@login_required("admin")
def resolve_portal_teacher_conflict(username):
    authority = request.form.get("authority", "")
    if not re.fullmatch(r"[a-z0-9._-]{3,64}", username):
        flash("Invalid teacher username.", "error")
    else:
        try:
            resolve_teacher_account_conflict(DB_ENGINE, db, username, authority)
        except PortalSyncError as error:
            flash(str(error), "error")
        else:
            flash(f"Teacher account '{username}' now uses the {authority} version on both systems.", "success")
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/question-submissions/batch-approve")
@login_required("admin")
def batch_approve_question_submissions():
    selected_ids = request.form.getlist("submission_ids")
    if not selected_ids or len(selected_ids) > 100:
        flash("Select between 1 and 100 pending questions to approve.", "error")
        return redirect(url_for("admin_question_submissions"))
    if any(not re.fullmatch(r"[1-9]\d{0,14}", value) for value in selected_ids):
        flash("One or more selected question submissions are invalid.", "error")
        return redirect(url_for("admin_question_submissions"))
    submission_ids = [int(value) for value in selected_ids]
    if len(set(submission_ids)) != len(submission_ids):
        flash("Each question submission can only be selected once.", "error")
        return redirect(url_for("admin_question_submissions"))

    placeholders = ", ".join("?" for _ in submission_ids)
    connection = db()
    try:
        if DB_ENGINE == "mysql":
            connection.begin()
            submissions = execute_on_connection(
                connection,
                f"SELECT * FROM question_submissions WHERE id IN ({placeholders}) AND status = 'pending' FOR UPDATE",
                submission_ids,
            ).fetchall()
        else:
            connection.execute("BEGIN IMMEDIATE")
            submissions = execute_on_connection(
                connection,
                f"SELECT * FROM question_submissions WHERE id IN ({placeholders}) AND status = 'pending'",
                submission_ids,
            ).fetchall()
        if len(submissions) != len(submission_ids):
            connection.rollback()
            flash("One or more selected questions have already been reviewed. No questions were approved.", "error")
            return redirect(url_for("admin_question_submissions"))

        existing_questions = execute_on_connection(
            connection,
            "SELECT subject, stem FROM questions",
        ).fetchall()
        question_keys = {
            (normalized_name(row["subject"]), normalized_name(row["stem"]))
            for row in existing_questions
        }
        for submission in submissions:
            question_key = (
                normalized_name(submission["subject"]),
                normalized_name(submission["stem"]),
            )
            if question_key in question_keys:
                connection.rollback()
                flash("A selected question already exists in the question bank. No questions were approved.", "error")
                return redirect(url_for("admin_question_submissions"))
            question_keys.add(question_key)

        reviewed_at = datetime.now().isoformat(timespec="seconds")
        for submission in submissions:
            execute_on_connection(
                connection,
                """INSERT INTO questions
                (subject, topic, class_name, image_path, stem, option_a, option_b, option_c, option_d,
                 correct_option, difficulty, explanation, standard, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    submission["subject"], submission["topic"], submission["class_name"],
                    submission["image_path"], submission["stem"], submission["option_a"],
                    submission["option_b"], submission["option_c"], submission["option_d"],
                    submission["correct_option"], submission["difficulty"],
                    submission["explanation"], submission["standard"], current_user()["id"],
                    reviewed_at,
                ),
            )
            update = execute_on_connection(
                connection,
                """UPDATE question_submissions SET status = 'approved', feedback = '', reviewed_at = ?,
                decision_synced = 0 WHERE id = ? AND status = 'pending'""",
                (reviewed_at, submission["id"]),
            )
            if update.rowcount != 1:
                raise RuntimeError("A selected question submission changed during batch approval.")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    flash(
        f"{len(submissions)} question(s) approved into the local question bank; they are not published in an exam.",
        "success",
    )
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/question-submissions/<int:submission_id>/review")
@login_required("admin")
def review_question_submission(submission_id):
    status = request.form.get("status", "").strip()
    feedback = request.form.get("feedback", "").strip()
    if status not in {"approved", "rejected"}:
        flash("Choose approve or reject for this submission.", "error")
        return redirect(url_for("admin_question_submissions"))
    if len(feedback) > 1000:
        flash("Feedback must be 1,000 characters or fewer.", "error")
        return redirect(url_for("admin_question_submissions"))

    submission = query(
        "SELECT * FROM question_submissions WHERE id = ? AND status = 'pending'",
        (submission_id,),
        one=True,
    )
    if not submission:
        flash("This submission was not found or has already been reviewed.", "error")
        return redirect(url_for("admin_question_submissions"))

    if status == "approved":
        existing_questions = query("SELECT subject, stem FROM questions")
        if any(
            normalized_name(row["subject"]) == normalized_name(submission["subject"])
            and normalized_name(row["stem"]) == normalized_name(submission["stem"])
            for row in existing_questions
        ):
            flash("A matching question already exists in this subject. Reject the submission or review it manually.", "error")
            return redirect(url_for("admin_question_submissions"))

    connection = db()
    try:
        if DB_ENGINE == "mysql":
            connection.begin()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT status FROM question_submissions WHERE id = %s FOR UPDATE",
                    (submission_id,),
                )
                current_submission = cursor.fetchone()
        else:
            connection.execute("BEGIN IMMEDIATE")
            current_submission = connection.execute(
                "SELECT status FROM question_submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
        if not current_submission or current_submission["status"] != "pending":
            connection.rollback()
            flash("This submission was already reviewed.", "error")
            return redirect(url_for("admin_question_submissions"))

        if status == "approved":
            execute_on_connection(
                connection,
                """INSERT INTO questions
                (subject, topic, class_name, image_path, stem, option_a, option_b, option_c, option_d,
                 correct_option, difficulty, explanation, standard, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    submission["subject"], submission["topic"], submission["class_name"],
                    submission["image_path"], submission["stem"], submission["option_a"],
                    submission["option_b"], submission["option_c"], submission["option_d"],
                    submission["correct_option"], submission["difficulty"],
                    submission["explanation"], submission["standard"], current_user()["id"],
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
        execute_on_connection(
            connection,
            """UPDATE question_submissions SET status = ?, feedback = ?, reviewed_at = ?,
            decision_synced = 0 WHERE id = ?""",
            (
                status, feedback, datetime.now().isoformat(timespec="seconds"), submission_id,
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    flash(
        "Question approved and added to the local question bank; it is not published in an exam."
        if status == "approved"
        else "Question rejected. The teacher will see your feedback after the next sync.",
        "success",
    )
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/question-submissions/reset-password")
@login_required("admin")
def reset_portal_teacher_password():
    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    if not re.fullmatch(r"[a-z0-9._-]{3,64}", username):
        flash("Enter the teacher's portal username (3–64 letters, numbers, dots, underscores, or hyphens).", "error")
    elif len(password) < 8 or len(password) > 128:
        flash("Temporary passwords must be 8–128 characters.", "error")
    else:
        teacher = query(
            "SELECT full_name, password_hash, active FROM users WHERE username = ? AND role = 'teacher'",
            (username,),
            one=True,
        )
        sync_failed = False
        if not teacher:
            try:
                sync_teacher_accounts(DB_ENGINE, db)
            except PortalSyncError as error:
                sync_failed = True
                flash(str(error), "error")
            else:
                teacher = query(
                    "SELECT full_name, password_hash, active FROM users WHERE username = ? AND role = 'teacher'",
                    (username,),
                    one=True,
                )
        if teacher:
            new_hash = hash_password(password)
            execute("UPDATE users SET password_hash = ? WHERE username = ? AND role = 'teacher'", (new_hash, username))
            try:
                send_portal_teacher_password_hash(
                    username,
                    teacher["full_name"],
                    new_hash,
                    bool(teacher["active"]),
                )
            except PortalSyncError as error:
                flash(
                    f"Password was reset locally, but the portal update failed: {error}. "
                    "Run Sync now when the portal is reachable.",
                    "warning",
                )
            else:
                flash(
                    f"Password reset for {username} on the local server and online portal. "
                    "Share the temporary password privately; the teacher should change it after signing in.",
                    "success",
                )
        elif not sync_failed:
            flash("No synchronized teacher account matches that username.", "error")
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/question-submissions/teacher-access")
@login_required("admin")
def update_portal_teacher_access():
    username = request.form.get("username", "").strip().lower()
    active = request.form.get("active", "")
    if not re.fullmatch(r"[a-z0-9._-]{3,64}", username):
        flash("Enter the teacher's portal username.", "error")
    elif active not in {"0", "1"}:
        flash("Choose whether the portal account should be enabled or disabled.", "error")
    else:
        try:
            send_portal_teacher_status(username, active == "1")
        except PortalSyncError as error:
            flash(str(error), "error")
        else:
            flash(
                f"Portal account for {username} {'enabled' if active == '1' else 'disabled'}.",
                "success",
            )
    return redirect(url_for("admin_question_submissions"))


@app.post("/admin/access-codes/<int:code_id>/delete")
@login_required("admin")
def delete_access_code(code_id):
    record = query("SELECT role FROM subject_access_codes WHERE id = ?", (code_id,), one=True)
    if not record:
        flash("Access code not found.", "error")
    else:
        execute("DELETE FROM subject_access_codes WHERE id = ?", (code_id,))
        flash(f"{record['role'].capitalize()} access code was permanently deleted.", "success")
    return redirect(url_for("admin"))


@app.get("/uploads/<path:filename>")
def uploads(filename):
    return send_file(UPLOAD_DIR / secure_filename(filename))


init_db()

if __name__ == "__main__":
    from cloud_backup import start_cloud_backup_scheduler

    host = os.getenv("HOST", "0.0.0.0")
    port = APP_PORT
    if os.getenv("FLASK_DEBUG") == "1":
        if os.getenv("WERKZEUG_RUN_MAIN") == "true":
            access_code_scheduler = start_access_code_cleanup_scheduler()
            backup_scheduler = start_cloud_backup_scheduler(DB_ENGINE, DB_PATH, db, UPLOAD_DIR)
            try:
                app.run(host=host, port=port, debug=True)
            finally:
                access_code_scheduler.shutdown(wait=True)
                if backup_scheduler:
                    backup_scheduler.shutdown(wait=True)
        else:
            app.run(host=host, port=port, debug=True)
    else:
        access_code_scheduler = start_access_code_cleanup_scheduler()
        backup_scheduler = start_cloud_backup_scheduler(DB_ENGINE, DB_PATH, db, UPLOAD_DIR)
        from waitress import serve
        lan_discovery = None
        if ZEROCONF_ENABLED:
            try:
                lan_discovery = LanServiceDiscovery(port, APP_HOSTNAME)
                print(f"LAN name: http://{APP_HOSTNAME}:{port}")
            except (ImportError, OSError, ValueError, LanDiscoveryError) as error:
                print(
                    f"LAN name discovery is unavailable: {error}. "
                    f"Use http://{APP_HOSTNAME}:{port} only after configuring DNS or the client hosts file."
                )
        else:
            print(
                f"LAN name discovery is disabled. Configure DNS or the client hosts file for "
                f"http://{APP_HOSTNAME}:{port}."
            )
        try:
            serve(app, host=host, port=port, threads=int(os.getenv("WAITRESS_THREADS", "8")))
        finally:
            access_code_scheduler.shutdown(wait=True)
            if backup_scheduler:
                backup_scheduler.shutdown(wait=True)
            if lan_discovery:
                lan_discovery.close()
