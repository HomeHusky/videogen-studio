from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from app.config import DB_PATH, DEFAULT_SETTINGS, deserialize_setting, serialize_setting


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str = "") -> str:
    uid = uuid.uuid4().hex[:10]
    return f"{prefix}_{uid}" if prefix else uid


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'DRAFT',
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                title TEXT NOT NULL,
                brief TEXT NOT NULL,
                image_paths_json TEXT NOT NULL DEFAULT '[]',
                platforms_json TEXT NOT NULL DEFAULT '[]',
                max_part_sec INTEGER NOT NULL DEFAULT 45,
                status TEXT NOT NULL DEFAULT 'QUEUED',
                attempt INTEGER NOT NULL DEFAULT 0,
                seed INTEGER,
                winner TEXT,
                total_duration REAL,
                num_parts INTEGER DEFAULT 0,
                qa_score INTEGER,
                qa_passed INTEGER,
                qa_report_json TEXT,
                sim_code_path TEXT,
                qa_sheet_path TEXT,
                logs_json TEXT NOT NULL DEFAULT '[]',
                error_message TEXT,
                user_note TEXT,
                gdrive_folder_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS video_parts (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                part_index INTEGER NOT NULL,
                total_parts INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                duration REAL NOT NULL,
                has_cta INTEGER NOT NULL DEFAULT 0,
                cta_text TEXT,
                is_final INTEGER NOT NULL DEFAULT 0,
                gdrive_file_id TEXT,
                gdrive_web_link TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS publish_tasks (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                part_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                title TEXT NOT NULL,
                caption TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SCHEDULED',
                scheduled_at TEXT NOT NULL,
                published_at TEXT,
                remote_url TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
                FOREIGN KEY (part_id) REFERENCES video_parts(id) ON DELETE CASCADE
            );
            """
        )
        # Idempotent schema migrations for zero-API-key & Drop-in video support
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for col_name, col_def in [
            ("source_mode", "TEXT NOT NULL DEFAULT 'auto_code'"),
            ("external_prompt", "TEXT"),
            ("raw_video_path", "TEXT"),
        ]:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")


def get_settings() -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        for row in rows:
            k = row["key"]
            if k in settings:
                settings[k] = deserialize_setting(row["value"], settings[k])
    return settings


def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    with get_conn() as conn:
        for k, v in patch.items():
            if k not in DEFAULT_SETTINGS:
                continue
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, serialize_setting(v)),
            )
    return get_settings()


# --- Batch helpers ---

def create_batch(name: str) -> dict[str, Any]:
    bid = new_id("batch")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO batches(id, name, status, created_at) VALUES (?, ?, 'DRAFT', ?)",
            (bid, name, now),
        )
        row = conn.execute("SELECT * FROM batches WHERE id = ?", (bid,)).fetchone()
    return dict(row)


def list_batches() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT b.*,
                   COUNT(j.id) AS job_count,
                   SUM(CASE WHEN j.status = 'PENDING_APPROVAL' THEN 1 ELSE 0 END) AS pending_count,
                   SUM(CASE WHEN j.status IN ('APPROVED', 'PUBLISHED') THEN 1 ELSE 0 END) AS approved_count,
                   SUM(CASE WHEN j.status IN ('FAILED', 'REJECTED') THEN 1 ELSE 0 END) AS failed_count
            FROM batches b
            LEFT JOIN jobs j ON j.batch_id = b.id
            GROUP BY b.id
            ORDER BY b.created_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_batch(batch_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    return dict(row) if row else None


def update_batch_status(
    batch_id: str,
    status: str,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> None:
    with get_conn() as conn:
        fields = ["status = ?"]
        vals: list[Any] = [status]
        if started_at is not None:
            fields.append("started_at = ?")
            vals.append(started_at)
        if finished_at is not None:
            fields.append("finished_at = ?")
            vals.append(finished_at)
        vals.append(batch_id)
        conn.execute(f"UPDATE batches SET {', '.join(fields)} WHERE id = ?", vals)


# --- Job helpers ---

def _hydrate_job(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["image_paths"] = json.loads(d.pop("image_paths_json", "[]") or "[]")
    d["platforms"] = json.loads(d.pop("platforms_json", "[]") or "[]")
    d["logs"] = json.loads(d.pop("logs_json", "[]") or "[]")
    qa_raw = d.pop("qa_report_json", None)
    d["qa_report"] = json.loads(qa_raw) if qa_raw else None
    parts = conn.execute(
        "SELECT * FROM video_parts WHERE job_id = ? ORDER BY part_index ASC", (d["id"],)
    ).fetchall()
    d["parts"] = [dict(p) for p in parts]
    return d


def create_job(
    batch_id: str,
    title: str,
    brief: str,
    image_paths: list[str],
    platforms: list[str],
    max_part_sec: int,
    source_mode: str = "auto_code",
    external_prompt: str | None = None,
    initial_status: str | None = None,
) -> dict[str, Any]:
    jid = new_id("job")
    now = utc_now()
    status = initial_status or ("AWAITING_VIDEO" if source_mode == "external_dropin" else "QUEUED")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO jobs(
                id, batch_id, title, brief, image_paths_json, platforms_json,
                max_part_sec, status, source_mode, external_prompt, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                jid,
                batch_id,
                title,
                brief,
                json.dumps(image_paths),
                json.dumps(platforms),
                max_part_sec,
                status,
                source_mode,
                external_prompt,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
        return _hydrate_job(conn, row)


def get_job(job_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _hydrate_job(conn, row) if row else None


def list_jobs(batch_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = "SELECT * FROM jobs"
        clauses: list[str] = []
        vals: list[Any] = []
        if batch_id:
            clauses.append("batch_id = ?")
            vals.append(batch_id)
        if status:
            clauses.append("status = ?")
            vals.append(status)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY created_at DESC"
        rows = conn.execute(q, vals).fetchall()
        return [_hydrate_job(conn, r) for r in rows]


def append_job_log(job_id: str, stage: str, message: str) -> None:
    with get_conn() as conn:
        row = conn.execute("SELECT logs_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return
        logs = json.loads(row["logs_json"] or "[]")
        logs.append({"ts": utc_now(), "stage": stage, "msg": message})
        conn.execute(
            "UPDATE jobs SET logs_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(logs[-120:], ensure_ascii=False), utc_now(), job_id),
        )


def update_job(job_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    if "qa_report" in kwargs:
        kwargs["qa_report_json"] = json.dumps(kwargs.pop("qa_report"), ensure_ascii=False)
    kwargs["updated_at"] = utc_now()
    cols = [f"{k} = ?" for k in kwargs]
    vals = list(kwargs.values()) + [job_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE jobs SET {', '.join(cols)} WHERE id = ?", vals)


def replace_video_parts(job_id: str, parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now = utc_now()
    out: list[dict[str, Any]] = []
    with get_conn() as conn:
        conn.execute("DELETE FROM video_parts WHERE job_id = ?", (job_id,))
        for p in parts:
            pid = new_id("part")
            conn.execute(
                """
                INSERT INTO video_parts(
                    id, job_id, part_index, total_parts, file_path, duration,
                    has_cta, cta_text, is_final, gdrive_file_id, gdrive_web_link, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    job_id,
                    p["part_index"],
                    p["total_parts"],
                    p["file_path"],
                    p["duration"],
                    1 if p.get("has_cta") else 0,
                    p.get("cta_text"),
                    1 if p.get("is_final") else 0,
                    p.get("gdrive_file_id"),
                    p.get("gdrive_web_link"),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM video_parts WHERE id = ?", (pid,)).fetchone()
            out.append(dict(row))
    return out


def update_video_part_gdrive(part_id: str, file_id: str, web_link: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE video_parts SET gdrive_file_id = ?, gdrive_web_link = ? WHERE id = ?",
            (file_id, web_link, part_id),
        )


# --- Publish Task helpers ---

def create_publish_task(
    job_id: str,
    part_id: str,
    platform: str,
    title: str,
    caption: str,
    scheduled_at: str,
) -> dict[str, Any]:
    tid = new_id("pub")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO publish_tasks(
                id, job_id, part_id, platform, title, caption, status, scheduled_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, ?)
            """,
            (tid, job_id, part_id, platform, title, caption, scheduled_at, now),
        )
        row = conn.execute("SELECT * FROM publish_tasks WHERE id = ?", (tid,)).fetchone()
    return dict(row)


def list_publish_tasks(status: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = """
            SELECT pt.*, j.title AS job_title, vp.part_index, vp.total_parts, vp.file_path, vp.gdrive_web_link
            FROM publish_tasks pt
            JOIN jobs j ON j.id = pt.job_id
            JOIN video_parts vp ON vp.id = pt.part_id
        """
        vals: list[Any] = []
        if status:
            q += " WHERE pt.status = ?"
            vals.append(status)
        q += " ORDER BY pt.scheduled_at ASC"
        rows = conn.execute(q, vals).fetchall()
    return [dict(r) for r in rows]


def update_publish_task(task_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    cols = [f"{k} = ?" for k in kwargs]
    vals = list(kwargs.values()) + [task_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE publish_tasks SET {', '.join(cols)} WHERE id = ?", vals)
