from __future__ import annotations

import calendar
import json
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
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
        """CREATE TABLE IF NOT EXISTS scout_runs (
            day TEXT PRIMARY KEY,
            stage TEXT NOT NULL,
            payload TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            job_id TEXT UNIQUE
        )""",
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
            video_type TEXT NOT NULL DEFAULT 'silent_game',
            language TEXT NOT NULL DEFAULT 'en',
            voice_script TEXT,
            voice_config_json TEXT NOT NULL DEFAULT '{}',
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
            feedback_history_json TEXT NOT NULL DEFAULT '[]',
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
        """
        CREATE TABLE IF NOT EXISTS feedback_entries (
            id TEXT PRIMARY KEY,
            job_id TEXT,
            job_title TEXT NOT NULL DEFAULT '',
            attempt INTEGER NOT NULL DEFAULT 1,
            feedback_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'NEW',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS memory_rules (
            id TEXT PRIMARY KEY,
            polarity TEXT NOT NULL DEFAULT 'DO',
            topic TEXT NOT NULL DEFAULT 'GENERAL',
            rule_text TEXT NOT NULL,
            rationale TEXT NOT NULL DEFAULT '',
            evidence_count INTEGER NOT NULL DEFAULT 1,
            source_feedback_ids_json TEXT NOT NULL DEFAULT '[]',
            conflict_flag INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS muse_connector (
            id INTEGER PRIMARY KEY, key_hash TEXT NOT NULL, paused INTEGER NOT NULL
        )
        """,
        "INSERT INTO muse_connector(id,key_hash,paused) VALUES (1, '', 0) ON CONFLICT(id) DO NOTHING",
        """
        CREATE TABLE IF NOT EXISTS muse_drive_reader (
            id INTEGER PRIMARY KEY, encrypted_config TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS muse_workers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            key_hash TEXT NOT NULL,
            paused INTEGER NOT NULL DEFAULT 0,
            quota_paused_at TEXT,
            worker_limit INTEGER NOT NULL DEFAULT 6,
            last_seen_at TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_usage_events (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            job_id TEXT,
            event_type TEXT NOT NULL DEFAULT 'render',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS ai_coding_accounts (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT 'manual',
            external_id TEXT,
            provider TEXT NOT NULL DEFAULT 'other',
            label TEXT NOT NULL,
            email TEXT,
            plan_name TEXT,
            renewal_date TEXT,
            billing_cycle TEXT NOT NULL DEFAULT 'monthly',
            cost_amount REAL NOT NULL DEFAULT 0,
            cost_currency TEXT NOT NULL DEFAULT 'USD',
            status TEXT NOT NULL DEFAULT 'active',
            quotas_json TEXT NOT NULL DEFAULT '[]',
            usage_message TEXT,
            notes TEXT,
            last_synced_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS publications (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            publish_task_id TEXT,
            platform TEXT NOT NULL,
            account_id TEXT,
            post_id TEXT,
            post_url TEXT,
            published_at TEXT NOT NULL,
            caption TEXT NOT NULL DEFAULT '',
            disclosure_enabled INTEGER NOT NULL DEFAULT 0,
            disclosure_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS analytics_snapshots (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            publication_id TEXT REFERENCES publications(id) ON DELETE CASCADE,
            platform TEXT NOT NULL DEFAULT '',
            account_id TEXT,
            window_label TEXT NOT NULL DEFAULT 'custom',
            captured_at TEXT NOT NULL,
            views INTEGER NOT NULL DEFAULT 0,
            unique_viewers INTEGER,
            avg_view_duration_sec REAL,
            completion_rate REAL,
            likes INTEGER NOT NULL DEFAULT 0,
            comments INTEGER NOT NULL DEFAULT 0,
            shares INTEGER NOT NULL DEFAULT 0,
            saves INTEGER NOT NULL DEFAULT 0,
            follows INTEGER NOT NULL DEFAULT 0,
            traffic_source_json TEXT NOT NULL DEFAULT '{}',
            retention_curve_json TEXT NOT NULL DEFAULT '[]',
            biggest_drop_second REAL,
            biggest_drop_beat TEXT,
            biggest_drop_delta REAL,
            raw_metrics_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS experiment_plans (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            batch_id TEXT,
            account_id TEXT,
            platform TEXT NOT NULL DEFAULT 'multi',
            status TEXT NOT NULL DEFAULT 'PLANNED',
            evaluation_window_hours INTEGER NOT NULL DEFAULT 72,
            config_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
    ]

    with get_conn() as conn:
        for stmt in ddl_statements:
            conn.execute(stmt)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ai_coding_accounts_ext_idx "
            "ON ai_coding_accounts(source, external_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS publications_job_idx ON publications(job_id, platform)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS analytics_job_idx ON analytics_snapshots(job_id, captured_at)"
        )

        # Idempotent migrations for older SQLite/Postgres databases
        job_cols = _existing_columns(conn, "jobs")
        for col_name, col_def in [
            ("source_mode", "TEXT NOT NULL DEFAULT 'auto_code'"),
            ("source_provider", "TEXT NOT NULL DEFAULT 'src_antigravity'"),
            ("external_prompt", "TEXT"),
            ("raw_video_path", "TEXT"),
            ("claimed_by", "TEXT"),
            ("lease_until", "TEXT"),
            ("muse_receipt", "TEXT"),
            ("muse_dispatch", "TEXT"),
            ("muse_worker_id", "TEXT"),
            ("muse_versions", "TEXT NOT NULL DEFAULT '[]'"),
            ("muse_retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("muse_retry_after", "TEXT"),
            ("segment_sec", "INTEGER NOT NULL DEFAULT 10"),
            ("target_account_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("feedback_history_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("video_type", "TEXT NOT NULL DEFAULT 'silent_game'"),
            ("language", "TEXT NOT NULL DEFAULT 'en'"),
            ("voice_script", "TEXT"),
            ("voice_config_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("duration_mode", "TEXT NOT NULL DEFAULT 'exact'"),
            ("duration_target_seconds", "INTEGER"),
            ("duration_min_seconds", "INTEGER"),
            ("duration_max_seconds", "INTEGER"),
            ("source_clip_budget", "INTEGER"),
            ("regeneration_budget", "INTEGER NOT NULL DEFAULT 0"),
            ("allow_trim", "INTEGER"),
            ("creative_freedom", "TEXT NOT NULL DEFAULT 'strict'"),
            ("creative_spec_json", "TEXT"),
            ("creative_format", "TEXT"),
            ("series_id", "TEXT"),
            ("experiment_id", "TEXT"),
            ("parent_job_id", "TEXT"),
        ]:
            if col_name not in job_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

        conn.execute("CREATE INDEX IF NOT EXISTS jobs_muse_queue ON jobs(source_mode, status, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS jobs_experiment_idx ON jobs(experiment_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS jobs_format_idx ON jobs(creative_format)")
        muse_cols = _existing_columns(conn, "muse_connector")
        for column in ("clip_limit", "video_limit", "worker_limit"):
            if column not in muse_cols:
                conn.execute(f"ALTER TABLE muse_connector ADD COLUMN {column} INTEGER NOT NULL DEFAULT 6")
        if "primary_paused" not in muse_cols:
            conn.execute("ALTER TABLE muse_connector ADD COLUMN primary_paused INTEGER NOT NULL DEFAULT 0")
        if "primary_quota_paused_at" not in muse_cols:
            conn.execute("ALTER TABLE muse_connector ADD COLUMN primary_quota_paused_at TEXT")
        if "primary_last_seen_at" not in muse_cols:
            conn.execute("ALTER TABLE muse_connector ADD COLUMN primary_last_seen_at TEXT")
        pub_cols = _existing_columns(conn, "publish_tasks")
        for col_name, col_def in [
            ("account_id", "TEXT"),
            ("account_name", "TEXT"),
            ("post_id", "TEXT"),
            ("disclosure_enabled", "INTEGER"),
            ("disclosure_json", "TEXT"),
        ]:
            if col_name not in pub_cols:
                conn.execute(f"ALTER TABLE publish_tasks ADD COLUMN {col_name} {col_def}")

        mem_cols = _existing_columns(conn, "memory_rules")
        for col_name, col_def in [
            ("priority", "TEXT NOT NULL DEFAULT 'should'"),
            ("scope", "TEXT NOT NULL DEFAULT 'other'"),
        ]:
            if col_name not in mem_cols:
                conn.execute(f"ALTER TABLE memory_rules ADD COLUMN {col_name} {col_def}")

        agent_cols = _existing_columns(conn, "agents")
        for col_name, col_def in [
            ("quota_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("custom_name", "TEXT"),
            ("quota_limit_5h", "INTEGER NOT NULL DEFAULT 6"),
            ("quota_limit_weekly", "INTEGER NOT NULL DEFAULT 35"),
            ("quota_exhausted_until", "TEXT"),
        ]:
            if col_name not in agent_cols:
                conn.execute(f"ALTER TABLE agents ADD COLUMN {col_name} {col_def}")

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


def update_social_account(
    account_id: str,
    name: str | None = None,
    platform: str | None = None,
    handle: str | None = None,
    credentials: dict[str, Any] | None = None,
    gdrive_folder_id: str | None = None,
) -> dict[str, Any] | None:
    cur = get_social_account(account_id)
    if not cur:
        return None
    new_name = name.strip() if name is not None and name.strip() else cur["name"]
    new_plat = platform.strip() if platform is not None and platform.strip() else cur["platform"]
    new_handle = handle.strip() if handle is not None else cur.get("handle", "")
    new_folder = gdrive_folder_id.strip() if gdrive_folder_id is not None else cur.get("gdrive_folder_id", "")
    merged_creds = dict(cur.get("credentials") or {})
    if credentials is not None:
        for k, v in credentials.items():
            # Keep existing secret token when client sends masked "***" or omits token update
            if "token" in k.lower() and (v == "***" or v is None):
                continue
            merged_creds[k] = v
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE social_accounts
            SET name = ?, platform = ?, handle = ?, credentials_json = ?, gdrive_folder_id = ?
            WHERE id = ?
            """,
            (new_name, new_plat, new_handle, json.dumps(merged_creds, ensure_ascii=False), new_folder, account_id),
        )
    return get_social_account(account_id)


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


