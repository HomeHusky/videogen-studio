from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from app.config import DATABASE_URL, DB_PATH, DEFAULT_SETTINGS, deserialize_setting, serialize_setting

IS_POSTGRES = DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")

if IS_POSTGRES:
    import psycopg
    from psycopg.rows import dict_row


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def utc_plus_seconds(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def new_id(prefix: str = "") -> str:
    uid = uuid.uuid4().hex[:10]
    return f"{prefix}_{uid}" if prefix else uid


def get_db_info() -> dict[str, Any]:
    return {
        "engine": "postgresql" if IS_POSTGRES else "sqlite",
        "persistent": IS_POSTGRES,
    }


class _DBSession:
    """Unified thin DB wrapper supporting both SQLite and PostgreSQL (? -> %s)."""

    def __init__(self, conn: Any, is_pg: bool) -> None:
        self._conn = conn
        self.is_pg = is_pg

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_pg else query

    def execute(self, query: str, params: Any = ()) -> Any:
        q = self._sql(query)
        if self.is_pg:
            cur = self._conn.cursor()
            cur.execute(q, tuple(params) if params else ())
            return cur
        return self._conn.execute(q, tuple(params) if params else ())

    def fetchone(self, query: str, params: Any = ()) -> dict[str, Any] | None:
        cur = self.execute(query, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self, query: str, params: Any = ()) -> list[dict[str, Any]]:
        cur = self.execute(query, params)
        return [dict(r) for r in cur.fetchall()]


@contextmanager
def get_conn(immediate: bool = False) -> Iterator[_DBSession]:
    if IS_POSTGRES:
        pg_url = DATABASE_URL.replace("postgres://", "postgresql://", 1) if DATABASE_URL.startswith("postgres://") else DATABASE_URL
        conn = psycopg.connect(pg_url, row_factory=dict_row)
        sess = _DBSession(conn, is_pg=True)
        try:
            yield sess
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        if immediate:
            conn.execute("BEGIN IMMEDIATE;")
        sess = _DBSession(conn, is_pg=False)
        try:
            yield sess
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _existing_columns(conn: _DBSession, table: str) -> set[str]:
    if conn.is_pg:
        rows = conn.fetchall(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?", (table,)
        )
        return {r["column_name"] for r in rows}
    rows = conn.fetchall(f"PRAGMA table_info({table})")
    return {r["name"] for r in rows}


def init_db() -> None:
    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS batches (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'DRAFT',
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS video_sources (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            endpoint_url TEXT NOT NULL DEFAULT '',
            auth_token TEXT NOT NULL DEFAULT '',
            model_name TEXT NOT NULL DEFAULT '',
            extra_json TEXT NOT NULL DEFAULT '{}',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS social_accounts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            platform TEXT NOT NULL,
            handle TEXT NOT NULL DEFAULT '',
            credentials_json TEXT NOT NULL DEFAULT '{}',
            gdrive_folder_id TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            brief TEXT NOT NULL,
            image_paths_json TEXT NOT NULL DEFAULT '[]',
            platforms_json TEXT NOT NULL DEFAULT '[]',
            target_account_ids_json TEXT NOT NULL DEFAULT '[]',
            max_part_sec INTEGER NOT NULL DEFAULT 45,
            status TEXT NOT NULL DEFAULT 'QUEUED',
            source_mode TEXT NOT NULL DEFAULT 'auto_code',
            source_provider TEXT NOT NULL DEFAULT 'src_antigravity',
            external_prompt TEXT,
            raw_video_path TEXT,
            claimed_by TEXT,
            lease_until TEXT,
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
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS video_parts (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            part_index INTEGER NOT NULL,
            total_parts INTEGER NOT NULL,
            file_path TEXT NOT NULL,
            duration REAL NOT NULL,
            has_cta INTEGER NOT NULL DEFAULT 0,
            cta_text TEXT,
            is_final INTEGER NOT NULL DEFAULT 0,
            gdrive_file_id TEXT,
            gdrive_web_link TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS publish_tasks (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            part_id TEXT NOT NULL REFERENCES video_parts(id) ON DELETE CASCADE,
            platform TEXT NOT NULL,
            account_id TEXT,
            account_name TEXT,
            title TEXT NOT NULL,
            caption TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'SCHEDULED',
            scheduled_at TEXT NOT NULL,
            published_at TEXT,
            remote_url TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'antigravity_native',
            hostname TEXT NOT NULL DEFAULT '',
            capabilities_json TEXT NOT NULL DEFAULT '[]',
            state TEXT NOT NULL DEFAULT 'AVAILABLE',
            current_job_id TEXT,
            last_seen_at TEXT NOT NULL,
            schedule_enabled INTEGER NOT NULL DEFAULT 0,
            schedule_time TEXT NOT NULL DEFAULT '06:00',
            last_scheduled_date TEXT,
            quota_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_commands (
            id TEXT PRIMARY KEY,
            target_agent_id TEXT NOT NULL DEFAULT 'any',
            claimed_agent_id TEXT,
            command TEXT NOT NULL DEFAULT 'run_batch',
            batch_id TEXT,
            job_id TEXT,
            note TEXT,
            trigger_source TEXT NOT NULL DEFAULT 'manual_button',
            status TEXT NOT NULL DEFAULT 'PENDING',
            conversation_id TEXT,
            result_msg TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS media_blobs (
            id TEXT PRIMARY KEY,
            job_id TEXT,
            kind TEXT NOT NULL DEFAULT 'ref_image',
            filename TEXT NOT NULL,
            mime_type TEXT NOT NULL DEFAULT 'image/jpeg',
            data_b64 TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
    ]

    with get_conn() as conn:
        for stmt in ddl_statements:
            conn.execute(stmt)

        # Idempotent migrations for older SQLite/Postgres databases
        job_cols = _existing_columns(conn, "jobs")
        for col_name, col_def in [
            ("source_mode", "TEXT NOT NULL DEFAULT 'auto_code'"),
            ("source_provider", "TEXT NOT NULL DEFAULT 'src_antigravity'"),
            ("external_prompt", "TEXT"),
            ("raw_video_path", "TEXT"),
            ("claimed_by", "TEXT"),
            ("lease_until", "TEXT"),
            ("target_account_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
        ]:
            if col_name not in job_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

        pub_cols = _existing_columns(conn, "publish_tasks")
        for col_name, col_def in [
            ("account_id", "TEXT"),
            ("account_name", "TEXT"),
        ]:
            if col_name not in pub_cols:
                conn.execute(f"ALTER TABLE publish_tasks ADD COLUMN {col_name} {col_def}")

        agent_cols = _existing_columns(conn, "agents")
        if "quota_json" not in agent_cols:
            conn.execute("ALTER TABLE agents ADD COLUMN quota_json TEXT NOT NULL DEFAULT '{}'")

        # Seed default built-in video sources if none exist
        cnt = conn.fetchone("SELECT COUNT(*) AS c FROM video_sources")
        if cnt and int(cnt["c"]) == 0:
            now = utc_now()
            conn.execute(
                """
                INSERT INTO video_sources(id, name, kind, endpoint_url, model_name, active, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                ("src_antigravity", "Antigravity Native (0 API key)", "antigravity_code", "", "pro", now),
            )
            conn.execute(
                """
                INSERT INTO video_sources(id, name, kind, endpoint_url, model_name, active, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                ("src_flow_dropin", "Google Flow / Muse Drop-in (.mp4)", "flow_dropin", "https://labs.google/fx/tools/flow", "", now),
            )


def get_settings() -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    with get_conn() as conn:
        rows = conn.fetchall("SELECT key, value FROM app_settings")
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


# --- Video Sources (Pluggable Generators: Antigravity, Muse API, Flow, Custom Webhook) ---

def list_video_sources(active_only: bool = False) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = "SELECT * FROM video_sources"
        if active_only:
            q += " WHERE active = 1"
        q += " ORDER BY created_at ASC"
        rows = conn.fetchall(q)
    for r in rows:
        r["extra"] = json.loads(r.pop("extra_json", "{}") or "{}")
        r["has_token"] = bool(r.get("auth_token"))
    return rows


def get_video_source(source_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM video_sources WHERE id = ?", (source_id,))
    if not row:
        return None
    row["extra"] = json.loads(row.pop("extra_json", "{}") or "{}")
    row["has_token"] = bool(row.get("auth_token"))
    return row


def create_video_source(
    name: str,
    kind: str,
    endpoint_url: str = "",
    auth_token: str = "",
    model_name: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sid = new_id("src")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO video_sources(id, name, kind, endpoint_url, auth_token, model_name, extra_json, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (sid, name.strip(), kind.strip(), endpoint_url.strip(), auth_token.strip(), model_name.strip(), json.dumps(extra or {}), now),
        )
    return get_video_source(sid) or {}


def delete_video_source(source_id: str) -> None:
    if source_id in ("src_antigravity", "src_flow_dropin"):
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM video_sources WHERE id = ?", (source_id,))


# --- Social Accounts (Multi-Channel Publishing) ---

def list_social_accounts(active_only: bool = False) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = "SELECT * FROM social_accounts"
        if active_only:
            q += " WHERE active = 1"
        q += " ORDER BY created_at DESC"
        rows = conn.fetchall(q)
    for r in rows:
        creds = json.loads(r.pop("credentials_json", "{}") or "{}")
        r["credentials"] = creds
        r["has_credentials"] = any(bool(v) for v in creds.values())
    return rows


def get_social_account(account_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM social_accounts WHERE id = ?", (account_id,))
    if not row:
        return None
    creds = json.loads(row.pop("credentials_json", "{}") or "{}")
    row["credentials"] = creds
    row["has_credentials"] = any(bool(v) for v in creds.values())
    return row


def create_social_account(
    name: str,
    platform: str,
    handle: str = "",
    credentials: dict[str, Any] | None = None,
    gdrive_folder_id: str = "",
) -> dict[str, Any]:
    aid = new_id("acc")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO social_accounts(id, name, platform, handle, credentials_json, gdrive_folder_id, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (aid, name.strip(), platform.strip(), handle.strip(), json.dumps(credentials or {}), gdrive_folder_id.strip(), now),
        )
    return get_social_account(aid) or {}


def delete_social_account(account_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM social_accounts WHERE id = ?", (account_id,))


# --- Batch helpers ---

def create_batch(name: str) -> dict[str, Any]:
    bid = new_id("batch")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO batches(id, name, status, created_at) VALUES (?, ?, 'DRAFT', ?)",
            (bid, name, now),
        )
        row = conn.fetchone("SELECT * FROM batches WHERE id = ?", (bid,))
    return row or {}


def list_batches() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return conn.fetchall(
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
        )


def get_batch(batch_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        return conn.fetchone("SELECT * FROM batches WHERE id = ?", (batch_id,))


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


# --- Job helpers + Multi-Worker Atomic Lease ---

def _hydrate_job(conn: _DBSession, row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["image_paths"] = json.loads(d.pop("image_paths_json", "[]") or "[]")
    d["platforms"] = json.loads(d.pop("platforms_json", "[]") or "[]")
    d["target_account_ids"] = json.loads(d.pop("target_account_ids_json", "[]") or "[]")
    d["logs"] = json.loads(d.pop("logs_json", "[]") or "[]")
    qa_raw = d.pop("qa_report_json", None)
    d["qa_report"] = json.loads(qa_raw) if qa_raw else None
    d["parts"] = conn.fetchall(
        "SELECT * FROM video_parts WHERE job_id = ? ORDER BY part_index ASC", (d["id"],)
    )
    return d


def create_job(
    batch_id: str,
    title: str,
    brief: str,
    image_paths: list[str],
    platforms: list[str],
    max_part_sec: int,
    source_mode: str = "auto_code",
    source_provider: str = "src_antigravity",
    target_account_ids: list[str] | None = None,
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
                target_account_ids_json, max_part_sec, status, source_mode,
                source_provider, external_prompt, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                jid,
                batch_id,
                title,
                brief,
                json.dumps(image_paths),
                json.dumps(platforms),
                json.dumps(target_account_ids or []),
                max_part_sec,
                status,
                source_mode,
                source_provider,
                external_prompt,
                now,
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM jobs WHERE id = ?", (jid,))
        assert row is not None
        return _hydrate_job(conn, row)


def get_job(job_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM jobs WHERE id = ?", (job_id,))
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
        rows = conn.fetchall(q, vals)
        return [_hydrate_job(conn, r) for r in rows]


def release_expired_leases(stale_minutes: int = 25) -> int:
    """
    Liveness Reaper: guarantees no job or agent command ever gets stuck permanently.
    1) Reclaims jobs with expired leases OR stuck in active stages > stale_minutes.
    2) Times out agent_commands stuck in RUNNING > (stale_minutes + 5) minutes.
    Fixed lock order: jobs -> agent_commands (deadlock-free).
    """
    now = utc_now()
    stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
    cmd_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes + 5)).isoformat()
    with get_conn(immediate=True) as conn:
        expired = conn.fetchall(
            """
            SELECT id FROM jobs
            WHERE status IN ('CLAIMED', 'CODING', 'RENDERING', 'QA_REVIEW', 'UPLOADING_GDRIVE')
              AND (
                (lease_until IS NOT NULL AND lease_until < ?)
                OR (updated_at IS NOT NULL AND updated_at < ?)
              )
            """,
            (now, stale_cutoff),
        )
        for row in expired:
            conn.execute(
                "UPDATE jobs SET status = 'QUEUED', claimed_by = NULL, lease_until = NULL, updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
        conn.execute(
            """
            UPDATE agent_commands
            SET status = 'TIMEOUT', finished_at = ?, result_msg = 'Auto-recovered by liveness reaper'
            WHERE status = 'RUNNING' AND started_at IS NOT NULL AND started_at < ?
            """,
            (now, cmd_cutoff),
        )
        return len(expired)


def claim_next_job(
    worker_id: str,
    providers: list[str] | None = None,
    batch_id: str | None = None,
    lease_seconds: int = 600,
) -> dict[str, Any] | None:
    """
    Atomically claim 1 eligible job for `worker_id` so N parallel agents never duplicate work.
    Never touches PENDING_APPROVAL, APPROVED, PUBLISHED, or REJECTED jobs.
    """
    now = utc_now()
    lease_until = utc_plus_seconds(lease_seconds)

    with get_conn(immediate=True) as conn:
        # First reclaim any crashed worker leases or stale stuck jobs (Liveness)
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()
        conn.execute(
            """
            UPDATE jobs SET status = 'QUEUED', claimed_by = NULL, lease_until = NULL, updated_at = ?
            WHERE status IN ('CLAIMED', 'CODING', 'RENDERING', 'QA_REVIEW', 'UPLOADING_GDRIVE')
              AND ((lease_until IS NOT NULL AND lease_until < ?) OR (updated_at IS NOT NULL AND updated_at < ?))
            """,
            (now, now, stale_cutoff),
        )

        clauses = [
            "source_mode = 'auto_code'",
            "status IN ('QUEUED', 'FAILED', 'QA_FAILED', 'REPAIRING')",
        ]
        vals: list[Any] = []
        if batch_id:
            clauses.append("batch_id = ?")
            vals.append(batch_id)
        if providers:
            ph = ",".join("?" for _ in providers)
            clauses.append(f"source_provider IN ({ph})")
            vals.extend(providers)

        lock_sql = " FOR UPDATE SKIP LOCKED" if conn.is_pg else ""
        row = conn.fetchone(
            f"SELECT * FROM jobs WHERE {' AND '.join(clauses)} ORDER BY created_at ASC LIMIT 1{lock_sql}",
            vals,
        )
        if not row:
            return None

        conn.execute(
            "UPDATE jobs SET status = 'CLAIMED', claimed_by = ?, lease_until = ?, updated_at = ? WHERE id = ?",
            (worker_id, lease_until, now, row["id"]),
        )
        updated = conn.fetchone("SELECT * FROM jobs WHERE id = ?", (row["id"],))
        assert updated is not None
        return _hydrate_job(conn, updated)


def heartbeat_job_lease(job_id: str, worker_id: str, lease_seconds: int = 600) -> bool:
    lease_until = utc_plus_seconds(lease_seconds)
    now = utc_now()
    with get_conn() as conn:
        row = conn.fetchone("SELECT claimed_by FROM jobs WHERE id = ?", (job_id,))
        if not row:
            return False
        if row["claimed_by"] and row["claimed_by"] != worker_id:
            return False
        conn.execute(
            "UPDATE jobs SET claimed_by = ?, lease_until = ?, updated_at = ? WHERE id = ?",
            (worker_id, lease_until, now, job_id),
        )
        return True


def release_job_lease(job_id: str, worker_id: str, reason: str = "") -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status = 'QUEUED', claimed_by = NULL, lease_until = NULL, updated_at = ? WHERE id = ?",
            (now, job_id),
        )
    if reason:
        append_job_log(job_id, "LEASE", f"Worker {worker_id} released job: {reason}")


def list_active_workers() -> list[dict[str, Any]]:
    now = utc_now()
    with get_conn() as conn:
        return conn.fetchall(
            """
            SELECT claimed_by AS worker_id, id AS job_id, title, status, lease_until
            FROM jobs
            WHERE claimed_by IS NOT NULL AND lease_until IS NOT NULL AND lease_until >= ?
              AND status IN ('CLAIMED', 'CODING', 'RENDERING', 'QA_REVIEW', 'UPLOADING_GDRIVE')
            ORDER BY lease_until DESC
            """,
            (now,),
        )


def append_job_log(job_id: str, stage: str, message: str) -> None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT logs_json FROM jobs WHERE id = ?", (job_id,))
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
    if "target_account_ids" in kwargs:
        kwargs["target_account_ids_json"] = json.dumps(kwargs.pop("target_account_ids"))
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
            row = conn.fetchone("SELECT * FROM video_parts WHERE id = ?", (pid,))
            if row:
                out.append(row)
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
    account_id: str | None = None,
    account_name: str | None = None,
) -> dict[str, Any]:
    tid = new_id("pub")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO publish_tasks(
                id, job_id, part_id, platform, account_id, account_name,
                title, caption, status, scheduled_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, ?)
            """,
            (tid, job_id, part_id, platform, account_id, account_name, title, caption, scheduled_at, now),
        )
        row = conn.fetchone("SELECT * FROM publish_tasks WHERE id = ?", (tid,))
    return row or {}


def list_publish_tasks(status: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = """
            SELECT pt.*, j.title AS job_title, vp.part_index, vp.total_parts, vp.file_path, vp.gdrive_file_id, vp.gdrive_web_link
            FROM publish_tasks pt
            JOIN jobs j ON j.id = pt.job_id
            JOIN video_parts vp ON vp.id = pt.part_id
        """
        vals: list[Any] = []
        if status:
            q += " WHERE pt.status = ?"
            vals.append(status)
        q += " ORDER BY pt.scheduled_at ASC"
        return conn.fetchall(q, vals)


def update_publish_task(task_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    cols = [f"{k} = ?" for k in kwargs]
    vals = list(kwargs.values()) + [task_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE publish_tasks SET {', '.join(cols)} WHERE id = ?", vals)


# --- Connected Agents Registry & Command Queue (Manual Run + Per-Agent Schedule) ---

def upsert_agent_heartbeat(
    agent_id: str,
    name: str,
    kind: str = "antigravity_native",
    hostname: str = "",
    capabilities: list[str] | None = None,
    state: str = "AVAILABLE",
    current_job_id: str | None = None,
    quota: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = utc_now()
    caps_json = json.dumps(capabilities or ["antigravity_code", "gdrive"])
    q_json = json.dumps(quota, ensure_ascii=False) if quota is not None else None
    with get_conn() as conn:
        existing = conn.fetchone("SELECT id FROM agents WHERE id = ?", (agent_id,))
        if existing:
            if q_json is not None:
                conn.execute(
                    """
                    UPDATE agents
                    SET name = ?, kind = ?, hostname = ?, capabilities_json = ?,
                        state = ?, current_job_id = ?, quota_json = ?, last_seen_at = ?
                    WHERE id = ?
                    """,
                    (name, kind, hostname, caps_json, state, current_job_id, q_json, now, agent_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE agents
                    SET name = ?, kind = ?, hostname = ?, capabilities_json = ?,
                        state = ?, current_job_id = ?, last_seen_at = ?
                    WHERE id = ?
                    """,
                    (name, kind, hostname, caps_json, state, current_job_id, now, agent_id),
                )
        else:
            conn.execute(
                """
                INSERT INTO agents(
                    id, name, kind, hostname, capabilities_json, state,
                    current_job_id, last_seen_at, schedule_enabled, schedule_time, quota_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '06:00', ?, ?)
                """,
                (agent_id, name, kind, hostname, caps_json, state, current_job_id, now, q_json or "{}", now),
            )
        row = conn.fetchone("SELECT * FROM agents WHERE id = ?", (agent_id,))
    return _hydrate_agent(row) if row else {}


def _hydrate_agent(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["capabilities"] = json.loads(d.pop("capabilities_json", "[]") or "[]")
    try:
        d["quota"] = json.loads(d.pop("quota_json", "{}") or "{}")
    except Exception:
        d["quota"] = {}
    d["schedule_enabled"] = bool(d.get("schedule_enabled"))
    try:
        last_dt = datetime.fromisoformat(d["last_seen_at"])
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        age_sec = max(0, int((datetime.now(timezone.utc) - last_dt).total_seconds()))
    except Exception:
        age_sec = 9999
    d["seconds_since_seen"] = age_sec
    offline_after = 2100 if d.get("kind") == "antigravity_cloud" else 45
    if age_sec > offline_after:
        d["live_status"] = "OFFLINE"
    elif d.get("state") == "BUSY":
        d["live_status"] = "BUSY"
    else:
        d["live_status"] = "AVAILABLE"
    return d


def list_agents() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.fetchall("SELECT * FROM agents ORDER BY last_seen_at DESC")
    return [_hydrate_agent(r) for r in rows]


def get_agent(agent_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM agents WHERE id = ?", (agent_id,))
    return _hydrate_agent(row) if row else None


def update_agent_schedule(
    agent_id: str,
    schedule_enabled: bool,
    schedule_time: str,
    last_scheduled_date: str | None = None,
) -> dict[str, Any] | None:
    with get_conn() as conn:
        if last_scheduled_date is not None:
            conn.execute(
                "UPDATE agents SET schedule_enabled = ?, schedule_time = ?, last_scheduled_date = ? WHERE id = ?",
                (1 if schedule_enabled else 0, schedule_time.strip(), last_scheduled_date, agent_id),
            )
        else:
            conn.execute(
                "UPDATE agents SET schedule_enabled = ?, schedule_time = ? WHERE id = ?",
                (1 if schedule_enabled else 0, schedule_time.strip(), agent_id),
            )
        row = conn.fetchone("SELECT * FROM agents WHERE id = ?", (agent_id,))
    return _hydrate_agent(row) if row else None


def mark_agent_scheduled_today(agent_id: str, date_str: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE agents SET last_scheduled_date = ? WHERE id = ?", (date_str, agent_id))


def delete_agent(agent_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))


def enqueue_agent_command(
    target_agent_id: str = "any",
    command: str = "run_batch",
    batch_id: str | None = None,
    job_id: str | None = None,
    note: str | None = None,
    trigger_source: str = "manual_button",
) -> dict[str, Any]:
    cid = new_id("cmd")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO agent_commands(
                id, target_agent_id, command, batch_id, job_id, note,
                trigger_source, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (cid, target_agent_id or "any", command, batch_id, job_id, note, trigger_source, now),
        )
        row = conn.fetchone("SELECT * FROM agent_commands WHERE id = ?", (cid,))
    return row or {}


def poll_command_for_agent(agent_id: str) -> dict[str, Any] | None:
    """Atomically dequeue 1 PENDING command targeted at `agent_id` or `'any'`."""
    now = utc_now()
    with get_conn(immediate=True) as conn:
        lock_sql = " FOR UPDATE SKIP LOCKED" if conn.is_pg else ""
        row = conn.fetchone(
            f"""
            SELECT * FROM agent_commands
            WHERE status = 'PENDING' AND (target_agent_id = ? OR target_agent_id = 'any')
            ORDER BY CASE WHEN target_agent_id = ? THEN 0 ELSE 1 END, created_at ASC
            LIMIT 1{lock_sql}
            """,
            (agent_id, agent_id),
        )
        if not row:
            return None
        conn.execute(
            "UPDATE agent_commands SET status = 'RUNNING', claimed_agent_id = ?, started_at = ? WHERE id = ?",
            (agent_id, now, row["id"]),
        )
        updated = conn.fetchone("SELECT * FROM agent_commands WHERE id = ?", (row["id"],))
    return updated


def complete_agent_command(
    cmd_id: str,
    status: str = "DONE",
    conversation_id: str | None = None,
    result_msg: str | None = None,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE agent_commands
            SET status = ?, conversation_id = COALESCE(?, conversation_id),
                result_msg = COALESCE(?, result_msg), finished_at = ?
            WHERE id = ?
            """,
            (status, conversation_id, result_msg, now, cmd_id),
        )


def list_agent_commands(limit: int = 20) -> list[dict[str, Any]]:
    with get_conn() as conn:
        return conn.fetchall(
            "SELECT * FROM agent_commands ORDER BY created_at DESC LIMIT ?", (limit,)
        )


def enqueue_cloud_dispatch(
    command: str = "run_batch",
    batch_id: str | None = None,
    job_id: str | None = None,
    note: str | None = None,
    trigger_source: str = "cloud_button",
) -> dict[str, Any]:
    """
    Enqueue a one-shot Cloud Dispatch trigger (deduplicated if an identical PENDING cloud trigger exists).
    """
    with get_conn() as conn:
        existing = conn.fetchone(
            """
            SELECT * FROM agent_commands
            WHERE target_agent_id = 'cloud' AND status = 'PENDING'
              AND COALESCE(batch_id, '') = COALESCE(?, '')
              AND COALESCE(job_id, '') = COALESCE(?, '')
            ORDER BY created_at DESC LIMIT 1
            """,
            (batch_id, job_id),
        )
        if existing:
            return existing
    return enqueue_agent_command(
        target_agent_id="cloud",
        command=command,
        batch_id=batch_id,
        job_id=job_id,
        note=note,
        trigger_source=trigger_source,
    )


def list_pending_cloud_commands() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return conn.fetchall(
            """
            SELECT * FROM agent_commands
            WHERE target_agent_id = 'cloud' AND status IN ('PENDING', 'RUNNING')
            ORDER BY created_at ASC
            """
        )


def claim_cloud_dispatch(worker_id: str = "cloud-agy") -> dict[str, Any] | None:
    """
    Atomically claim 1 PENDING one-shot cloud trigger (or orphaned 'any' trigger when no local PC is online).
    """
    now = utc_now()
    with get_conn(immediate=True) as conn:
        lock_sql = " FOR UPDATE SKIP LOCKED" if conn.is_pg else ""
        row = conn.fetchone(
            f"""
            SELECT * FROM agent_commands
            WHERE status = 'PENDING' AND target_agent_id IN ('cloud', 'any')
            ORDER BY CASE WHEN target_agent_id = 'cloud' THEN 0 ELSE 1 END, created_at ASC
            LIMIT 1{lock_sql}
            """
        )
        if not row:
            return None
        conn.execute(
            "UPDATE agent_commands SET status = 'RUNNING', claimed_agent_id = ?, started_at = ? WHERE id = ?",
            (worker_id, now, row["id"]),
        )
        updated = conn.fetchone("SELECT * FROM agent_commands WHERE id = ?", (row["id"],))
    return updated


def cancel_pending_cloud_commands() -> int:
    now = utc_now()
    with get_conn() as conn:
        pending = conn.fetchall(
            "SELECT id FROM agent_commands WHERE target_agent_id = 'cloud' AND status = 'PENDING'"
        )
        if not pending:
            return 0
        conn.execute(
            "UPDATE agent_commands SET status = 'CANCELED', finished_at = ?, result_msg = 'Canceled by user' "
            "WHERE target_agent_id = 'cloud' AND status = 'PENDING'",
            (now,),
        )
    return len(pending)


# --- Persistent Media Blobs (survive Render Free ephemeral disk wipes!) ---

def save_media_blob(
    data_b64: str,
    filename: str = "image.jpg",
    mime_type: str = "image/jpeg",
    kind: str = "ref_image",
    job_id: str | None = None,
) -> str:
    bid = new_id("blob")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO media_blobs(id, job_id, kind, filename, mime_type, data_b64, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (bid, job_id, kind, filename, mime_type, data_b64, now),
        )
    return bid


def get_media_blob(blob_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        return conn.fetchone("SELECT * FROM media_blobs WHERE id = ?", (blob_id,))
