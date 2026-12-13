"""Muse cloud connector. One active claim per studio, with a bounded recovery lease."""
import hashlib
import secrets
import time
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app import auth, db, pipeline

PREFIX = "/api/muse"
CONNECTOR_PATHS = tuple(PREFIX + path for path in ("/has-jobs", "/jobs/claim", "/jobs/result"))
router = APIRouter(prefix=PREFIX)
LEASE_SECONDS = 3600
MAX_CLIPS = 6
READY = """source_mode='muse_hook' AND
    (status='QUEUED' OR (status='MUSE_RENDERING' AND lease_until <= ?))"""
_poll_lock = Lock()
_last_poll = 0.0


class Claim(BaseModel):
    batch_id: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=MAX_CLIPS, ge=1, le=MAX_CLIPS)


class Result(BaseModel):
    batch_id: str
    job_id: str
    claim_id: str
    status: Literal["DONE", "FAILED", "QUOTA_EXCEEDED"]
    drive_file_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{10,200}$")
    drive_link: str | None = None
    error: str | None = Field(None, max_length=1000)


def _config(conn, lock=False):
    suffix = " FOR UPDATE" if lock and conn.is_pg else ""
    return conn.fetchone("SELECT * FROM muse_connector WHERE id=1" + suffix)


def _authenticate(conn, key):
    config = _config(conn, lock=True)
    if not key or not secrets.compare_digest(config["key_hash"], hashlib.sha256(key.encode()).hexdigest()):
        raise HTTPException(401, "Invalid Muse key")
    return config


@router.post("/manage/{action}")
def manage(action: Literal["rotate", "resume", "pause"], request: Request, response: Response):
    identity = auth.get_request_identity(request)
    if not identity or identity["kind"] != "cookie" or not identity["sub"].startswith("user:") or request.headers.get("x-muse-admin") != "1":
        raise HTTPException(403, "Sign in to manage Muse")
    response.headers["Cache-Control"] = "no-store"
    with db.get_conn(immediate=True) as conn:
        if action == "rotate":
            key = secrets.token_urlsafe(32)
            conn.execute("UPDATE muse_connector SET key_hash=? WHERE id=1",
                         (hashlib.sha256(key.encode()).hexdigest(),))
            return {"key": key}
        conn.execute("UPDATE muse_connector SET paused=? WHERE id=1", (int(action == "pause"),))
    return {"ok": True}


def _busy(conn, now):
    return conn.fetchone("""SELECT id FROM jobs WHERE source_mode='muse_hook'
        AND status='MUSE_RENDERING' AND lease_until > ? LIMIT 1""", (now,))


@router.get("/has-jobs")
def has_jobs(response: Response):
    global _last_poll
    response.headers["Cache-Control"] = "no-store"
    # Bound public DB reads per process. The connector normally polls once per minute.
    with _poll_lock:
        tick = time.monotonic()
        if tick - _last_poll < 0.2:
            raise HTTPException(429, "Poll later", headers={"Retry-After": "1"})
        _last_poll = tick
    with db.get_conn() as conn:
        config = _config(conn)
        now = db.utc_now()
        if config["paused"] or not config["key_hash"] or _busy(conn, now):
            return {"has_jobs": False}
        row = conn.fetchone(f"""SELECT batch_id, COUNT(*) AS n FROM jobs WHERE {READY}
            GROUP BY batch_id ORDER BY MIN(created_at), batch_id LIMIT 1""", (now,))
        if not row:
            return {"has_jobs": False}
        return {"has_jobs": True, "batch_id": row["batch_id"], "count": min(MAX_CLIPS, row["n"])}


@router.post("/jobs/claim")
def claim(req: Claim, x_api_key: str = Header("")):
    with db.get_conn(immediate=True) as conn:
        config = _authenticate(conn, x_api_key)
        now = db.utc_now()
        if config["paused"] or _busy(conn, now):
            raise HTTPException(409, "Queue paused or busy")
        lock = " FOR UPDATE" if conn.is_pg else ""
        rows = conn.fetchall(f"""SELECT id,title,brief FROM jobs WHERE {READY}
            AND batch_id=? ORDER BY created_at,id LIMIT ?{lock}""", (now, req.batch_id, req.limit))
        if not rows:
            raise HTTPException(409, "No available jobs")
        token = secrets.token_urlsafe(24)
        expires = db.utc_plus_seconds(LEASE_SECONDS)
        jobs = []
        for row in rows:
            conn.execute("""UPDATE jobs SET status='MUSE_RENDERING', claimed_by=?, lease_until=?,
                updated_at=?, error_message=NULL, muse_receipt=NULL WHERE id=?""",
                (token, expires, now, row["id"]))
            jobs.append({"job_id": row["id"], "prompt": row["title"] + "\n" + row["brief"],
                         "aspect_ratio": "9:16", "duration_seconds": 10,
                         "drive_filename": row["id"] + ".mp4"})
        conn.execute("UPDATE batches SET status='RUNNING', finished_at=NULL WHERE id=?", (req.batch_id,))
    return {"batch_id": req.batch_id, "claim_id": token, "expires_at": expires, "jobs": jobs}


@router.post("/jobs/result")
def result(req: Result, x_api_key: str = Header("")):
    with db.get_conn(immediate=True) as conn:
        _authenticate(conn, x_api_key)
        lock = " FOR UPDATE" if conn.is_pg else ""
        row = conn.fetchone("""SELECT status,claimed_by,lease_until,muse_receipt FROM jobs
            WHERE source_mode='muse_hook' AND id=? AND batch_id=?""" + lock, (req.job_id, req.batch_id))
        if not row:
            raise HTTPException(404, "Unknown Muse job")
        receipt = hashlib.sha256(req.model_dump_json().encode()).hexdigest()
        if row["muse_receipt"] == receipt:
            return {"ok": True, "duplicate": True}
        now = db.utc_now()
        if (row["status"] != "MUSE_RENDERING" or row["claimed_by"] != req.claim_id
                or row["lease_until"] <= now):
            raise HTTPException(409, "Inactive claim")
        status = "FAILED"
        error = req.error or req.status
        if req.status == "DONE":
            if not req.drive_file_id:
                raise HTTPException(422, "Missing Drive file ID")
            # Never store arbitrary links supplied by a connector.
            link = f"https://drive.google.com/file/d/{req.drive_file_id}/view"
            conn.execute("""INSERT INTO video_parts(id,job_id,part_index,total_parts,file_path,
                duration,is_final,gdrive_file_id,gdrive_web_link,created_at)
                VALUES (?,?,1,1,'',10,1,?,?,?)""",
                (db.new_id("part"), req.job_id, req.drive_file_id, link, now))
            status, error = "PENDING_APPROVAL", None
        elif req.status == "QUOTA_EXCEEDED":
            conn.execute("UPDATE muse_connector SET paused=1 WHERE id=1")
            conn.execute("""UPDATE jobs SET status='QUEUED', claimed_by=NULL, lease_until=NULL,
                updated_at=? WHERE source_mode='muse_hook' AND claimed_by=? AND status='MUSE_RENDERING'""",
                (now, req.claim_id))
            status = "QUEUED"
        conn.execute("""UPDATE jobs SET status=?,error_message=?,claimed_by=NULL,lease_until=NULL,
            updated_at=?,muse_receipt=? WHERE id=?""", (status, error, now, receipt, req.job_id))
    pipeline._refresh_batch_status(req.batch_id)
    return {"ok": True}
