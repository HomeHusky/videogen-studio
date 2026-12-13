"""Muse cloud connector. One active claim per studio, with a bounded recovery lease."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app import auth, db, pipeline
from app.config import PUBLIC_APP_URL

PREFIX = "/api/muse"
CONNECTOR_PATHS = tuple(PREFIX + path for path in ("/has-jobs", "/jobs/claim", "/jobs/result", "/reference"))
router = APIRouter(prefix=PREFIX)
LEASE_SECONDS = 3600
MAX_CLIPS = 6
READY = """source_mode='muse_hook' AND
    (status='QUEUED' OR (status='MUSE_RENDERING' AND lease_until <= ?))"""
_poll_lock = Lock()
_last_poll = 0.0


class Claim(BaseModel):
    batch_id: str = Field(min_length=1, max_length=128)
    limit: int = MAX_CLIPS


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


def duration(seconds: int) -> int:
    if not 10 <= seconds <= 60:
        raise HTTPException(422, "Muse hỗ trợ video từ 10 đến 60 giây.")
    return seconds


def _dispatch_id(head):
    # Stable across polls, changes on partial completion, requeue or lease recovery.
    stamp = f"{head['id']}:{head['updated_at']}"
    return head["batch_id"] + "-" + hashlib.sha256(stamp.encode()).hexdigest()[:20]


def _next_jobs(conn, now, batch, budget, lock=False):
    suffix = " FOR UPDATE" if lock and conn.is_pg else ""
    content = ",title,brief,image_paths_json" if lock else ""
    rows = conn.fetchall(f"""SELECT id,batch_id,updated_at,max_part_sec{content} FROM jobs WHERE {READY}
        AND batch_id=? ORDER BY created_at,id LIMIT ?{suffix}""", (now, batch, MAX_CLIPS))
    selected = []
    for row in rows:
        cost = (row["max_part_sec"] + 9) // 10
        if cost > budget:
            break
        selected.append(row)
        budget -= cost
    return selected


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
        head = conn.fetchone(f"SELECT batch_id FROM jobs WHERE {READY} ORDER BY created_at,id LIMIT 1", (now,))
        rows = _next_jobs(conn, now, head["batch_id"], MAX_CLIPS) if head else []
        if not rows:
            return {"has_jobs": False}
        return {"has_jobs": True, "batch_id": _dispatch_id(rows[0]), "count": len(rows)}


def _signature(token, job_id, index, path):
    return hmac.new(token.encode(), f"reference:{job_id}:{index}:{path}".encode(), hashlib.sha256).hexdigest()


@router.get("/reference")
def reference(request: Request, job_id: str, index: int, sig: str):
    # Uvicorn logs the request scope when sending the response.
    request.scope["query_string"] = b""
    with db.get_conn() as conn:
        row = conn.fetchone("""SELECT claimed_by,image_paths_json FROM jobs WHERE id=?
            AND source_mode='muse_hook' AND status='MUSE_RENDERING' AND lease_until>?""",
            (job_id, db.utc_now()))
    paths = json.loads(row["image_paths_json"]) if row else []
    if not 0 <= index < len(paths) or not row["claimed_by"]:
        raise HTTPException(404, "Reference unavailable")
    path = paths[index]
    expected = _signature(row["claimed_by"], job_id, index, path)
    if not hmac.compare_digest(expected.encode(), sig.encode()) or not path.startswith("db://"):
        raise HTTPException(404, "Reference unavailable")
    blob = db.get_media_blob(path[5:].split(".", 1)[0])
    if not blob or blob["mime_type"] != "image/jpeg" or blob["kind"] != "ref_image":
        raise HTTPException(404, "Reference unavailable")
    return Response(base64.b64decode(blob["data_b64"]), media_type="image/jpeg",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def _claim_item(row, token):
    jid = row["id"]
    seconds = row["max_part_sec"]
    prompt = f"{row['title']}\n{row['brief']}\nexactly 9:16 aspect ratio, vertical 720x1280"
    item = {"job_id": jid, "prompt": prompt, "aspect_ratio": "9:16",
            "duration_seconds": seconds, "drive_filename": jid + ".mp4"}
    urls = [
        f"{PUBLIC_APP_URL.rstrip('/')}{PREFIX}/reference?job_id={jid}&index={i}&sig={_signature(token, jid, i, path)}"
        for i, path in enumerate(json.loads(row["image_paths_json"]))
    ]
    if urls:
        item["reference_image_url" if len(urls) == 1 else "reference_image_urls"] = urls[0] if len(urls) == 1 else urls
    scenes = re.split(r"\n\s*\n", row["brief"].strip())
    if len(scenes) > 1 and len(scenes) == (seconds + 9) // 10:
        item["segments"] = [{"index": i + 1, "prompt": scene.strip(),
                             "duration_seconds": min(10, seconds - i * 10)}
                            for i, scene in enumerate(scenes)]
    return item


@router.post("/jobs/claim")
def claim(req: Claim, x_api_key: str = Header("")):
    with db.get_conn(immediate=True) as conn:
        config = _authenticate(conn, x_api_key)
        now = db.utc_now()
        batch = req.batch_id.rsplit("-", 1)[0]
        if not conn.fetchone("SELECT id FROM batches WHERE id=?", (batch,)):
            raise HTTPException(404, "Unknown batch")
        empty = {"batch_id": req.batch_id, "claim_id": None, "jobs": []}
        if config["paused"] or _busy(conn, now):
            return empty
        budget = max(1, min(req.limit, MAX_CLIPS))
        rows = _next_jobs(conn, now, batch, budget, lock=True)
        if not rows or req.batch_id != _dispatch_id(rows[0]):
            return empty
        token = secrets.token_urlsafe(24)
        expires = db.utc_plus_seconds(LEASE_SECONDS)
        jobs = []
        for row in rows:
            conn.execute("""UPDATE jobs SET status='MUSE_RENDERING', claimed_by=?, lease_until=?,
                updated_at=?, error_message=NULL, muse_receipt=NULL, muse_dispatch=? WHERE id=?""",
                (token, expires, now, req.batch_id, row["id"]))
            jobs.append(_claim_item(row, token))
        conn.execute("UPDATE batches SET status='RUNNING', finished_at=NULL WHERE id=?", (batch,))
    return {"batch_id": req.batch_id, "claim_id": token, "expires_at": expires, "jobs": jobs}


@router.post("/jobs/result")
def result(req: Result, x_api_key: str = Header("")):
    with db.get_conn(immediate=True) as conn:
        _authenticate(conn, x_api_key)
        lock = " FOR UPDATE" if conn.is_pg else ""
        row = conn.fetchone("""SELECT status,claimed_by,lease_until,muse_receipt,muse_dispatch,batch_id,max_part_sec FROM jobs
            WHERE source_mode='muse_hook' AND id=?""" + lock, (req.job_id,))
        if not row:
            raise HTTPException(404, "Unknown Muse job")
        if (row["muse_dispatch"] or row["batch_id"]) != req.batch_id:
            raise HTTPException(409, "Inactive dispatch")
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
                VALUES (?,?,1,1,'',?,1,?,?,?)""",
                (db.new_id("part"), req.job_id, row["max_part_sec"], req.drive_file_id, link, now))
            status, error = "PENDING_APPROVAL", None
        elif req.status == "QUOTA_EXCEEDED":
            conn.execute("UPDATE muse_connector SET paused=1 WHERE id=1")
            conn.execute("""UPDATE jobs SET status='QUEUED', claimed_by=NULL, lease_until=NULL,
                updated_at=? WHERE source_mode='muse_hook' AND claimed_by=? AND status='MUSE_RENDERING'""",
                (now, req.claim_id))
            status = "QUEUED"
        conn.execute("""UPDATE jobs SET status=?,error_message=?,claimed_by=NULL,lease_until=NULL,
            updated_at=?,muse_receipt=? WHERE id=?""", (status, error, now, receipt, req.job_id))
    pipeline._refresh_batch_status(row["batch_id"])
    return {"ok": True}
