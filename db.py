"""طبقة قاعدة البيانات (SQLite) — مستخدمون، وظائف حل، أحداث، نتائج العناصر، الرصيد.

الخصم والإرجاع مصمّمان بحيث لا يحدث خصم أو إرجاع مزدوج:
  - الخصم: UPDATE ... WHERE credits >= ?  (فشل التحديث = رصيد غير كافٍ)
  - الإرجاع: UPDATE jobs SET refunded = 1 WHERE id = ? AND refunded = 0
             (لا يُرجع إلا إذا عدّل الصف فعليًا)
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
import uuid
from typing import Any, Iterable

from config import DATA_DIR

DB_PATH = os.getenv("QUREO_DB", str(DATA_DIR / "app.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    pass_hash     TEXT NOT NULL,
    salt          TEXT NOT NULL,
    credits       INTEGER NOT NULL DEFAULT 0,
    grade         TEXT,
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL,
    grade         TEXT NOT NULL,
    student_code  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'queued',
    stage         TEXT NOT NULL DEFAULT 'queued',
    percent       INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    error         TEXT,
    charged       INTEGER NOT NULL DEFAULT 0,
    refunded      INTEGER NOT NULL DEFAULT 0,
    solved        INTEGER NOT NULL DEFAULT 0,
    total         INTEGER NOT NULL DEFAULT 0,
    summary       TEXT,
    created_at    INTEGER NOT NULL,
    started_at    INTEGER,
    finished_at   INTEGER,
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS job_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id    TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    level     TEXT NOT NULL DEFAULT 'info',
    stage     TEXT,
    message   TEXT NOT NULL,
    payload   TEXT
);

CREATE TABLE IF NOT EXISTS job_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    course      TEXT,
    chapter     TEXT,
    lesson      TEXT,
    activity    TEXT,
    title       TEXT,
    status      TEXT NOT NULL,
    detail      TEXT,
    ts          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_job ON job_events(job_id, id);
CREATE INDEX IF NOT EXISTS idx_items_job ON job_items(job_id, id);
CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id, created_at);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


# ----------------------------- users -----------------------------

def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000)
    return dk.hex(), salt


def create_user(username: str, password: str, credits: int = 20) -> int | None:
    h, salt = hash_password(password)
    try:
        with connect() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, pass_hash, salt, credits, created_at) VALUES (?,?,?,?,?)",
                (username, h, salt, credits, int(time.time())),
            )
            return int(cur.lastrowid)
    except sqlite3.IntegrityError:
        return None


def verify_user(username: str, password: str) -> sqlite3.Row | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not row:
        return None
    h, _ = hash_password(password, row["salt"])
    return row if h == row["pass_hash"] else None


def get_user(user_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def set_user_grade(user_id: int, grade: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE users SET grade = ? WHERE id = ?", (grade, user_id))


def charge_credits(user_id: int, amount: int) -> bool:
    """خصم مرة واحدة فقط. False = الرصيد غير كافٍ."""
    if amount <= 0:
        return True
    with connect() as conn:
        cur = conn.execute(
            "UPDATE users SET credits = credits - ? WHERE id = ? AND credits >= ?",
            (amount, user_id, amount),
        )
        return cur.rowcount == 1


def refund_job(job_id: str) -> bool:
    """إرجاع رصيد الوظيفة مرة واحدة فقط."""
    with connect() as conn:
        row = conn.execute("SELECT user_id, charged, refunded FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row or row["refunded"] or not row["charged"]:
            return False
        cur = conn.execute("UPDATE jobs SET refunded = 1 WHERE id = ? AND refunded = 0", (job_id,))
        if cur.rowcount != 1:
            return False
        conn.execute("UPDATE users SET credits = credits + ? WHERE id = ?", (row["charged"], row["user_id"]))
        return True


# ----------------------------- jobs -----------------------------

def create_job(user_id: int, grade: str, student_code: str, charged: int) -> str:
    job_id = uuid.uuid4().hex
    with connect() as conn:
        conn.execute(
            "INSERT INTO jobs (id, user_id, grade, student_code, status, stage, charged, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (job_id, user_id, grade, student_code, "queued", "queued", charged, int(time.time())),
        )
    return job_id


def get_job(job_id: str) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def user_jobs(user_id: int, limit: int = 15) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()


def active_jobs(user_id: int) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE user_id = ? AND status IN ('queued','running')",
            (user_id,),
        ).fetchone()
    return int(row["c"]) if row else 0


def update_job(job_id: str, **fields: Any) -> None:
    if not fields:
        return
    keys = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE jobs SET {keys} WHERE id = ?", (*fields.values(), job_id))


def stop_job(job_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status = 'stopping' WHERE id = ? AND status IN ('queued','running')",
            (job_id,),
        )
        return cur.rowcount == 1


def is_stopping(job_id: str) -> bool:
    job = get_job(job_id)
    return bool(job) and job["status"] in ("stopping", "stopped")


def add_event(job_id: str, message: str, stage: str | None = None,
              level: str = "info", payload: Any = None) -> None:
    import json
    with connect() as conn:
        conn.execute(
            "INSERT INTO job_events (job_id, ts, level, stage, message, payload) VALUES (?,?,?,?,?,?)",
            (job_id, int(time.time()), level, stage, message,
             json.dumps(payload, ensure_ascii=False)[:4000] if payload is not None else None),
        )


def job_events(job_id: str, after_id: int = 0, limit: int = 300) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM job_events WHERE job_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
            (job_id, after_id, limit),
        ).fetchall()


def add_item(job_id: str, *, course: str, chapter: str, lesson: str,
             activity: str, title: str, status: str, detail: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO job_items (job_id, course, chapter, lesson, activity, title, status, detail, ts)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (job_id, course, chapter, lesson, activity, title, status, (detail or "")[:1000], int(time.time())),
        )


def job_items(job_id: str, limit: int = 1000) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM job_items WHERE job_id = ? ORDER BY id ASC LIMIT ?", (job_id, limit)
        ).fetchall()


def reset_stale_jobs() -> None:
    """أي وظيفة كانت بتشتغل واتقطعت (إعادة تشغيل السيرفر) تُعتبر فاشلة ويُرجَع رصيدها."""
    with connect() as conn:
        rows = conn.execute("SELECT id FROM jobs WHERE status IN ('running','queued','stopping')").fetchall()
    for r in rows:
        update_job(r["id"], status="failed", error="توقف السيرفر أثناء التنفيذ",
                   finished_at=int(time.time()))
        refund_job(r["id"])