def rename_batch(batch_id: str, name: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("UPDATE batches SET name = ? WHERE id = ?", (name.strip(), batch_id))
        return conn.fetchone("SELECT * FROM batches WHERE id = ?", (batch_id,))


def delete_batch(batch_id: str) -> bool:
    with get_conn() as conn:
        row = conn.fetchone("SELECT id FROM batches WHERE id = ?", (batch_id,))
        if not row:
            return False
        jrows = conn.fetchall("SELECT id FROM jobs WHERE batch_id = ?", (batch_id,))
        for jr in jrows:
            jid = jr["id"]
            conn.execute("DELETE FROM analytics_snapshots WHERE job_id = ?", (jid,))
            conn.execute("DELETE FROM publications WHERE job_id = ?", (jid,))
            conn.execute("DELETE FROM publish_tasks WHERE job_id = ?", (jid,))
            conn.execute("DELETE FROM video_parts WHERE job_id = ?", (jid,))
            conn.execute("DELETE FROM media_blobs WHERE job_id = ?", (jid,))
        conn.execute("DELETE FROM jobs WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
        return True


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
    try:
        d["feedback_history"] = json.loads(d.pop("feedback_history_json", "[]") or "[]")
    except Exception:
        d["feedback_history"] = []
    try:
        d["voice_config"] = json.loads(d.pop("voice_config_json", "{}") or "{}")
    except Exception:
        d["voice_config"] = {}
    d["video_type"] = d.get("video_type") or "silent_game"
    d["language"] = d.get("language") or "en"
    d["muse_versions"] = json.loads(d.get("muse_versions") or "[]")
    d["duration_mode"] = d.get("duration_mode") or "exact"
    d["regeneration_budget"] = int(d.get("regeneration_budget") or 0)
    if d.get("allow_trim") is not None:
        d["allow_trim"] = bool(d["allow_trim"])
    d["creative_freedom"] = d.get("creative_freedom") or "strict"
    spec_raw = d.pop("creative_spec_json", None)
    try:
        spec = json.loads(spec_raw) if spec_raw else None
    except Exception:
        spec = None
    d["creative_spec"] = spec
    if isinstance(spec, dict):
        for key in (
            "must_keep",
            "can_change",
            "avoid",
            "creative",
            "segments",
            "character_bible",
            "set_bible",
            "captions",
            "audio",
            "rights",
            "disclosure",
            "experiment",
            "validation_warnings",
        ):
            if key in spec:
                d[key] = spec[key]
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
    video_type: str = "silent_game",
    language: str = "en",
    voice_script: str | None = None,
    voice_config: dict[str, Any] | None = None,
    duration_mode: str = "exact",
    duration_target_seconds: int | None = None,
    duration_min_seconds: int | None = None,
    duration_max_seconds: int | None = None,
    source_clip_budget: int | None = None,
    regeneration_budget: int = 0,
    allow_trim: bool | None = None,
    creative_freedom: str = "strict",
    creative_spec: dict[str, Any] | None = None,
    creative_format: str | None = None,
    series_id: str | None = None,
    experiment_id: str | None = None,
    parent_job_id: str | None = None,
) -> dict[str, Any]:
    jid = new_id("job")
    now = utc_now()
    status = initial_status or ("AWAITING_VIDEO" if source_mode == "external_dropin" else "QUEUED")
    vtype = "voiceover" if str(video_type or "").lower() == "voiceover" else "silent_game"
    lang = "vi" if str(language or "").lower().startswith("vi") else "en"
    allow_trim_db = None if allow_trim is None else (1 if allow_trim else 0)
    spec_json = json.dumps(creative_spec, ensure_ascii=False) if creative_spec else None
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO jobs(
                id, batch_id, title, brief, image_paths_json, platforms_json,
                target_account_ids_json, max_part_sec, status, source_mode,
                source_provider, video_type, language, voice_script, voice_config_json,
                external_prompt, duration_mode, duration_target_seconds,
                duration_min_seconds, duration_max_seconds, source_clip_budget,
                regeneration_budget, allow_trim, creative_freedom, creative_spec_json,
                creative_format, series_id, experiment_id, parent_job_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                vtype,
                lang,
                voice_script,
                json.dumps(voice_config or {}, ensure_ascii=False),
                external_prompt,
                duration_mode or "exact",
                duration_target_seconds,
                duration_min_seconds,
                duration_max_seconds,
                source_clip_budget,
                max(0, int(regeneration_budget or 0)),
                allow_trim_db,
                creative_freedom or "strict",
                spec_json,
                creative_format,
                series_id,
                experiment_id,
                parent_job_id,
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
        conn.execute(
            "INSERT INTO agent_usage_events(id, agent_id, job_id, event_type, created_at) VALUES (?, ?, ?, 'render', ?)",
            (new_id("use"), worker_id, row["id"], now),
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
    if "image_paths" in kwargs:
        kwargs["image_paths_json"] = json.dumps(kwargs.pop("image_paths"))
    if "voice_config" in kwargs:
        kwargs["voice_config_json"] = json.dumps(kwargs.pop("voice_config"), ensure_ascii=False)
    if "creative_spec" in kwargs:
        spec = kwargs.pop("creative_spec")
        kwargs["creative_spec_json"] = json.dumps(spec, ensure_ascii=False) if spec is not None else None
    if "allow_trim" in kwargs and kwargs["allow_trim"] is not None:
        kwargs["allow_trim"] = 1 if kwargs["allow_trim"] else 0
    kwargs["updated_at"] = utc_now()
    cols = [f"{k} = ?" for k in kwargs]
    vals = list(kwargs.values()) + [job_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE jobs SET {', '.join(cols)} WHERE id = ?", vals)


def delete_job(job_id: str) -> str | None:
    """Delete a job and all its associated parts, publish tasks, publications, analytics, and media blobs. Returns batch_id if found."""
    with get_conn() as conn:
        row = conn.fetchone("SELECT batch_id FROM jobs WHERE id = ?", (job_id,))
        if not row:
            return None
        bid = row["batch_id"]
        conn.execute("DELETE FROM analytics_snapshots WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM publications WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM publish_tasks WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM video_parts WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM media_blobs WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return bid


def replace_video_parts(job_id: str, parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now = utc_now()
    out: list[dict[str, Any]] = []
    with get_conn() as conn:
        # Keep previews already written for this revision, prune obsolete parts.
        keep = [f"vblob_{job_id}_p{int(p['part_index'])}" for p in parts
                if str(p.get("file_path", "")).startswith(f"db://vblob_{job_id}_p")]
        sql = "DELETE FROM media_blobs WHERE job_id = ? AND kind = 'video_preview'"
        if keep:
            sql += " AND id NOT IN (" + ",".join("?" for _ in keep) + ")"
        conn.execute(sql, (job_id, *keep))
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
    transaction: _DBSession | None = None,
    disclosure_enabled: bool | None = None,
    disclosure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tid = new_id("pub")
    now = utc_now()
    disc_int = None if disclosure_enabled is None else (1 if disclosure_enabled else 0)
    disc_json = json.dumps(disclosure, ensure_ascii=False) if disclosure is not None else None
    with (nullcontext(transaction) if transaction else get_conn()) as conn:
        conn.execute(
            """
            INSERT INTO publish_tasks(
                id, job_id, part_id, platform, account_id, account_name,
                title, caption, status, scheduled_at, disclosure_enabled, disclosure_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, ?, ?, ?)
            """,
            (
                tid,
                job_id,
                part_id,
                platform,
                account_id,
                account_name,
                title,
                caption,
                scheduled_at,
                disc_int,
                disc_json,
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM publish_tasks WHERE id = ?", (tid,))
    return row or {}


def list_publish_tasks(status: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = """
            SELECT pt.*, j.title AS job_title, j.batch_id AS batch_id, b.name AS batch_name,
                   j.image_paths_json AS job_image_paths_json, j.qa_sheet_path AS job_qa_sheet_path,
                   j.winner AS job_winner, j.source_mode, j.attempt,
                   vp.part_index, vp.total_parts, vp.duration AS part_duration,
                   vp.file_path, vp.gdrive_file_id, vp.gdrive_web_link
            FROM publish_tasks pt
            JOIN jobs j ON j.id = pt.job_id
            LEFT JOIN batches b ON b.id = j.batch_id
            JOIN video_parts vp ON vp.id = pt.part_id
        """
        vals: list[Any] = []
        if status:
            q += " WHERE pt.status = ?"
            vals.append(status)
        q += " ORDER BY pt.scheduled_at ASC"
        return conn.fetchall(q, vals)


def get_publish_task(task_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        return conn.fetchone(
            """
            SELECT pt.*, j.title AS job_title, j.batch_id AS batch_id, b.name AS batch_name,
                   j.image_paths_json AS job_image_paths_json, j.qa_sheet_path AS job_qa_sheet_path,
                   j.winner AS job_winner, j.source_mode, j.attempt,
                   vp.part_index, vp.total_parts, vp.duration AS part_duration,
                   vp.file_path, vp.gdrive_file_id, vp.gdrive_web_link
            FROM publish_tasks pt
            JOIN jobs j ON j.id = pt.job_id
            LEFT JOIN batches b ON b.id = j.batch_id
            JOIN video_parts vp ON vp.id = pt.part_id
            WHERE pt.id = ?
            """,
            (task_id,),
        )


def update_publish_task(task_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    cols = [f"{k} = ?" for k in kwargs]
    vals = list(kwargs.values()) + [task_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE publish_tasks SET {', '.join(cols)} WHERE id = ?", vals)


def delete_publish_task(task_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM publish_tasks WHERE id = ?", (task_id,))
        return bool(cur.rowcount)


# --- Connected Agents Registry & Command Queue (Manual Run + Per-Agent Schedule) ---

def _get_agent_usage_map(conn: _Conn, agent_id: str | None = None) -> dict[str, dict[str, Any]]:
    """Aggregate rolling 5-hour and 7-day render usage counts per agent_id."""
    now_dt = datetime.now(timezone.utc)
    cutoff_7d = (now_dt - timedelta(days=7)).isoformat()
    cutoff_5h = (now_dt - timedelta(hours=5)).isoformat()
    if agent_id:
        rows = conn.fetchall(
            "SELECT agent_id, created_at FROM agent_usage_events WHERE agent_id = ? AND created_at >= ? ORDER BY created_at ASC",
            (agent_id, cutoff_7d),
        )
    else:
        rows = conn.fetchall(
            "SELECT agent_id, created_at FROM agent_usage_events WHERE created_at >= ? ORDER BY created_at ASC",
            (cutoff_7d,),
        )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        aid = str(r["agent_id"])
        ts = str(r["created_at"] or "")
        st = out.setdefault(aid, {"used_5h": 0, "used_7d": 0, "oldest_5h": None, "oldest_7d": None})
        st["used_7d"] += 1
        if st["oldest_7d"] is None:
            st["oldest_7d"] = ts
        if ts >= cutoff_5h:
            st["used_5h"] += 1
            if st["oldest_5h"] is None:
                st["oldest_5h"] = ts
    return out


def record_agent_usage(agent_id: str, job_id: str | None = None, event_type: str = "render") -> None:
    if not (agent_id or "").strip():
        return
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO agent_usage_events(id, agent_id, job_id, event_type, created_at) VALUES (?, ?, ?, ?, ?)",
            (new_id("use"), agent_id.strip(), job_id, event_type, utc_now()),
        )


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
        usage = _get_agent_usage_map(conn, agent_id).get(agent_id)
    return _hydrate_agent(row, usage) if row else {}


def _hydrate_agent(row: dict[str, Any], usage: dict[str, Any] | None = None) -> dict[str, Any]:
    d = dict(row)
    d["capabilities"] = json.loads(d.pop("capabilities_json", "[]") or "[]")
    try:
        d["quota"] = json.loads(d.pop("quota_json", "{}") or "{}")
    except Exception:
        d["quota"] = {}
    d["schedule_enabled"] = bool(d.get("schedule_enabled"))
    raw_name = str(d.get("name") or d.get("id") or "")
    custom_name = str(d.get("custom_name") or "").strip()
    d["raw_name"] = raw_name
    d["custom_name"] = custom_name
    if custom_name:
        d["name"] = custom_name

    limit_5h = max(1, int(d.get("quota_limit_5h") or 6))
    limit_7d = max(1, int(d.get("quota_limit_weekly") or 35))
    d["quota_limit_5h"] = limit_5h
    d["quota_limit_weekly"] = limit_7d

    now_dt = datetime.now(timezone.utc)
    try:
        last_dt = datetime.fromisoformat(d["last_seen_at"])
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        age_sec = max(0, int((now_dt - last_dt).total_seconds()))
    except Exception:
        age_sec = 9999
    d["seconds_since_seen"] = age_sec
    kind_str = str(d.get("kind") or "")
    offline_after = 5400 if kind_str.endswith("_cloud") else 45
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
        umap = _get_agent_usage_map(conn)
    return [_hydrate_agent(r, umap.get(str(r["id"]))) for r in rows]


def get_agent(agent_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM agents WHERE id = ?", (agent_id,))
        usage = _get_agent_usage_map(conn, agent_id).get(agent_id) if row else None
    return _hydrate_agent(row, usage) if row else None


def update_agent_profile(
    agent_id: str,
    custom_name: str | None = None,
    quota_limit_5h: int | None = None,
    quota_limit_weekly: int | None = None,
    mark_exhausted: bool | None = None,
    reset_usage_5h: bool = False,
) -> dict[str, Any] | None:
    sets: list[str] = []
    vals: list[Any] = []
    if custom_name is not None:
        cleaned = custom_name.strip()
        sets.append("custom_name = ?")
        vals.append(cleaned if cleaned else None)
    if quota_limit_5h is not None:
        sets.append("quota_limit_5h = ?")
        vals.append(max(1, min(200, int(quota_limit_5h))))
    if quota_limit_weekly is not None:
        sets.append("quota_limit_weekly = ?")
        vals.append(max(1, min(1000, int(quota_limit_weekly))))
    if mark_exhausted is True:
        sets.append("quota_exhausted_until = ?")
        vals.append((datetime.now(timezone.utc) + timedelta(hours=5)).isoformat())
    elif mark_exhausted is False or reset_usage_5h:
        sets.append("quota_exhausted_until = ?")
        vals.append(None)

    with get_conn() as conn:
        existing = conn.fetchone("SELECT id FROM agents WHERE id = ?", (agent_id,))
        if not existing:
            return None
        if sets:
            vals.append(agent_id)
            conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE id = ?", vals)
        if reset_usage_5h:
            cutoff_5h = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
            conn.execute(
                "DELETE FROM agent_usage_events WHERE agent_id = ? AND created_at >= ?",
                (agent_id, cutoff_5h),
            )
        row = conn.fetchone("SELECT * FROM agents WHERE id = ?", (agent_id,))
        usage = _get_agent_usage_map(conn, agent_id).get(agent_id)
    return _hydrate_agent(row, usage) if row else None


def mark_agent_quota_exhausted(agent_id: str, hours: float = 5.0) -> None:
    if not (agent_id or "").strip():
        return
    until = (datetime.now(timezone.utc) + timedelta(hours=max(0.5, float(hours)))).isoformat()
    with get_conn() as conn:
        conn.execute("UPDATE agents SET quota_exhausted_until = ? WHERE id = ?", (until, agent_id.strip()))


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
        usage = _get_agent_usage_map(conn, agent_id).get(agent_id) if row else None
    return _hydrate_agent(row, usage) if row else None


def mark_agent_scheduled_today(agent_id: str, date_str: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE agents SET last_scheduled_date = ? WHERE id = ?", (date_str, agent_id))


def delete_agent(agent_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM agent_usage_events WHERE agent_id = ?", (agent_id,))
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


def claim_cloud_dispatch(worker_id: str = "cloud-agy", auto_pick_queued: bool = True) -> dict[str, Any] | None:
    """
    Atomically claim 1 PENDING one-shot cloud trigger OR (when auto_pick_queued=True)
    auto-claim an hourly run if there are more eligible QUEUED jobs than active cloud runs.
    Uses pg_advisory_xact_lock on PostgreSQL so N concurrent Cloud accounts at the exact
    same top-of-the-hour never double-claim a single queued video.
    """
    now = utc_now()
    stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()
    cmd_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    with get_conn(immediate=True) as conn:
        if conn.is_pg:
            conn.execute("SELECT pg_advisory_xact_lock(77202601)")

        # Reclaim expired leases / stale RUNNING cloud commands first (Liveness)
        conn.execute(
            """
            UPDATE jobs SET status = 'QUEUED', claimed_by = NULL, lease_until = NULL, updated_at = ?
            WHERE status IN ('CLAIMED', 'CODING', 'RENDERING', 'QA_REVIEW', 'UPLOADING_GDRIVE')
              AND ((lease_until IS NOT NULL AND lease_until < ?) OR (updated_at IS NOT NULL AND updated_at < ?))
            """,
            (now, now, stale_cutoff),
        )
        conn.execute(
            """
            UPDATE agent_commands
            SET status = 'TIMEOUT', finished_at = ?, result_msg = 'Auto-recovered before cloud claim'
            WHERE target_agent_id = 'cloud' AND status = 'RUNNING' AND started_at IS NOT NULL AND started_at < ?
            """,
            (now, cmd_cutoff),
        )

        # 1. Prefer explicit PENDING cloud/any trigger
        lock_sql = " FOR UPDATE SKIP LOCKED" if conn.is_pg else ""
        row = conn.fetchone(
            f"""
            SELECT * FROM agent_commands
            WHERE status = 'PENDING' AND target_agent_id IN ('cloud', 'any')
            ORDER BY CASE WHEN target_agent_id = 'cloud' THEN 0 ELSE 1 END, created_at ASC
            LIMIT 1{lock_sql}
            """
        )
        if row:
            conn.execute(
                "UPDATE agent_commands SET status = 'RUNNING', claimed_agent_id = ?, started_at = ? WHERE id = ?",
                (worker_id, now, row["id"]),
            )
            return conn.fetchone("SELECT * FROM agent_commands WHERE id = ?", (row["id"],))

        # 2. Autonomous hourly queue mode: only wake as many Cloud workers as queued jobs!
        if not auto_pick_queued:
            return None
        q_row = conn.fetchone(
            """
            SELECT COUNT(*) AS c FROM jobs
            WHERE source_mode = 'auto_code'
              AND status IN ('QUEUED', 'FAILED', 'QA_FAILED', 'REPAIRING')
            """
        )
        eligible_jobs = int(q_row["c"]) if q_row else 0
        if eligible_jobs <= 0:
            return None

        r_row = conn.fetchone(
            """
            SELECT COUNT(*) AS c FROM agent_commands
            WHERE target_agent_id = 'cloud' AND status = 'RUNNING'
            """
        )
        running_cloud = int(r_row["c"]) if r_row else 0
        if running_cloud >= eligible_jobs:
            return None

        cid = new_id("cmd")
        conn.execute(
            """
            INSERT INTO agent_commands(
                id, target_agent_id, claimed_agent_id, command,
                trigger_source, status, created_at, started_at
            ) VALUES (?, 'cloud', ?, 'run_batch', 'hourly_auto_queue', 'RUNNING', ?, ?)
            """,
            (cid, worker_id, now, now),
        )
        return conn.fetchone("SELECT * FROM agent_commands WHERE id = ?", (cid,))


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


def upsert_video_preview_blob(job_id: str, part_index: int, data_b64: str) -> str:
    """Persist lightweight mobile preview MP4 in PostgreSQL so Render Free disk wipes NEVER lose videos."""
    bid = f"vblob_{job_id}_p{int(part_index)}"
    now = utc_now()
    fname = f"part_{int(part_index)}.mp4"
    with get_conn() as conn:
        conn.execute("DELETE FROM media_blobs WHERE id = ?", (bid,))
        conn.execute(
            """
            INSERT INTO media_blobs(id, job_id, kind, filename, mime_type, data_b64, created_at)
            VALUES (?, ?, 'video_preview', ?, 'video/mp4', ?, ?)
            """,
            (bid, job_id, fname, data_b64, now),
        )
    return f"db://{bid}.mp4"


def prune_job_video_blobs(job_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM media_blobs WHERE job_id = ? AND kind = 'video_preview'", (job_id,))


# --- Persistent Cross-Version Feedback & claude-mem Style Memory ---

def append_job_feedback(
    job_id: str,
    feedback_text: str,
    requeue: bool = True,
) -> dict[str, Any] | None:
    """
    Append user feedback for the current rendered version (NEVER overwrites prior version feedback),
    record it in the global `feedback_entries` inbox for Memory consolidation, and optionally
    return the job back to QUEUED for the next render cycle.
    """
    txt = (feedback_text or "").strip()
    now = utc_now()
    with get_conn(immediate=True) as conn:
        lock = " FOR UPDATE" if conn.is_pg else ""
        row = conn.fetchone("SELECT * FROM jobs WHERE id = ?" + lock, (job_id,))
        if not row:
            return None
        try:
            history = json.loads(row.get("feedback_history_json") or "[]")
        except Exception:
            history = []
        # Migrate legacy single user_note into v1 history once if history is empty
        legacy_note = (row.get("user_note") or "").strip()
        if not history and legacy_note and not legacy_note.startswith("[v"):
            history.append({
                "id": new_id("fb"),
                "attempt": max(1, int(row.get("attempt") or 1)),
                "text": legacy_note,
                "created_at": row.get("updated_at") or now,
            })

        cur_ver = max(1, int(row.get("attempt") or 1))
        fb_id = new_id("fb")
        if txt:
            entry = {
                "id": fb_id,
                "attempt": cur_ver,
                "text": txt,
                "created_at": now,
            }
            history.append(entry)
            conn.execute(
                """
                INSERT INTO feedback_entries(id, job_id, job_title, attempt, feedback_text, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'NEW', ?)
                """,
                (fb_id, job_id, row.get("title") or "", cur_ver, txt, now),
            )

        digest_lines = [f"[v{e.get('attempt', 1)}] {e.get('text', '')}" for e in history if e.get("text")]
        combined_note = "\n".join(digest_lines)

        try:
            logs = json.loads(row.get("logs_json") or "[]")
        except Exception:
            logs = []
        logs.append({
            "ts": now,
            "stage": "FEEDBACK",
            "msg": f"Chưa đồng ý (v{cur_ver}) -> trả về hàng chờ: {txt or '(render lại với bộ Memory mới nhất)'}",
        })

        if requeue and row["source_mode"] == "muse_hook":
            if row["status"] != "PENDING_APPROVAL":
                raise ValueError("Video Muse không còn chờ duyệt.")
            part = conn.fetchone("SELECT * FROM video_parts WHERE job_id=?", (job_id,))
            if not part:
                raise ValueError("Thiếu video để tạo phiên bản mới.")
            versions = json.loads(row["muse_versions"] or "[]")
            versions.append({"version": cur_ver, "file_id": part["gdrive_file_id"],
                             "feedback": txt, "created_at": part["created_at"],
                             "qa": json.loads(row["qa_report_json"] or "{}").get("summary_vi")})
            conn.execute("DELETE FROM video_parts WHERE job_id=?", (job_id,))
            conn.execute("""UPDATE jobs SET attempt=?,muse_versions=?,qa_report_json=NULL,
                qa_sheet_path=NULL,qa_score=NULL,winner=NULL,total_duration=NULL,num_parts=0
                WHERE id=?""", (cur_ver + 1, json.dumps(versions, ensure_ascii=False), job_id))
        if requeue:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'QUEUED', claimed_by = NULL, lease_until = NULL,
                    error_message = NULL, qa_passed = NULL,
                    user_note = ?, feedback_history_json = ?, logs_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (combined_note, json.dumps(history, ensure_ascii=False), json.dumps(logs[-120:], ensure_ascii=False), now, job_id),
            )
        else:
            conn.execute(
                """
                UPDATE jobs
                SET user_note = ?, feedback_history_json = ?, logs_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (combined_note, json.dumps(history, ensure_ascii=False), json.dumps(logs[-120:], ensure_ascii=False), now, job_id),
            )
        updated = conn.fetchone("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return _hydrate_job(conn, updated) if updated else None


def list_feedback_entries(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if status:
            return conn.fetchall(
                "SELECT * FROM feedback_entries WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            )
        return conn.fetchall(
            "SELECT * FROM feedback_entries ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )


def mark_feedbacks_status(fb_ids: list[str], status: str = "CONSOLIDATED") -> None:
    if not fb_ids:
        return
    with get_conn() as conn:
        ph = ",".join("?" for _ in fb_ids)
        conn.execute(f"UPDATE feedback_entries SET status = ? WHERE id IN ({ph})", [status, *fb_ids])


def delete_feedback_entry(fb_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM feedback_entries WHERE id = ?", (fb_id,))


_TOPIC_TO_DEFAULT_SCOPE = {
    "VISUAL": "style",
    "AUDIO": "audio",
    "ENDING": "story",
    "PHYSICS": "style",
    "TEXT": "style",
    "GENERAL": "other",
}


def _normalize_memory_priority(priority: str | None) -> str:
    val = (priority or "should").strip().lower()
    return val if val in ("must", "should", "nice_to_have") else "should"


def _normalize_memory_scope(scope: str | None, topic: str = "GENERAL") -> str:
    val = (scope or "").strip().lower()
    if val in ("character", "setting", "style", "story", "audio", "other"):
        return val
    return _TOPIC_TO_DEFAULT_SCOPE.get((topic or "GENERAL").upper(), "other")


def _hydrate_memory_rule(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    try:
        d["source_feedback_ids"] = json.loads(d.pop("source_feedback_ids_json", "[]") or "[]")
    except Exception:
        d["source_feedback_ids"] = []
    d["active"] = bool(d.get("active", 1))
    d["conflict_flag"] = bool(d.get("conflict_flag", 0))
    d["priority"] = _normalize_memory_priority(d.get("priority"))
    d["scope"] = _normalize_memory_scope(d.get("scope"), d.get("topic") or "GENERAL")
    return d


def list_memory_rules(active_only: bool = False) -> list[dict[str, Any]]:
    with get_conn() as conn:
        q = "SELECT * FROM memory_rules"
        if active_only:
            q += " WHERE active = 1"
        q += " ORDER BY conflict_flag DESC, active DESC, evidence_count DESC, updated_at DESC"
        rows = conn.fetchall(q)
    return [_hydrate_memory_rule(r) for r in rows]


def create_memory_rule(
    topic: str,
    rule_text: str,
    rationale: str = "",
    evidence_count: int = 1,
    source_feedback_ids: list[str] | None = None,
    conflict_flag: bool = False,
    active: bool = True,
    polarity: str = "RULE",
    priority: str = "should",
    scope: str | None = None,
) -> dict[str, Any]:
    rid = new_id("mem")
    now = utc_now()
    pol = (polarity or "RULE").upper()
    if pol not in ("RULE", "DO", "DONT", "TUNE"):
        pol = "RULE"
    top = (topic or "GENERAL").upper()
    prio = _normalize_memory_priority(priority)
    scp = _normalize_memory_scope(scope, top)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO memory_rules(
                id, polarity, topic, priority, scope, rule_text, rationale, evidence_count,
                source_feedback_ids_json, conflict_flag, active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rid,
                pol,
                top,
                prio,
                scp,
                rule_text.strip(),
                rationale.strip(),
                max(1, int(evidence_count)),
                json.dumps(source_feedback_ids or [], ensure_ascii=False),
                1 if conflict_flag else 0,
                1 if active else 0,
                now,
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM memory_rules WHERE id = ?", (rid,))
    return _hydrate_memory_rule(row) if row else {}


def update_memory_rule(rule_id: str, **fields: Any) -> dict[str, Any] | None:
    if not fields:
        return None
    sets: list[str] = []
    vals: list[Any] = []
    for k, v in fields.items():
        if k == "source_feedback_ids":
            sets.append("source_feedback_ids_json = ?")
            vals.append(json.dumps(v or [], ensure_ascii=False))
        elif k in ("active", "conflict_flag"):
            sets.append(f"{k} = ?")
            vals.append(1 if v else 0)
        elif k in ("polarity", "topic"):
            sets.append(f"{k} = ?")
            vals.append(str(v).upper())
        elif k == "priority":
            sets.append("priority = ?")
            vals.append(_normalize_memory_priority(str(v)))
        elif k == "scope":
            sets.append("scope = ?")
            vals.append(_normalize_memory_scope(str(v)))
        elif k in ("rule_text", "rationale", "evidence_count"):
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return None
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(rule_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE memory_rules SET {', '.join(sets)} WHERE id = ?", vals)
        row = conn.fetchone("SELECT * FROM memory_rules WHERE id = ?", (rule_id,))
    return _hydrate_memory_rule(row) if row else None


def delete_memory_rule(rule_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM memory_rules WHERE id = ?", (rule_id,))


def get_active_memory_digest() -> dict[str, Any]:
    rules = list_memory_rules(active_only=True)
    return {
        "rules": [
            {
                "id": r["id"],
                "topic": r["topic"],
                "priority": r["priority"],
                "scope": r["scope"],
                "rule_text": r["rule_text"],
                "evidence_count": r["evidence_count"],
            }
            for r in rules
        ],
    }


# --- Personal AI Coding Accounts & 9Router Quota Tracker ---

def _hydrate_ai_coding_account(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    raw_q = out.pop("quotas_json", "[]") or "[]"
    try:
        parsed = json.loads(raw_q)
        out["quotas"] = parsed if isinstance(parsed, list) else []
    except Exception:
        out["quotas"] = []
    try:
        out["cost_amount"] = float(out.get("cost_amount") or 0)
    except Exception:
        out["cost_amount"] = 0.0
    out["cost_currency"] = (out.get("cost_currency") or "USD").upper()
    out["billing_cycle"] = (out.get("billing_cycle") or "monthly").lower()
    out["provider"] = (out.get("provider") or "other").lower()
    out["source"] = (out.get("source") or "manual").lower()
    out["status"] = (out.get("status") or "active").lower()
    return out


def list_ai_coding_accounts() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.fetchall(
            "SELECT * FROM ai_coding_accounts ORDER BY provider ASC, label ASC, created_at ASC"
        )
    return [_hydrate_ai_coding_account(r) for r in rows]


def get_ai_coding_account(account_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM ai_coding_accounts WHERE id = ?", (account_id,))
    return _hydrate_ai_coding_account(row) if row else None


def create_ai_coding_account(
    *,
    provider: str,
    label: str,
    source: str = "manual",
    external_id: str | None = None,
    email: str = "",
    plan_name: str = "",
    renewal_date: str = "",
    billing_cycle: str = "monthly",
    cost_amount: float = 0.0,
    cost_currency: str = "USD",
    status: str = "active",
    quotas: list[dict[str, Any]] | None = None,
    usage_message: str = "",
    notes: str = "",
    last_synced_at: str | None = None,
) -> dict[str, Any]:
    aid = new_id("aiacc")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO ai_coding_accounts(
                id, source, external_id, provider, label, email, plan_name,
                renewal_date, billing_cycle, cost_amount, cost_currency,
                status, quotas_json, usage_message, notes, last_synced_at,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                aid,
                (source or "manual").strip().lower(),
                (external_id or "").strip() or None,
                (provider or "other").strip().lower(),
                (label or "Tài khoản AI").strip(),
                (email or "").strip(),
                (plan_name or "").strip(),
                (renewal_date or "").strip(),
                (billing_cycle or "monthly").strip().lower(),
                float(cost_amount or 0),
                (cost_currency or "USD").strip().upper(),
                (status or "active").strip().lower(),
                json.dumps(quotas or [], ensure_ascii=False),
                (usage_message or "").strip(),
                (notes or "").strip(),
                last_synced_at,
                now,
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM ai_coding_accounts WHERE id = ?", (aid,))
    return _hydrate_ai_coding_account(row) if row else {}


def upsert_synced_ai_coding_account(
    *,
    source: str,
    external_id: str,
    provider: str,
    label: str,
    email: str = "",
    plan_name: str = "",
    status: str = "active",
    quotas: list[dict[str, Any]] | None = None,
    usage_message: str = "",
    synced_at: str | None = None,
) -> dict[str, Any]:
    """
    Upsert a synced account (e.g. from 9Router) while preserving user-managed
    metadata such as renewal_date, billing_cycle, cost_amount, cost_currency,
    and notes.
    """
    src = (source or "9router").strip().lower()
    ext = (external_id or "").strip()
    now = synced_at or utc_now()
    with get_conn() as conn:
        existing = conn.fetchone(
            "SELECT * FROM ai_coding_accounts WHERE source = ? AND external_id = ?",
            (src, ext),
        )
        if not existing:
            aid = new_id("aiacc")
            conn.execute(
                """
                INSERT INTO ai_coding_accounts(
                    id, source, external_id, provider, label, email, plan_name,
                    renewal_date, billing_cycle, cost_amount, cost_currency,
                    status, quotas_json, usage_message, notes, last_synced_at,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, '', 'monthly', 0, 'USD', ?, ?, ?, '', ?, ?, ?)
                """,
                (
                    aid,
                    src,
                    ext,
                    (provider or "other").strip().lower(),
                    (label or ext or "Tài khoản AI").strip(),
                    (email or "").strip(),
                    (plan_name or "").strip(),
                    (status or "active").strip().lower(),
                    json.dumps(quotas or [], ensure_ascii=False),
                    (usage_message or "").strip(),
                    now,
                    now,
                    now,
                ),
            )
            row = conn.fetchone("SELECT * FROM ai_coding_accounts WHERE id = ?", (aid,))
            return _hydrate_ai_coding_account(row) if row else {}

        # Preserve user-edited plan if 9Router didn't return a concrete plan name
        next_plan = (plan_name or "").strip() or (existing.get("plan_name") or "")
        next_email = (email or "").strip() or (existing.get("email") or "")
        next_label = (existing.get("label") or "").strip() or (label or ext or "Tài khoản AI").strip()
        conn.execute(
            """
            UPDATE ai_coding_accounts
            SET provider = ?,
                label = ?,
                email = ?,
                plan_name = ?,
                status = ?,
                quotas_json = ?,
                usage_message = ?,
                last_synced_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                (provider or existing.get("provider") or "other").strip().lower(),
                next_label,
                next_email,
                next_plan,
                (status or "active").strip().lower(),
                json.dumps(quotas or [], ensure_ascii=False),
                (usage_message or "").strip(),
                now,
                now,
                existing["id"],
            ),
        )
        row = conn.fetchone("SELECT * FROM ai_coding_accounts WHERE id = ?", (existing["id"],))
    return _hydrate_ai_coding_account(row) if row else {}


def update_ai_coding_account(account_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    if not patch:
        return get_ai_coding_account(account_id)
    sets: list[str] = []
    vals: list[Any] = []
    str_fields = ("provider", "label", "email", "plan_name", "renewal_date", "billing_cycle", "cost_currency", "status", "usage_message", "notes")
    for k in str_fields:
        if k in patch and patch[k] is not None:
            v = str(patch[k]).strip()
            if k in ("provider", "billing_cycle", "status"):
                v = v.lower()
            elif k == "cost_currency":
                v = v.upper() or "USD"
            sets.append(f"{k} = ?")
            vals.append(v)
    if "cost_amount" in patch and patch["cost_amount"] is not None:
        try:
            sets.append("cost_amount = ?")
            vals.append(max(0.0, float(patch["cost_amount"])))
        except Exception:
            pass
    if "quotas" in patch and isinstance(patch["quotas"], list):
        sets.append("quotas_json = ?")
        vals.append(json.dumps(patch["quotas"], ensure_ascii=False))
        sets.append("last_synced_at = ?")
        vals.append(utc_now())
    if not sets:
        return get_ai_coding_account(account_id)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(account_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE ai_coding_accounts SET {', '.join(sets)} WHERE id = ?", vals)
        row = conn.fetchone("SELECT * FROM ai_coding_accounts WHERE id = ?", (account_id,))
    return _hydrate_ai_coding_account(row) if row else None


def advance_ai_coding_account_renewal(account_id: str) -> dict[str, Any] | None:
    acc = get_ai_coding_account(account_id)
    if not acc:
        return None
    cycle = (acc.get("billing_cycle") or "monthly").lower()
    raw_date = (acc.get("renewal_date") or "").strip()
    try:
        base = date.fromisoformat(raw_date) if raw_date else date.today()
    except ValueError:
        base = date.today()

    if cycle == "yearly":
        next_year = base.year + 1
        last_day = calendar.monthrange(next_year, base.month)[1]
        next_date = date(next_year, base.month, min(base.day, last_day))
    elif cycle == "quarterly":
        total_m = base.month - 1 + 3
        next_year = base.year + total_m // 12
        next_month = total_m % 12 + 1
        last_day = calendar.monthrange(next_year, next_month)[1]
        next_date = date(next_year, next_month, min(base.day, last_day))
    else:
        total_m = base.month - 1 + 1
        next_year = base.year + total_m // 12
        next_month = total_m % 12 + 1
        last_day = calendar.monthrange(next_year, next_month)[1]
        next_date = date(next_year, next_month, min(base.day, last_day))

    return update_ai_coding_account(account_id, {"renewal_date": next_date.isoformat()})


def delete_ai_coding_account(account_id: str) -> bool:
    with get_conn() as conn:
        existing = conn.fetchone("SELECT id FROM ai_coding_accounts WHERE id = ?", (account_id,))
        if not existing:
            return False
        conn.execute("DELETE FROM ai_coding_accounts WHERE id = ?", (account_id,))
    return True


# --- Publications, Time-Series Analytics Snapshots & Experiment Plans (P2) ---

def _hydrate_publication(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["disclosure_enabled"] = bool(d.get("disclosure_enabled", 0))
    try:
        d["disclosure"] = json.loads(d.pop("disclosure_json", "{}") or "{}")
    except Exception:
        d["disclosure"] = {}
    return d


def create_publication(
    *,
    job_id: str,
    platform: str,
    account_id: str | None = None,
    publish_task_id: str | None = None,
    post_id: str | None = None,
    post_url: str | None = None,
    published_at: str | None = None,
    caption: str = "",
    disclosure_enabled: bool = False,
    disclosure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pid = new_id("post")
    now = utc_now()
    pub_at = (published_at or "").strip() or now
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO publications(
                id, job_id, publish_task_id, platform, account_id, post_id, post_url,
                published_at, caption, disclosure_enabled, disclosure_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pid,
                job_id,
                publish_task_id,
                platform.strip(),
                account_id,
                (post_id or "").strip() or None,
                (post_url or "").strip() or None,
                pub_at,
                caption or "",
                1 if disclosure_enabled else 0,
                json.dumps(disclosure or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM publications WHERE id = ?", (pid,))
    return _hydrate_publication(row) if row else {}


def list_publications(
    job_id: str | None = None,
    platform: str | None = None,
    account_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    vals: list[Any] = []
    if job_id:
        clauses.append("job_id = ?")
        vals.append(job_id)
    if platform:
        clauses.append("platform = ?")
        vals.append(platform)
    if account_id:
        clauses.append("account_id = ?")
        vals.append(account_id)
    q = "SELECT * FROM publications"
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY published_at DESC, created_at DESC"
    with get_conn() as conn:
        rows = conn.fetchall(q, vals)
    return [_hydrate_publication(r) for r in rows]


def get_publication(publication_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM publications WHERE id = ?", (publication_id,))
    return _hydrate_publication(row) if row else None


def _hydrate_analytics_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    try:
        d["traffic_source"] = json.loads(d.pop("traffic_source_json", "{}") or "{}")
    except Exception:
        d["traffic_source"] = {}
    try:
        d["retention_curve"] = json.loads(d.pop("retention_curve_json", "[]") or "[]")
    except Exception:
        d["retention_curve"] = []
    try:
        d["raw_metrics"] = json.loads(d.pop("raw_metrics_json", "{}") or "{}")
    except Exception:
        d["raw_metrics"] = {}
    return d


def create_analytics_snapshot(
    *,
    job_id: str,
    publication_id: str | None = None,
    platform: str = "",
    account_id: str | None = None,
    window_label: str = "custom",
    captured_at: str | None = None,
    views: int = 0,
    unique_viewers: int | None = None,
    avg_view_duration_sec: float | None = None,
    completion_rate: float | None = None,
    likes: int = 0,
    comments: int = 0,
    shares: int = 0,
    saves: int = 0,
    follows: int = 0,
    traffic_source: dict[str, Any] | None = None,
    retention_curve: list[dict[str, Any]] | None = None,
    biggest_drop_second: float | None = None,
    biggest_drop_beat: str | None = None,
    biggest_drop_delta: float | None = None,
    raw_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sid = new_id("anl")
    now = utc_now()
    cap = (captured_at or "").strip() or now
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO analytics_snapshots(
                id, job_id, publication_id, platform, account_id, window_label, captured_at,
                views, unique_viewers, avg_view_duration_sec, completion_rate,
                likes, comments, shares, saves, follows,
                traffic_source_json, retention_curve_json,
                biggest_drop_second, biggest_drop_beat, biggest_drop_delta,
                raw_metrics_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                job_id,
                publication_id,
                (platform or "").strip(),
                account_id,
                (window_label or "custom").strip().lower(),
                cap,
                max(0, int(views or 0)),
                int(unique_viewers) if unique_viewers is not None else None,
                float(avg_view_duration_sec) if avg_view_duration_sec is not None else None,
                float(completion_rate) if completion_rate is not None else None,
                max(0, int(likes or 0)),
                max(0, int(comments or 0)),
                max(0, int(shares or 0)),
                max(0, int(saves or 0)),
                max(0, int(follows or 0)),
                json.dumps(traffic_source or {}, ensure_ascii=False),
                json.dumps(retention_curve or [], ensure_ascii=False),
                float(biggest_drop_second) if biggest_drop_second is not None else None,
                biggest_drop_beat,
                float(biggest_drop_delta) if biggest_drop_delta is not None else None,
                json.dumps(raw_metrics or {}, ensure_ascii=False),
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM analytics_snapshots WHERE id = ?", (sid,))
    return _hydrate_analytics_snapshot(row) if row else {}


def list_analytics_snapshots(
    *,
    job_id: str | None = None,
    publication_id: str | None = None,
    window_label: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    vals: list[Any] = []
    if job_id:
        clauses.append("job_id = ?")
        vals.append(job_id)
    if publication_id:
        clauses.append("publication_id = ?")
        vals.append(publication_id)
    if window_label:
        clauses.append("window_label = ?")
        vals.append(window_label.strip().lower())
    q = "SELECT * FROM analytics_snapshots"
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY captured_at ASC, created_at ASC"
    with get_conn() as conn:
        rows = conn.fetchall(q, vals)
    return [_hydrate_analytics_snapshot(r) for r in rows]


def list_benchmark_snapshots(
    *,
    account_id: str | None = None,
    platform: str | None = None,
    creative_format: str | None = None,
    window_label: str | None = None,
    exclude_job_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return latest snapshot per job matching channel/platform/format for median benchmarking."""
    clauses: list[str] = []
    vals: list[Any] = []
    if account_id:
        clauses.append("a.account_id = ?")
        vals.append(account_id)
    if platform:
        clauses.append("a.platform = ?")
        vals.append(platform)
    if creative_format:
        clauses.append("j.creative_format = ?")
        vals.append(creative_format)
    if window_label:
        clauses.append("a.window_label = ?")
        vals.append(window_label.strip().lower())
    if exclude_job_id:
        clauses.append("a.job_id != ?")
        vals.append(exclude_job_id)
    q = "SELECT a.* FROM analytics_snapshots a JOIN jobs j ON j.id = a.job_id"
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY a.captured_at ASC, a.created_at ASC"
    with get_conn() as conn:
        rows = conn.fetchall(q, vals)
    # Keep latest snapshot per job so a single job with 3 snapshots doesn't skew median 3x
    by_job: dict[str, dict[str, Any]] = {}
    for r in rows:
        by_job[r["job_id"]] = _hydrate_analytics_snapshot(r)
    return list(by_job.values())


def _hydrate_experiment_plan(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    try:
        d["config"] = json.loads(d.pop("config_json", "{}") or "{}")
    except Exception:
        d["config"] = {}
    return d


def create_experiment_plan(
    *,
    name: str,
    batch_id: str | None = None,
    account_id: str | None = None,
    platform: str = "multi",
    evaluation_window_hours: int = 72,
    config: dict[str, Any] | None = None,
    status: str = "PLANNED",
) -> dict[str, Any]:
    pid = new_id("exp")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO experiment_plans(
                id, name, batch_id, account_id, platform, status,
                evaluation_window_hours, config_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pid,
                name.strip(),
                batch_id,
                account_id,
                (platform or "multi").strip(),
                status,
                max(1, int(evaluation_window_hours or 72)),
                json.dumps(config or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.fetchone("SELECT * FROM experiment_plans WHERE id = ?", (pid,))
    return _hydrate_experiment_plan(row) if row else {}


def list_experiment_plans() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.fetchall("SELECT * FROM experiment_plans ORDER BY created_at DESC")
    return [_hydrate_experiment_plan(r) for r in rows]


def get_experiment_plan(plan_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.fetchone("SELECT * FROM experiment_plans WHERE id = ?", (plan_id,))
    return _hydrate_experiment_plan(row) if row else None


def update_experiment_plan(plan_id: str, **fields: Any) -> dict[str, Any] | None:
    if not fields:
        return get_experiment_plan(plan_id)
    sets: list[str] = []
    vals: list[Any] = []
    if "config" in fields:
        sets.append("config_json = ?")
        vals.append(json.dumps(fields.pop("config") or {}, ensure_ascii=False))
    for k in ("name", "batch_id", "account_id", "platform", "status", "evaluation_window_hours"):
        if k in fields and fields[k] is not None:
            sets.append(f"{k} = ?")
            vals.append(fields[k])
    if not sets:
        return get_experiment_plan(plan_id)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(plan_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE experiment_plans SET {', '.join(sets)} WHERE id = ?", vals)
        row = conn.fetchone("SELECT * FROM experiment_plans WHERE id = ?", (plan_id,))
    return _hydrate_experiment_plan(row) if row else None


def list_jobs_by_experiment(experiment_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.fetchall(
            "SELECT * FROM jobs WHERE experiment_id = ? ORDER BY created_at ASC",
            (experiment_id,),
        )
        return [_hydrate_job(conn, r) for r in rows]


