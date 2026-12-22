"""Muse cloud connector. One active claim per studio, with a bounded recovery lease."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Literal

from fastapi import BackgroundTasks, APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app import auth, creative, db, pipeline, muse_qa
from app.memory import detect_active_rule_conflicts, evaluate_memory_audit
from app.integrations import muse_drive
from app.integrations.publisher import build_channel_metadata, next_golden_slot, slot_bucket_vn
from app.config import PUBLIC_APP_URL

PREFIX = "/api/muse"
CONNECTOR_PATHS = (PREFIX, PREFIX + "/") + tuple(PREFIX + path for path in ("/has-jobs", "/jobs/claim", "/jobs/result", "/reference"))
_STATUS_PATH = re.compile(rf"^{re.escape(PREFIX)}/jobs/[^/]+/status$")
router = APIRouter(prefix=PREFIX)

CAPABILITIES = {
    "creative_report": True,
    "duration_range": True,
    "regeneration_budget": True,
    "creative_freedom": True,
    "flexible_beats": True,
}


def is_connector_path(path: str) -> bool:
    return path in CONNECTOR_PATHS or bool(_STATUS_PATH.match(path))
LEASE_SECONDS = 3600
REISSUE_SECONDS = 3600
QUOTA_COOLDOWN_SECONDS = 6 * 3600
AUTO_RETRY_DELAY_SECONDS = 600
MAX_AUTO_RETRIES = 2
MAX_CLIPS = 6
READY = """source_mode='muse_hook' AND
    (status='QUEUED'
     OR (status='MUSE_RENDERING' AND lease_until <= ?)
     OR (status='FAILED' AND muse_retry_after IS NOT NULL AND muse_retry_after <= ?
         AND lower(coalesce(error_message,'')) = replace(lower(coalesce(error_message,'')), 'scheduled_video_not_available', '')))"""
_poll_lock = Lock()
_last_poll = 0.0


class Claim(BaseModel):
    batch_id: str = Field(min_length=1, max_length=128)
    limit: int = MAX_CLIPS


class MemoryCheck(BaseModel):
    id: str = Field(max_length=128)
    status: Literal["APPLIED", "NOT_APPLICABLE", "VIOLATED"]
    note: str | None = Field(default="", max_length=600)


class Result(BaseModel):
    memory_checks: list[MemoryCheck] | None = Field(default_factory=list, max_length=500)
    winner: str | None = Field(None, max_length=120)
    qa_notes: str | None = Field(None, max_length=2000)
    creative_report: creative.CreativeReport | None = None
    batch_id: str
    job_id: str
    claim_id: str
    status: Literal["DONE", "FAILED", "QUOTA_EXCEEDED"]
    drive_file_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{10,200}$")
    drive_link: str | None = None
    error: str | None = Field(None, max_length=1000)


PRIMARY_WORKER = "muse_primary"


def _config(conn, lock=False):
    suffix = " FOR UPDATE" if lock and conn.is_pg else ""
    return conn.fetchone("SELECT * FROM muse_connector WHERE id=1" + suffix)


def _is_worker_paused(paused, quota_until, now):
    if not paused:
        return False
    if quota_until and quota_until <= now:
        return False
    return True


def _resolve_key(x_api_key: str = "", authorization: str = "") -> str:
    k = (x_api_key or "").strip()
    if k:
        return k
    auth_h = (authorization or "").strip()
    if auth_h.lower().startswith("bearer "):
        return auth_h[7:].strip()
    return ""


def _authenticate(conn, key, lock=True):
    config = _config(conn, lock=lock)
    key = (key or "").strip()
    if not key:
        raise HTTPException(401, "Invalid Muse key")
    now = db.utc_now()
    digest = hashlib.sha256(key.encode()).hexdigest()
    if config["key_hash"] and secrets.compare_digest(config["key_hash"], digest):
        return config, {
            "id": PRIMARY_WORKER,
            "name": "Muse chính",
            "paused": _is_worker_paused(config.get("primary_paused"), config.get("primary_quota_paused_at"), now),
            "is_primary": True,
            "worker_limit": config["worker_limit"],
        }
    suffix = " FOR UPDATE" if lock and conn.is_pg else ""
    matched = None
    for row in conn.fetchall("SELECT * FROM muse_workers ORDER BY created_at, id" + suffix):
        if row["key_hash"] and secrets.compare_digest(row["key_hash"], digest):
            matched = row
    if not matched:
        raise HTTPException(401, "Invalid Muse key")
    return config, {
        "id": matched["id"],
        "name": matched["name"],
        "paused": _is_worker_paused(matched["paused"], matched.get("quota_paused_at"), now),
        "is_primary": False,
        "worker_limit": matched["worker_limit"],
    }


def _admin(request):
    identity = auth.get_request_identity(request)
    if not identity or identity["kind"] != "cookie" or not identity["sub"].startswith("user:") or request.headers.get("x-muse-admin") != "1":
        raise HTTPException(403, "Sign in to manage Muse")


class Limits(BaseModel):
    clip_limit: int = Field(ge=1, le=6)
    video_limit: int = Field(ge=1, le=6)


@router.put("/limits")
def set_limits(req: Limits, request: Request):
    _admin(request)
    with db.get_conn(immediate=True) as conn:
        conn.execute("UPDATE muse_connector SET clip_limit=?,video_limit=? WHERE id=1",
                     (req.clip_limit, req.video_limit))
    return req


class SourceChange(BaseModel):
    job_ids: list[str] = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=128)


@router.post("/queue/source")
def change_source(req: SourceChange, request: Request):
    _admin(request)
    ids = sorted(set(req.job_ids))
    with db.get_conn(immediate=True) as conn:
        _config(conn, lock=True)
        mode = "muse_hook" if req.provider == "muse_hook" else "auto_code"
        if mode == "muse_hook":
            active_rules = conn.fetchall("SELECT * FROM memory_rules WHERE active=1")
            hydrated = [db._hydrate_memory_rule(r) for r in active_rules]
            conflicts = detect_active_rule_conflicts(hydrated)
            if conflicts:
                raise HTTPException(
                    409,
                    detail={
                        "message": "Phát hiện quy tắc Memory đang bật bị mâu thuẫn; hãy xử lý trước khi đưa job vào hàng chờ.",
                        "conflicts": conflicts,
                    },
                )
        if mode == "auto_code" and not conn.fetchone(
            "SELECT id FROM video_sources WHERE id=? AND active=1 AND kind!='flow_dropin'", (req.provider,)
        ):
            raise HTTPException(422, "Nguồn không hỗ trợ hàng chờ tự động.")
        marks = ",".join("?" for _ in ids)
        lock = " FOR UPDATE" if conn.is_pg else ""
        rows = conn.fetchall(f"""SELECT id,status,source_mode,claimed_by,video_type,max_part_sec,duration_mode,
            image_paths_json,attempt FROM jobs WHERE id IN ({marks}) ORDER BY id{lock}""", ids)
        if len(rows) != len(ids):
            raise HTTPException(409, "Danh sách đã thay đổi, hãy chọn lại.")
        stale_parts_ids = []
        for row in rows:
            has_parts = bool(conn.fetchone("SELECT id FROM video_parts WHERE job_id=?", (row["id"],)))
            allow_legacy_parts = mode == "muse_hook" and row["source_mode"] == "auto_code" and row["status"] in ("QUEUED", "FAILED", "QA_FAILED", "REJECTED")
            if (row["claimed_by"] or row["video_type"] != "silent_game"
                    or row["source_mode"] not in ("auto_code", "muse_hook")
                    or (not allow_legacy_parts and (row["status"] != "QUEUED" or has_parts))):
                raise HTTPException(409, "Chỉ đổi nguồn cho video chưa được nhận và đang chờ.")
            if allow_legacy_parts:
                stale_parts_ids.append(row["id"])
            if mode == "muse_hook":
                if (row.get("duration_mode") or "exact") == "exact":
                    duration(row["max_part_sec"])
                for path in json.loads(row["image_paths_json"]):
                    if not path.startswith("db://") or not conn.fetchone(
                        "SELECT id FROM media_blobs WHERE id=? AND kind='ref_image' AND mime_type='image/jpeg'",
                        (path[5:].split(".")[0],)
                    ):
                        raise HTTPException(422, "Hãy tải lại ảnh tham chiếu trước khi chuyển sang Muse.")
            if mode == "auto_code" and row["max_part_sec"] < 15:
                raise HTTPException(422, "Nguồn này cần thời lượng ít nhất 15 giây.")
        if stale_parts_ids:
            smarks = ",".join("?" for _ in stale_parts_ids)
            conn.execute(f"DELETE FROM video_parts WHERE job_id IN ({smarks})", stale_parts_ids)
            conn.execute(f"""UPDATE jobs SET status='QUEUED',attempt=0,num_parts=0,total_duration=NULL,
                qa_report_json=NULL,qa_passed=NULL,qa_score=NULL,qa_sheet_path=NULL,winner=NULL
                WHERE id IN ({smarks})""", stale_parts_ids)
        conn.execute(f"""UPDATE jobs SET source_mode=?,source_provider=?,updated_at=?,error_message=NULL
                        WHERE id IN ({marks})""", (mode, req.provider, db.utc_now(), *ids))
    return {"updated": len(ids)}


def _revive_retryable_failed(conn, now) -> int:
    """Requeue transient/worker-failed Muse jobs immediately when worker pool changes."""
    rows = conn.fetchall(
        """SELECT id, error_message, muse_retry_count, muse_retry_after FROM jobs
           WHERE source_mode='muse_hook' AND status='FAILED'
             AND COALESCE(muse_retry_count, 0) < ?""",
        (MAX_AUTO_RETRIES,),
    )
    revived = 0
    for r in rows:
        err = (r.get("error_message") or "").strip()
        if _PERMANENT_FAIL_RE.search(err) and not r.get("muse_retry_after") and not _ACCOUNT_BLOCK_RE.search(err):
            continue
        conn.execute(
            """UPDATE jobs SET status='QUEUED', error_message=NULL, claimed_by=NULL,
               lease_until=NULL, muse_worker_id=NULL, muse_retry_after=NULL, updated_at=?
               WHERE id=?""",
            (now, r["id"]),
        )
        revived += 1
    return revived


@router.post("/manage/{action}")
def manage(action: Literal["rotate", "resume", "pause"], request: Request, response: Response):
    _admin(request)
    response.headers["Cache-Control"] = "no-store"
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        if action == "rotate":
            key = secrets.token_urlsafe(32)
            conn.execute("UPDATE muse_connector SET key_hash=? WHERE id=1",
                         (hashlib.sha256(key.encode()).hexdigest(),))
            return {"key": key}
        if action == "pause":
            conn.execute("UPDATE muse_connector SET paused=1 WHERE id=1")
        else:
            conn.execute("UPDATE muse_connector SET paused=0, primary_paused=0, primary_quota_paused_at=NULL WHERE id=1")
            _revive_retryable_failed(conn, now)
    return {"ok": True}


class CreateWorker(BaseModel):
    name: str = Field(min_length=1, max_length=64)


def list_workers_summary(conn) -> list[dict]:
    now = db.utc_now()
    config = _config(conn)
    active_rows = conn.fetchall(
        """SELECT muse_worker_id, COUNT(*) AS cnt FROM jobs
           WHERE source_mode='muse_hook' AND status='MUSE_RENDERING' AND lease_until > ?
           GROUP BY muse_worker_id""",
        (now,),
    )
    active_map: dict[str, int] = {}
    for r in active_rows:
        wid = r["muse_worker_id"] or PRIMARY_WORKER
        active_map[wid] = active_map.get(wid, 0) + int(r["cnt"] or 0)
    out = [{
        "id": PRIMARY_WORKER,
        "name": "Muse chính",
        "is_primary": True,
        "configured": bool(config["key_hash"]),
        "paused": _is_worker_paused(config.get("primary_paused"), config.get("primary_quota_paused_at"), now),
        "quota_paused_at": config.get("primary_quota_paused_at"),
        "worker_limit": config["worker_limit"],
        "last_seen_at": config.get("primary_last_seen_at"),
        "active_jobs": active_map.get(PRIMARY_WORKER, 0),
    }]
    for w in conn.fetchall("SELECT * FROM muse_workers ORDER BY created_at ASC, id ASC"):
        out.append({
            "id": w["id"],
            "name": w["name"],
            "is_primary": False,
            "configured": bool(w["key_hash"]),
            "paused": _is_worker_paused(w["paused"], w.get("quota_paused_at"), now),
            "quota_paused_at": w.get("quota_paused_at"),
            "worker_limit": w["worker_limit"],
            "last_seen_at": w.get("last_seen_at"),
            "active_jobs": active_map.get(w["id"], 0),
        })
    return out


@router.get("/workers")
def get_workers(request: Request):
    _admin(request)
    with db.get_conn() as conn:
        return {"workers": list_workers_summary(conn)}


@router.post("/workers")
def create_worker(req: CreateWorker, request: Request, response: Response):
    _admin(request)
    response.headers["Cache-Control"] = "no-store"
    wid = db.new_id("mw")
    key = secrets.token_urlsafe(32)
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        conn.execute(
            """INSERT INTO muse_workers(id, name, key_hash, paused, worker_limit, created_at)
               VALUES (?, ?, ?, 0, 6, ?)""",
            (wid, req.name.strip(), hashlib.sha256(key.encode()).hexdigest(), now),
        )
        # Adding an active worker clears any stale global pause so it can start immediately.
        conn.execute("UPDATE muse_connector SET paused=0 WHERE id=1")
        workers = list_workers_summary(conn)
    worker = next(w for w in workers if w["id"] == wid)
    return {"worker": worker, "key": key}


@router.post("/workers/{worker_id}/{action}")
def manage_worker(worker_id: str, action: Literal["rotate", "resume", "pause"], request: Request, response: Response):
    _admin(request)
    response.headers["Cache-Control"] = "no-store"
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        if worker_id == PRIMARY_WORKER:
            if action == "rotate":
                key = secrets.token_urlsafe(32)
                conn.execute("UPDATE muse_connector SET key_hash=? WHERE id=1",
                             (hashlib.sha256(key.encode()).hexdigest(),))
                return {"key": key}
            if action == "pause":
                conn.execute("UPDATE muse_connector SET primary_paused=1, primary_quota_paused_at=NULL WHERE id=1")
            else:
                conn.execute("UPDATE muse_connector SET primary_paused=0, primary_quota_paused_at=NULL WHERE id=1")
            if _has_available_worker(conn, _config(conn), now):
                _revive_retryable_failed(conn, now)
            return {"ok": True}
        row = conn.fetchone("SELECT id FROM muse_workers WHERE id=?", (worker_id,))
        if not row:
            raise HTTPException(404, "Không tìm thấy tài khoản Muse")
        if action == "rotate":
            key = secrets.token_urlsafe(32)
            conn.execute("UPDATE muse_workers SET key_hash=? WHERE id=?",
                         (hashlib.sha256(key.encode()).hexdigest(), worker_id))
            return {"key": key}
        if action == "pause":
            conn.execute("UPDATE muse_workers SET paused=1, quota_paused_at=NULL WHERE id=?", (worker_id,))
        else:
            conn.execute("UPDATE muse_workers SET paused=0, quota_paused_at=NULL WHERE id=?", (worker_id,))
        if _has_available_worker(conn, _config(conn), now):
            _revive_retryable_failed(conn, now)
    return {"ok": True}


@router.delete("/workers/{worker_id}")
def delete_worker(worker_id: str, request: Request):
    _admin(request)
    if worker_id == PRIMARY_WORKER:
        raise HTTPException(409, "Không thể xóa tài khoản Muse chính.")
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        row = conn.fetchone("SELECT id FROM muse_workers WHERE id=?", (worker_id,))
        if not row:
            raise HTTPException(404, "Không tìm thấy tài khoản Muse")
        conn.execute(
            """UPDATE jobs SET status='QUEUED', claimed_by=NULL, lease_until=NULL, muse_worker_id=NULL, updated_at=?
               WHERE source_mode='muse_hook' AND status='MUSE_RENDERING' AND muse_worker_id=?""",
            (now, worker_id),
        )
        conn.execute("DELETE FROM muse_workers WHERE id=?", (worker_id,))
        if _has_available_worker(conn, _config(conn), now):
            _revive_retryable_failed(conn, now)
    return {"ok": True}


def _worker_busy(conn, worker_id, now):
    if worker_id == PRIMARY_WORKER:
        return conn.fetchone("""SELECT id FROM jobs WHERE source_mode='muse_hook'
            AND status='MUSE_RENDERING' AND lease_until > ?
            AND (muse_worker_id=? OR muse_worker_id IS NULL) LIMIT 1""", (now, PRIMARY_WORKER))
    return conn.fetchone("""SELECT id FROM jobs WHERE source_mode='muse_hook'
        AND status='MUSE_RENDERING' AND lease_until > ? AND muse_worker_id=? LIMIT 1""", (now, worker_id))


def _unpaused_workers_fingerprint(conn, config, now) -> str:
    if config["paused"]:
        return ""
    ids: list[str] = []
    if config["key_hash"] and not _is_worker_paused(config.get("primary_paused"), config.get("primary_quota_paused_at"), now):
        ids.append(PRIMARY_WORKER)
    for w in conn.fetchall("SELECT id, paused, quota_paused_at, key_hash FROM muse_workers ORDER BY id"):
        if w["key_hash"] and not _is_worker_paused(w["paused"], w.get("quota_paused_at"), now):
            ids.append(w["id"])
    return ",".join(ids)


def _has_available_worker(conn, config, now):
    if config["paused"]:
        return False
    if config["key_hash"] and not _is_worker_paused(config.get("primary_paused"), config.get("primary_quota_paused_at"), now) and not _worker_busy(conn, PRIMARY_WORKER, now):
        return True
    for w in conn.fetchall("SELECT id, paused, quota_paused_at, key_hash FROM muse_workers"):
        if w["key_hash"] and not _is_worker_paused(w["paused"], w.get("quota_paused_at"), now) and not _worker_busy(conn, w["id"], now):
            return True
    return False


def duration(seconds: int) -> int:
    if not 10 <= seconds <= 60:
        raise HTTPException(422, "Muse hỗ trợ video từ 10 đến 60 giây.")
    return seconds


def _dispatch_epoch() -> int:
    return int(time.time() // REISSUE_SECONDS)


def _dispatch_id(head, config, workers_fp: str = "", epoch: int | None = None):
    # Stable across polls within an epoch; rotates on partial completion, requeue,
    # lease expiry recovery, worker cooldown recovery, or hourly anti-deadlock reissue.
    if epoch is None:
        epoch = _dispatch_epoch()
    lease_part = (head.get("lease_until") or "") if head.get("status") == "MUSE_RENDERING" else ""
    retry_part = (head.get("muse_retry_after") or "") if head.get("status") == "FAILED" else ""
    stamp = (
        f"{head['id']}:{head['updated_at']}:{head.get('status', '')}:{lease_part}:{retry_part}:"
        f"{config['clip_limit']}:{config['video_limit']}:{workers_fp}:{epoch}"
    )
    return head["batch_id"] + "-" + hashlib.sha256(stamp.encode()).hexdigest()[:20]


def _next_jobs(conn, now, batch, budget, video_limit=MAX_CLIPS, lock=False):
    suffix = " FOR UPDATE" if lock and conn.is_pg else ""
    content = (
        ",title,brief,image_paths_json,attempt,user_note,feedback_history_json,segment_sec"
        ",duration_mode,duration_target_seconds,duration_min_seconds,duration_max_seconds"
        ",allow_trim,creative_freedom,creative_spec_json,creative_format,series_id,experiment_id,parent_job_id"
        if lock
        else ""
    )
    rows = conn.fetchall(
        f"""SELECT id,batch_id,status,lease_until,muse_retry_after,updated_at,max_part_sec,
            source_clip_budget,regeneration_budget{content} FROM jobs WHERE {READY}
            AND batch_id=? AND COALESCE(source_clip_budget, (CAST(max_part_sec AS INTEGER) + 9) / 10) <= ?
            ORDER BY created_at,id LIMIT ?{suffix}""",
        (now, now, batch, budget, MAX_CLIPS),
    )
    allocated = creative.allocate_jobs_within_quota(rows, budget, video_limit)
    selected = []
    for row, src_clips, granted_regen in allocated:
        row["_granted_source_clips"] = src_clips
        row["_granted_regeneration_budget"] = granted_regen
        selected.append(row)
    return selected


@router.post("/reissue")
def reissue_ready(request: Request):
    """Force a fresh dispatch batch_id for all currently queued/expired Muse jobs."""
    _admin(request)
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        revived = _revive_retryable_failed(conn, now)
        cur = conn.execute(
            f"UPDATE jobs SET updated_at=? WHERE {READY}",
            (now, now, now),
        )
        updated = cur.rowcount if cur.rowcount is not None else 0
    return {"ok": True, "reissued": max(0, int(updated)), "revived_failed": revived, "updated_at": now}


@router.get("")
@router.get("/")
def verify_connector(response: Response, x_api_key: str = Header(""), authorization: str = Header("")):
    response.headers["Cache-Control"] = "no-store"
    with db.get_conn() as conn:
        _, worker = _authenticate(conn, _resolve_key(x_api_key, authorization), lock=False)
    return {
        "ok": True,
        "worker_id": worker["id"],
        "worker_name": worker["name"],
        "capabilities": CAPABILITIES,
    }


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
        if not _has_available_worker(conn, config, now):
            return {"has_jobs": False}
        head = conn.fetchone(
            f"""SELECT batch_id FROM jobs WHERE {READY}
                AND COALESCE(source_clip_budget, (CAST(max_part_sec AS INTEGER) + 9) / 10) <= ?
                ORDER BY created_at,id LIMIT 1""",
            (now, now, config["clip_limit"]),
        )
        rows = _next_jobs(conn, now, head["batch_id"], config["clip_limit"], video_limit=config["video_limit"]) if head else []
        if not rows:
            return {"has_jobs": False}
        workers_fp = _unpaused_workers_fingerprint(conn, config, now)
        return {"has_jobs": True, "batch_id": _dispatch_id(rows[0], config, workers_fp), "count": len(rows)}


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


_REF_TAG_RE = re.compile(r"\[REF[:\s]*([0-9,\s]+)\]", re.IGNORECASE)
_REF_MENTION_RE = re.compile(
    r"(?:ảnh\s*(?:tham\s*chiếu|gốc)|reference\s*(?:image)?|ref|image)\s*#?\s*(\d+)",
    re.IGNORECASE,
)
_BOTH_REFS_RE = re.compile(
    r"(?:hai\s+ảnh\s+tham\s+chiếu|cả\s*(?:2|hai)\s*ảnh|both\s+references?|all\s+references?)",
    re.IGNORECASE,
)


def _segment_ref_indices(scene_text: str, seg_idx: int, total_segs: int, num_urls: int) -> list[int]:
    if num_urls <= 0:
        return []
    if num_urls == 1:
        return [0]
    found: list[int] = []
    for m in _REF_TAG_RE.finditer(scene_text):
        for raw_num in re.findall(r"\d+", m.group(1)):
            idx = int(raw_num) - 1
            if 0 <= idx < num_urls and idx not in found:
                found.append(idx)
    if found:
        return found
    if _BOTH_REFS_RE.search(scene_text):
        return list(range(num_urls))
    for m in _REF_MENTION_RE.finditer(scene_text):
        idx = int(m.group(1)) - 1
        if 0 <= idx < num_urls and idx not in found:
            found.append(idx)
    if found:
        return found
    if num_urls == total_segs:
        return [seg_idx]
    if seg_idx == 0:
        return [0]
    if seg_idx == total_segs - 1:
        return [num_urls - 1]
    return [min(seg_idx, num_urls - 1)]


def _clean_segment_prompt(scene_text: str) -> str:
    return re.sub(r"\s*\[REF[:\s]*[0-9,\s]+\]\s*", " ", scene_text, flags=re.IGNORECASE).strip()


def _load_analytics_feedback(conn, row):
    source_job_id = row.get("parent_job_id") or row["id"]
    snaps = conn.fetchall(
        "SELECT * FROM analytics_snapshots WHERE job_id=? ORDER BY captured_at ASC, created_at ASC",
        (source_job_id,),
    )
    if not snaps:
        return None
    hydrated = [db._hydrate_analytics_snapshot(s) for s in snaps]
    latest = hydrated[-1]
    bench_clauses = ["a.job_id != ?"]
    bench_vals = [source_job_id]
    if latest.get("account_id"):
        bench_clauses.append("a.account_id = ?")
        bench_vals.append(latest["account_id"])
    if row.get("creative_format"):
        bench_clauses.append("j.creative_format = ?")
        bench_vals.append(row["creative_format"])
    bench_rows = conn.fetchall(
        f"SELECT a.* FROM analytics_snapshots a JOIN jobs j ON j.id = a.job_id WHERE {' AND '.join(bench_clauses)} ORDER BY a.captured_at ASC",
        bench_vals,
    )
    by_job = {r["job_id"]: db._hydrate_analytics_snapshot(r) for r in bench_rows}
    benchmarks = creative.compute_median_benchmarks(list(by_job.values()))
    fb = creative.build_data_driven_feedback(latest, benchmarks)
    if fb:
        fb["source_job_id"] = source_job_id
    return fb


def _claim_item(row, token, rules, analytics_feedback=None):
    jid = row["id"]
    seconds = row["max_part_sec"]
    duration_mode = (row.get("duration_mode") or "exact").strip().lower()
    creative_freedom = (row.get("creative_freedom") or "strict").strip().lower()
    spec_raw = row.get("creative_spec_json")
    try:
        spec = json.loads(spec_raw) if spec_raw else {}
    except Exception:
        spec = {}
    if not isinstance(spec, dict):
        spec = {}

    src_clips, req_regen = creative.compute_job_clip_budgets(row)
    granted_src = int(row.get("_granted_source_clips") or src_clips)
    granted_regen = int(row.get("_granted_regeneration_budget", req_regen))
    allow_trim_raw = row.get("allow_trim")
    allow_trim = bool(allow_trim_raw) if allow_trim_raw is not None else (duration_mode == "range")

    prompt = f"{row['title']}\n{row['brief']}\nexactly 9:16 aspect ratio, vertical 720x1280"
    version = max(1, row["attempt"])
    if creative_freedom != "strict":
        prompt += f"\nCreative freedom: {creative_freedom}"
        if spec.get("must_keep"):
            prompt += "\nMust keep: " + "; ".join(str(x) for x in spec["must_keep"])
        if spec.get("can_change"):
            prompt += "\nCan change: " + "; ".join(str(x) for x in spec["can_change"])
        if spec.get("avoid"):
            prompt += "\nAvoid: " + "; ".join(str(x) for x in spec["avoid"])
    if spec.get("creative") and isinstance(spec["creative"], dict):
        c = spec["creative"]
        parts_c = [f"format={c.get('format')}"]
        if c.get("hook_type"):
            parts_c.append(f"hook_type={c['hook_type']}")
        if c.get("open_loop"):
            parts_c.append(f"open_loop={c['open_loop']}")
        if c.get("payoff"):
            parts_c.append(f"payoff={c['payoff']}")
        prompt += "\nCreative brief: " + " | ".join(parts_c)
    if spec.get("character_bible"):
        prompt += "\nCharacter bible: " + json.dumps(spec["character_bible"], ensure_ascii=False)
    if spec.get("set_bible"):
        prompt += "\nSet bible: " + json.dumps(spec["set_bible"], ensure_ascii=False)
    if rules:
        prompt += "\nActive Memory rules (nice_to_have must not hurt hook/payoff):\n" + "\n".join(
            f"{r['id']} [{r['polarity']}|{r.get('priority', 'should')}|{r.get('scope', 'other')}] {r['rule_text']}"
            for r in rules
        )
    if row["user_note"]:
        prompt += "\nRevision feedback (latest takes priority):\n" + row["user_note"]
    if analytics_feedback and analytics_feedback.get("action_notes"):
        prompt += "\nData-driven retention feedback:\n" + "\n".join(analytics_feedback["action_notes"])

    is_v2_job = bool(
        duration_mode == "range"
        or creative_freedom != "strict"
        or req_regen > 0
        or row.get("source_clip_budget") is not None
        or row.get("allow_trim") is not None
        or spec
    )
    item = {
        "version": version,
        "result_schema_version": 2 if is_v2_job else 1,
        "supports_creative_report": is_v2_job,
        "memory_rules": rules,
        "feedback_history": json.loads(row["feedback_history_json"]),
        "job_id": jid,
        "prompt": prompt,
        "aspect_ratio": "9:16",
        "duration_seconds": seconds,
        "duration_mode": duration_mode,
        "source_clip_budget": granted_src,
        "regeneration_budget": granted_regen,
        "allow_trim": allow_trim,
        "creative_freedom": creative_freedom,
        "requires_winner": creative.requires_winner({**row, "creative": spec.get("creative")}),
        "drive_filename": muse_drive.filename(jid, version),
        "transition_style": "hard_cut",
        "audio_crossfade_sec": 0.08,
    }
    if row.get("duration_target_seconds") is not None:
        item["duration_target_seconds"] = int(row["duration_target_seconds"])
    if row.get("duration_min_seconds") is not None:
        item["duration_min_seconds"] = int(row["duration_min_seconds"])
    if row.get("duration_max_seconds") is not None:
        item["duration_max_seconds"] = int(row["duration_max_seconds"])

    for optional_key in (
        "must_keep",
        "can_change",
        "avoid",
        "creative",
        "character_bible",
        "set_bible",
        "captions",
        "audio",
        "rights",
        "disclosure",
        "experiment",
    ):
        if optional_key in spec and spec[optional_key] is not None:
            item[optional_key] = spec[optional_key]
    exp_dict = spec.get("experiment") if isinstance(spec.get("experiment"), dict) else {}
    for flat_exp_key in ("experiment_id", "hypothesis", "variant_id", "changed_variable", "parent_job_id"):
        val = exp_dict.get(flat_exp_key) if flat_exp_key in exp_dict else row.get(flat_exp_key)
        if val is not None:
            item[flat_exp_key] = val
    if analytics_feedback:
        item["analytics_feedback"] = analytics_feedback

    urls = [
        f"{PUBLIC_APP_URL.rstrip('/')}{PREFIX}/reference?job_id={jid}&index={i}&sig={_signature(token, jid, i, path)}"
        for i, path in enumerate(json.loads(row["image_paths_json"]))
    ]
    if urls:
        item["reference_image_url" if len(urls) == 1 else "reference_image_urls"] = urls[0] if len(urls) == 1 else urls

    spec_segments = spec.get("segments")
    if isinstance(spec_segments, list) and spec_segments:
        segs = []
        total_segs = len(spec_segments)
        for i, raw_seg in enumerate(spec_segments):
            raw_prompt = str(raw_seg.get("prompt") or "")
            t_sec = raw_seg.get("target_seconds") or raw_seg.get("duration_seconds") or raw_seg.get("max_seconds") or 10
            seg = {
                "index": int(raw_seg.get("index") or (i + 1)),
                "prompt": _clean_segment_prompt(raw_prompt),
                "duration_seconds": t_sec,
            }
            for sk in ("purpose", "target_seconds", "min_seconds", "max_seconds", "dialogue", "caption_text", "camera", "audio_cue", "continuity"):
                if sk in raw_seg:
                    seg[sk] = raw_seg[sk]
            explicit_idxs = raw_seg.get("reference_image_indices")
            explicit_urls = raw_seg.get("reference_image_urls")
            if isinstance(explicit_idxs, list) and explicit_idxs and urls:
                valid_idxs = [int(k) for k in explicit_idxs if 0 <= int(k) < len(urls)]
                seg["reference_image_indices"] = valid_idxs
                seg["reference_image_urls"] = [urls[k] for k in valid_idxs]
            elif isinstance(explicit_urls, list) and explicit_urls:
                seg["reference_image_urls"] = explicit_urls
                if isinstance(explicit_idxs, list):
                    seg["reference_image_indices"] = explicit_idxs
            elif urls:
                ref_idxs = _segment_ref_indices(raw_prompt, i, total_segs, len(urls))
                seg["reference_image_indices"] = ref_idxs
                seg["reference_image_urls"] = [urls[k] for k in ref_idxs]
            segs.append(seg)
        item["segments"] = segs
    else:
        scenes = [s.strip() for s in re.split(r"\n\s*\n", row["brief"].strip()) if s.strip()]
        frame_sec = max(3, min(60, int(row.get("segment_sec") or 10)))
        durations = []
        rem = seconds
        while rem > 0:
            d = min(frame_sec, rem)
            durations.append(d)
            rem -= d
        if len(scenes) > 1 and len(scenes) == len(durations):
            segs = []
            for i in range(len(durations)):
                seg = {
                    "index": i + 1,
                    "prompt": _clean_segment_prompt(scenes[i]),
                    "duration_seconds": durations[i],
                }
                if urls:
                    ref_idxs = _segment_ref_indices(scenes[i], i, len(durations), len(urls))
                    seg["reference_image_indices"] = ref_idxs
                    seg["reference_image_urls"] = [urls[k] for k in ref_idxs]
                segs.append(seg)
            item["segments"] = segs
    return item


@router.post("/jobs/claim")
def claim(req: Claim, x_api_key: str = Header(""), authorization: str = Header("")):
    with db.get_conn(immediate=True) as conn:
        config, worker = _authenticate(conn, _resolve_key(x_api_key, authorization))
        now = db.utc_now()
        batch = req.batch_id.rsplit("-", 1)[0]
        if not conn.fetchone("SELECT id FROM batches WHERE id=?", (batch,)):
            raise HTTPException(404, "Unknown batch")
        empty = {"batch_id": req.batch_id, "claim_id": None, "capabilities": CAPABILITIES, "jobs": []}
        if config["paused"] or worker["paused"] or _worker_busy(conn, worker["id"], now):
            return empty
        worker_limit = max(1, min(req.limit, MAX_CLIPS))
        if worker["is_primary"]:
            conn.execute("UPDATE muse_connector SET worker_limit=?, primary_last_seen_at=?, primary_paused=0, primary_quota_paused_at=NULL WHERE id=1", (worker_limit, now))
        else:
            conn.execute("UPDATE muse_workers SET worker_limit=?, last_seen_at=?, paused=0, quota_paused_at=NULL WHERE id=?", (worker_limit, now, worker["id"]))
        budget = min(worker_limit, config["clip_limit"])
        rows = _next_jobs(conn, now, batch, budget, video_limit=config["video_limit"], lock=True)
        workers_fp = _unpaused_workers_fingerprint(conn, config, now)
        epoch = _dispatch_epoch()
        valid_dispatches = (
            (_dispatch_id(rows[0], config, workers_fp, epoch), _dispatch_id(rows[0], config, workers_fp, epoch - 1))
            if rows
            else ()
        )
        if not rows or req.batch_id not in valid_dispatches:
            return empty
        token = secrets.token_urlsafe(24)
        expires = db.utc_plus_seconds(LEASE_SECONDS)
        jobs = []
        rules = conn.fetchall(
            """SELECT id,topic,polarity,priority,scope,rule_text FROM memory_rules
               WHERE active=1
               ORDER BY CASE priority WHEN 'must' THEN 0 WHEN 'should' THEN 1 ELSE 2 END,
                        evidence_count DESC, id"""
        )
        for r in rules:
            r["priority"] = db._normalize_memory_priority(r.get("priority"))
            r["scope"] = db._normalize_memory_scope(r.get("scope"), r.get("topic") or "GENERAL")
        snapshot = json.dumps({"memory_rules": rules}, ensure_ascii=False)
        for row in rows:
            conn.execute("""UPDATE jobs SET status='MUSE_RENDERING', claimed_by=?, lease_until=?, muse_worker_id=?,
                attempt=CASE WHEN attempt<1 THEN 1 ELSE attempt END,
                muse_retry_count=CASE WHEN status='FAILED' THEN COALESCE(muse_retry_count,0)+1 ELSE COALESCE(muse_retry_count,0) END,
                muse_retry_after=NULL,
                qa_report_json=?,
                updated_at=?, error_message=NULL, muse_receipt=NULL, muse_dispatch=? WHERE id=?""",
                (token, expires, worker["id"], snapshot, now, req.batch_id, row["id"]))
            analytics_fb = _load_analytics_feedback(conn, row)
            jobs.append(_claim_item(row, token, rules, analytics_feedback=analytics_fb))
        conn.execute("UPDATE batches SET status='RUNNING', finished_at=NULL WHERE id=?", (batch,))
    return {
        "batch_id": req.batch_id,
        "claim_id": token,
        "expires_at": expires,
        "capabilities": CAPABILITIES,
        "jobs": jobs,
    }


@router.get("/jobs/{job_id}/status")
def job_status(job_id: str, response: Response, x_api_key: str = Header(""), authorization: str = Header("")):
    response.headers["Cache-Control"] = "no-store"
    with db.get_conn() as conn:
        _authenticate(conn, _resolve_key(x_api_key, authorization), lock=False)
        row = conn.fetchone(
            "SELECT status, source_mode, lease_until FROM jobs WHERE id=?",
            (job_id,),
        )
        if not row or row["source_mode"] != "muse_hook" or row["status"] == "REJECTED":
            return {"exists": False, "status": "DELETED", "active": False}
        active = row["status"] == "MUSE_RENDERING" and (row["lease_until"] or "") > db.utc_now()
        return {
            "exists": True,
            "status": "RENDERING" if active else row["status"],
            "job_status": row["status"],
            "active": active,
        }


_ACCOUNT_BLOCK_RE = re.compile(
    r"(?:country\s+or\s+region|not\s+available\s+for\s+this\s+account|region\s+not\s+supported|geo[- ]?block|unsupported\s+(?:country|region))",
    re.IGNORECASE,
)
_PERMANENT_FAIL_RE = re.compile(
    r"(?:^rejected$|policy|safety|nsfw|copyright|prohibited|violat|moderation|inappropriate|invalid\s+prompt|scheduled_video_not_available)",
    re.IGNORECASE,
)


@router.post("/jobs/result")
def result(req: Result, background: BackgroundTasks, x_api_key: str = Header(""), authorization: str = Header("")):
    with db.get_conn(immediate=True) as conn:
        config, worker = _authenticate(conn, _resolve_key(x_api_key, authorization))
        lock = " FOR UPDATE" if conn.is_pg else ""
        row = conn.fetchone("""SELECT status,claimed_by,lease_until,muse_receipt,muse_dispatch,batch_id,
            max_part_sec,duration_mode,duration_target_seconds,duration_min_seconds,duration_max_seconds,
            creative_format,qa_report_json,muse_versions,muse_retry_count FROM jobs
            WHERE source_mode='muse_hook' AND id=?""" + lock, (req.job_id,))
        if not row:
            raise HTTPException(404, "Unknown Muse job")
        if (row["muse_dispatch"] or row["batch_id"]) != req.batch_id:
            raise HTTPException(409, "Inactive dispatch")
        receipt = hashlib.sha256(
            req.model_dump_json(exclude={"memory_checks", "qa_notes", "winner", "creative_report"}).encode()
        ).hexdigest()
        if row["muse_receipt"] == receipt:
            return {"ok": True, "duplicate": True}
        now = db.utc_now()
        if (row["status"] != "MUSE_RENDERING" or row["claimed_by"] != req.claim_id
                or row["lease_until"] <= now):
            raise HTTPException(409, "Inactive claim")
        if worker["is_primary"]:
            conn.execute("UPDATE muse_connector SET primary_last_seen_at=? WHERE id=1", (now,))
        else:
            conn.execute("UPDATE muse_workers SET last_seen_at=? WHERE id=?", (now, worker["id"]))
        status = "FAILED"
        error = req.error or req.status
        retry_count = int(row.get("muse_retry_count") or 0)
        retry_after = None
        if req.status == "DONE":
            if not req.drive_file_id:
                raise HTTPException(422, "Missing Drive file ID")
            if creative.requires_winner(row) and not (req.winner or "").strip():
                raise HTTPException(422, "Format thi đấu (fictional_versus) bắt buộc có trường winner.")
            if any(v["file_id"] == req.drive_file_id for v in json.loads(row["muse_versions"])):
                raise HTTPException(409, "Revision must use a new Drive file")
            rules = json.loads(row["qa_report_json"] or "{}").get("memory_rules", [])
            audit = evaluate_memory_audit(rules, {"memory_checks": [c.model_dump() for c in (req.memory_checks or [])]})
            report = {"memory_audit": audit, "qa_notes": req.qa_notes, "technical_status": "RUNNING"}
            reported_duration = None
            if req.creative_report is not None:
                cr_dict = req.creative_report.model_dump(exclude_none=True)
                report["creative_report"] = cr_dict
                if req.creative_report.actual_duration_seconds is not None:
                    reported_duration = float(req.creative_report.actual_duration_seconds)
            if reported_duration is None:
                if (row.get("duration_mode") or "exact") == "range" and row.get("duration_target_seconds"):
                    reported_duration = float(row["duration_target_seconds"])
                else:
                    reported_duration = float(row["max_part_sec"])
            conn.execute("""UPDATE jobs SET num_parts=1,total_duration=?,qa_report_json=?,
                qa_passed=NULL,qa_score=NULL,winner=?,muse_retry_count=0,muse_retry_after=NULL WHERE id=?""",
                (reported_duration, json.dumps(report, ensure_ascii=False), req.winner, req.job_id))
            # Never store arbitrary links supplied by a connector.
            link = f"https://drive.google.com/file/d/{req.drive_file_id}/view"
            conn.execute("""INSERT INTO video_parts(id,job_id,part_index,total_parts,file_path,
                duration,is_final,gdrive_file_id,gdrive_web_link,created_at)
                VALUES (?,?,1,1,'',?,1,?,?,?)""",
                (db.new_id("part"), req.job_id, reported_duration, req.drive_file_id, link, now))
            status, error = "PENDING_APPROVAL", None
            background.add_task(muse_qa.check_job, req.job_id, req.drive_file_id)
        elif req.status == "QUOTA_EXCEEDED":
            resume_at = db.utc_plus_seconds(QUOTA_COOLDOWN_SECONDS)
            if worker["is_primary"]:
                conn.execute("UPDATE muse_connector SET primary_paused=1, primary_quota_paused_at=? WHERE id=1", (resume_at,))
            else:
                conn.execute("UPDATE muse_workers SET paused=1, quota_paused_at=? WHERE id=?", (resume_at, worker["id"]))
            conn.execute("""UPDATE jobs SET status='QUEUED', claimed_by=NULL, lease_until=NULL, muse_worker_id=NULL,
                muse_retry_after=NULL, updated_at=? WHERE source_mode='muse_hook' AND claimed_by=? AND status='MUSE_RENDERING'""",
                (now, req.claim_id))
            status = "QUEUED"
            # If another Muse account can take over, clear scary error banner so handoff is silent
            fresh_cfg = _config(conn)
            if _has_available_worker(conn, fresh_cfg, now):
                error = None
        elif req.status == "FAILED" and _ACCOUNT_BLOCK_RE.search(req.error or ""):
            # Quarantine geo-blocked / 403-restricted Muse account and hand off jobs cleanly
            if worker["is_primary"]:
                conn.execute("UPDATE muse_connector SET primary_paused=1, primary_quota_paused_at=NULL WHERE id=1")
            else:
                conn.execute("UPDATE muse_workers SET paused=1, quota_paused_at=NULL WHERE id=?", (worker["id"],))
            conn.execute("""UPDATE jobs SET status='QUEUED', claimed_by=NULL, lease_until=NULL, muse_worker_id=NULL,
                muse_retry_after=NULL, updated_at=? WHERE source_mode='muse_hook' AND claimed_by=? AND status='MUSE_RENDERING'""",
                (now, req.claim_id))
            status = "QUEUED"
            fresh_cfg = _config(conn)
            if _has_available_worker(conn, fresh_cfg, now):
                error = None
            else:
                error = f"Tài khoản {worker['name']} bị chặn vùng/403 (đã tự tạm dừng): {error}"
        elif req.status == "FAILED" and not _PERMANENT_FAIL_RE.search(req.error or "") and retry_count < MAX_AUTO_RETRIES:
            retry_after = db.utc_plus_seconds(AUTO_RETRY_DELAY_SECONDS)
            error = f"{error} · Tự thử lại sau {AUTO_RETRY_DELAY_SECONDS // 60} phút ({retry_count + 1}/{MAX_AUTO_RETRIES})"
        conn.execute("""UPDATE jobs SET status=?,error_message=?,claimed_by=NULL,lease_until=NULL,muse_worker_id=NULL,
            muse_retry_after=?,updated_at=?,muse_receipt=? WHERE id=?""", (status, error, retry_after, now, receipt, req.job_id))
    pipeline._refresh_batch_status(row["batch_id"])
    return {"ok": True}


@router.post("/jobs/{job_id}/qa")
def recheck(job_id: str, request: Request):
    identity = auth.get_request_identity(request)
    if not identity or identity["kind"] not in ("cookie", "worker_token", "local_open"):
        raise HTTPException(403, "Sign in to check QA")
    job = db.get_job(job_id)
    if not job or job["source_mode"] != "muse_hook" or job["status"] != "PENDING_APPROVAL" or not job["parts"]:
        raise HTTPException(409, "Chỉ chạy QA cho video Muse đang chờ duyệt.")
    muse_qa.check_job(job_id, job["parts"][0]["gdrive_file_id"])
    return {"qa_report": db.get_job(job_id)["qa_report"]}


def approve(job, req):
    # Only schedule explicitly selected destinations. Never fall back to every active account.
    accounts = [] if not req else list(dict.fromkeys(req.account_ids or []))
    targets = [db.get_social_account(aid) for aid in accounts]
    if any(not account or not account["active"] for account in targets):
        raise HTTPException(409, "Kênh đăng không còn hoạt động.")
    tasks = []
    disclosure = job.get("disclosure") if isinstance(job.get("disclosure"), dict) else None
    disc_enabled = (
        bool(disclosure.get("platform_label_required") or disclosure.get("ai_generated"))
        if disclosure
        else None
    )
    with db.get_conn(immediate=True) as conn:
        lock = " FOR UPDATE" if conn.is_pg else ""
        current = conn.fetchone("SELECT status,qa_report_json,attempt FROM jobs WHERE id=?" + lock, (job["id"],))
        if not current or current["status"] != "PENDING_APPROVAL" or not job["parts"]:
            raise HTTPException(409, "Video không còn chờ duyệt.")
        if not req or req.version != max(1, current["attempt"]):
            raise HTTPException(409, "Hãy tải lại đúng phiên bản đang chờ duyệt.")
        qa = json.loads(current["qa_report_json"] or "{}")
        if qa.get("technical_status") != "PASS":
            raise HTTPException(409, "Cần QA kỹ thuật đạt trước khi duyệt.")
        audit = qa.get("memory_audit") or {}
        if not audit.get("all_passed", True) and not req.confirm_memory:
            raise HTTPException(409, "Hãy kiểm tra các quy tắc Memory còn thiếu hoặc vi phạm.")
        qa["reviewed_by_user"] = True
        qa["memory_override"] = not audit.get("all_passed", True)
        if targets:
            existing_sched = conn.fetchall("SELECT account_id, platform, scheduled_at FROM publish_tasks WHERE status='SCHEDULED'")
            for acc in targets:
                occupied = {
                    slot_bucket_vn(r["scheduled_at"])
                    for r in existing_sched
                    if (r["account_id"] or r["platform"]) == acc["id"]
                }
                scheduled = next_golden_slot(acc, occupied)
                title, caption = build_channel_metadata(
                    job_title=job["title"], winner=job.get("winner"),
                    part_index=1, total_parts=1, cta_text=None,
                    language=job["language"], video_type=job["video_type"], account=acc,
                    creative=job.get("creative"),
                )
                tasks.append(db.create_publish_task(
                    job_id=job["id"], part_id=job["parts"][0]["id"],
                    platform=acc["platform"], account_id=acc["id"], account_name=acc["name"],
                    title=title, caption=caption, scheduled_at=scheduled, transaction=conn,
                    disclosure_enabled=disc_enabled, disclosure=disclosure,
                ))
        conn.execute("""UPDATE jobs SET status='APPROVED',qa_report_json=?,updated_at=? WHERE id=?""",
                     (json.dumps(qa, ensure_ascii=False), db.utc_now(), job["id"]))
    pipeline._refresh_batch_status(job["batch_id"])
    return {"ok": True, "scheduled_tasks": len(tasks), "tasks": tasks}
