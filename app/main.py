from __future__ import annotations

import json
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import auth, db, pipeline
from app.agents.antigravity_bridge import get_antigravity_bridge_status
from app.agents.coder import build_external_video_prompt
from app.config import APP_AUTH_ENABLED, CREDENTIALS_DIR, DATA_DIR, INBOX_DIR, RAW_IMPORTS_DIR, STAGING_DIR
from app.integrations.gdrive import authorize_gdrive_oauth, test_gdrive_connection

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    pipeline.start_scheduler()
    yield


app = FastAPI(title="VideoGen Studio — Autonomous Short-Video Pipeline", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/media", StaticFiles(directory=str(DATA_DIR)), name="media")


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    public_paths = ("/login", "/api/auth/login", "/api/auth/logout", "/api/health")
    if path.startswith("/static/") or path in public_paths:
        return await call_next(request)

    ident = auth.get_request_identity(request)
    if ident is None:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        return RedirectResponse(url="/login", status_code=302)
    return await call_next(request)


def _to_media_url(abs_path: str | None) -> str | None:
    if not abs_path:
        return None
    p = Path(abs_path)
    if not p.exists():
        return None
    try:
        rel = p.resolve().relative_to(DATA_DIR.resolve())
        return "/media/" + rel.as_posix()
    except Exception:
        return None


def _decorate_job(j: dict[str, Any]) -> dict[str, Any]:
    j["image_urls"] = [_to_media_url(p) for p in j.get("image_paths", []) if _to_media_url(p)]
    j["qa_sheet_url"] = _to_media_url(j.get("qa_sheet_path"))
    for p in j.get("parts", []):
        fp = p.get("file_path")
        has_local = bool(fp and Path(fp).exists())
        p["video_url"] = f"/api/parts/{p['id']}/stream" if has_local else None
        fid = p.get("gdrive_file_id")
        p["drive_embed_url"] = f"https://drive.google.com/file/d/{fid}/preview" if fid else None
    return j


@app.get("/api/parts/{part_id}/stream")
def api_stream_part(part_id: str):
    with db.get_conn() as conn:
        row = conn.execute("SELECT file_path FROM video_parts WHERE id = ?", (part_id,)).fetchone()
    if not row or not row["file_path"] or not Path(row["file_path"]).exists():
        raise HTTPException(404, "Preview video not found")
    return FileResponse(row["file_path"], media_type="video/mp4")


@app.get("/api/health")
def api_health():
    return {"ok": True, "auth_enabled": APP_AUTH_ENABLED}


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return (STATIC_DIR / "login.html").read_text(encoding="utf-8")


class LoginReq(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def api_login(req: LoginReq):
    if not auth.check_credentials(req.username, req.password):
        raise HTTPException(401, "Sai tài khoản hoặc mật khẩu")
    cookie_val = auth.issue_session_cookie(req.username)
    bearer_val = auth.issue_worker_token(req.username)
    resp = JSONResponse({"ok": True, "username": req.username, "token": bearer_val})
    resp.set_cookie(
        auth.SESSION_COOKIE,
        cookie_val,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 30,
    )
    return resp


@app.post("/api/auth/logout")
def api_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


# --- Batches ---

class BatchCreateReq(BaseModel):
    name: str


@app.get("/api/batches")
def api_list_batches():
    return {"batches": db.list_batches()}


@app.post("/api/batches")
def api_create_batch(req: BatchCreateReq):
    if not req.name.strip():
        raise HTTPException(400, "Batch name required")
    return db.create_batch(req.name.strip())


@app.post("/api/batches/{batch_id}/run")
def api_run_batch(batch_id: str):
    batch = db.get_batch(batch_id)
    if not batch:
        raise HTTPException(404, "Batch not found")
    res = pipeline.run_batch_async(batch_id)
    res["batch_id"] = batch_id
    return res


@app.post("/api/batches/{batch_id}/demo-test")
def api_demo_test(batch_id: str, max_part_sec: int = 16):
    batch = db.get_batch(batch_id)
    if not batch:
        raise HTTPException(404, "Batch not found")
    job = pipeline.run_demo_self_test(batch_id, max_part_sec=max_part_sec)
    return _decorate_job(job)


# --- Jobs ---

@app.get("/api/jobs")
def api_list_jobs(batch_id: str | None = None, status: str | None = None):
    jobs = [_decorate_job(j) for j in db.list_jobs(batch_id=batch_id, status=status)]
    return {"jobs": jobs}


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return _decorate_job(job)


@app.post("/api/jobs")
async def api_create_job(
    batch_id: str = Form(...),
    title: str = Form(...),
    brief: str = Form(...),
    max_part_sec: int = Form(45),
    source_mode: str = Form("auto_code"),
    platforms_json: str = Form('["youtube_shorts","tiktok"]'),
    images: list[UploadFile] = File(default=[]),
):
    if not db.get_batch(batch_id):
        raise HTTPException(404, "Batch not found")
    try:
        platforms = json.loads(platforms_json)
    except Exception:
        platforms = ["youtube_shorts", "tiktok"]

    saved_paths: list[str] = []
    job_inbox = INBOX_DIR / batch_id / db.new_id("assets")
    job_inbox.mkdir(parents=True, exist_ok=True)
    for idx, up in enumerate(images):
        if not up.filename:
            continue
        ext = Path(up.filename).suffix or ".png"
        dest = job_inbox / f"ref_{idx + 1}{ext}"
        with dest.open("wb") as f:
            shutil.copyfileobj(up.file, f)
        saved_paths.append(str(dest))

    mode = "external_dropin" if source_mode == "external_dropin" else "auto_code"
    ext_prompt = build_external_video_prompt(title.strip(), brief.strip(), int(max_part_sec))

    job = db.create_job(
        batch_id=batch_id,
        title=title.strip(),
        brief=brief.strip(),
        image_paths=saved_paths,
        platforms=platforms,
        max_part_sec=max(15, min(90, int(max_part_sec))),
        source_mode=mode,
        external_prompt=ext_prompt,
    )
    return _decorate_job(job)


@app.post("/api/jobs/{job_id}/upload-raw-video")
async def api_upload_raw_video(
    job_id: str,
    winner_name: str = Form(""),
    video: UploadFile = File(...),
):
    if not db.get_job(job_id):
        raise HTTPException(404, "Job not found")
    ext = Path(video.filename or "clip.mp4").suffix or ".mp4"
    dest_dir = RAW_IMPORTS_DIR / "_uploaded"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{job_id}_{db.new_id('raw')}{ext}"
    with dest.open("wb") as f:
        shutil.copyfileobj(video.file, f)

    pipeline.run_raw_dropin_async(job_id, str(dest), winner_name=winner_name.strip() or None)
    return {"ok": True, "job_id": job_id, "saved_path": str(dest)}


class RegenReq(BaseModel):
    note: str | None = None


@app.post("/api/jobs/{job_id}/run")
def api_run_job(job_id: str, req: RegenReq | None = None):
    if not db.get_job(job_id):
        raise HTTPException(404, "Job not found")
    res = pipeline.run_job_async(job_id, note=req.note if req else None)
    res["job_id"] = job_id
    return res


class ApproveReq(BaseModel):
    platforms: list[str] | None = None


@app.post("/api/jobs/{job_id}/approve")
def api_approve_job(job_id: str, req: ApproveReq | None = None):
    try:
        tasks = pipeline.approve_job_and_schedule(job_id, platforms=req.platforms if req else None)
        return {"ok": True, "scheduled_tasks": len(tasks), "tasks": tasks}
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.post("/api/jobs/{job_id}/reject")
def api_reject_job(job_id: str):
    if not db.get_job(job_id):
        raise HTTPException(404, "Job not found")
    pipeline.reject_job(job_id)
    return {"ok": True}


# --- Publish Queue ---

@app.get("/api/publish-tasks")
def api_list_publish_tasks(status: str | None = None):
    tasks = db.list_publish_tasks(status=status)
    for t in tasks:
        t["video_url"] = _to_media_url(t.get("file_path"))
    return {"tasks": tasks}


@app.post("/api/publish-tasks/{task_id}/publish-now")
def api_publish_now(task_id: str):
    return pipeline.execute_publish_task(task_id)


# --- Settings & Credentials ---

@app.get("/api/settings")
def api_get_settings():
    s = db.get_settings()
    s["has_gemini_key"] = bool((s.get("gemini_api_key") or "").strip())
    s["antigravity_bridge"] = get_antigravity_bridge_status()
    s["raw_imports_dir"] = str(RAW_IMPORTS_DIR)
    s["schedule_prompt"] = (
        "Đọc và chạy skill d:\\video_gen\\.agents\\skills\\run-video-batch\\SKILL.md "
        "để xử lý toàn bộ job đang QUEUED trong d:\\video_gen\\pipeline.db, chấm QA và đồng bộ lên Google Drive."
    )
    s["has_gdrive_creds"] = Path(s.get("gdrive_credentials_path") or "").exists()
    s["has_gdrive_token"] = Path(s.get("gdrive_token_path") or "").exists()
    return s


@app.get("/api/antigravity/status")
def api_antigravity_status():
    return get_antigravity_bridge_status()


# --- Remote Worker Sync API (for Render Cloud <-> Local Antigravity /schedule Worker) ---

@app.get("/api/worker/queued")
def api_worker_queued(batch_id: str | None = None, job_id: str | None = None):
    settings = db.get_settings()
    if job_id:
        j = db.get_job(job_id)
        raw_jobs = [j] if j else []
    else:
        all_jobs = db.list_jobs(batch_id=batch_id)
        raw_jobs = [
            j for j in all_jobs
            if j.get("source_mode", "auto_code") == "auto_code"
            and j["status"] in ("QUEUED", "FAILED", "QA_FAILED", "REPAIRING")
        ]

    out = []
    for j in raw_jobs:
        dj = _decorate_job(j)
        batch = db.get_batch(j["batch_id"])
        out.append({
            "job_id": j["id"],
            "batch_id": j["batch_id"],
            "batch_name": batch["name"] if batch else j["batch_id"],
            "title": j["title"],
            "brief": j["brief"],
            "image_urls": dj["image_urls"],
            "max_part_sec": j["max_part_sec"],
            "status": j["status"],
            "attempt": j["attempt"],
            "user_note": j.get("user_note"),
        })

    return {
        "count": len(out),
        "settings": {
            "min_qa_score": settings.get("min_qa_score", 80),
            "max_repair_rounds": settings.get("max_repair_rounds", 2),
            "cta_pool": settings.get("cta_pool"),
            "gdrive_enabled": settings.get("gdrive_enabled", True),
            "gdrive_folder_id": settings.get("gdrive_folder_id", ""),
        },
        "jobs": out,
    }


class WorkerStatusReq(BaseModel):
    status: str
    stage: str | None = None
    msg: str = ""


@app.post("/api/worker/jobs/{job_id}/status")
def api_worker_status(job_id: str, req: WorkerStatusReq):
    j = db.get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found")
    patch: dict[str, Any] = {"status": req.status}
    if req.status == "FAILED" and req.msg:
        patch["error_message"] = req.msg
    elif req.status in ("CODING", "RENDERING", "QA_REVIEW", "UPLOADING_GDRIVE", "PENDING_APPROVAL"):
        patch["error_message"] = None
    db.update_job(job_id, **patch)
    if req.msg:
        db.append_job_log(job_id, req.stage or req.status, req.msg)
    pipeline._refresh_batch_status(j["batch_id"])
    return {"ok": True, "job_id": job_id, "status": req.status}


@app.post("/api/worker/jobs/{job_id}/qa-sheet")
async def api_worker_upload_qa_sheet(job_id: str, file: UploadFile = File(...)):
    j = db.get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found")
    job_dir = STAGING_DIR / j["batch_id"] / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dest = job_dir / "qa_sheet.jpg"
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    db.update_job(job_id, qa_sheet_path=str(dest))
    return {"ok": True, "qa_sheet_url": _to_media_url(str(dest))}


class WorkerCompleteReq(BaseModel):
    winner: str | None = None
    seed: int | None = None
    total_duration: float = 0.0
    qa_score: int = 85
    qa_passed: bool = True
    qa_report: dict[str, Any] | None = None
    gdrive_folder_url: str | None = None
    parts: list[dict[str, Any]] = []


@app.post("/api/worker/jobs/{job_id}/parts/{part_index}/video")
async def api_worker_upload_part_video(
    job_id: str,
    part_index: int,
    file: UploadFile = File(...),
):
    j = db.get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found")
    job_dir = STAGING_DIR / j["batch_id"] / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dest = job_dir / f"part_{part_index}.mp4"
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE video_parts SET file_path = ? WHERE job_id = ? AND part_index = ?",
            (str(dest), job_id, part_index),
        )
        row = conn.execute(
            "SELECT id FROM video_parts WHERE job_id = ? AND part_index = ?",
            (job_id, part_index),
        ).fetchone()
    pid = row["id"] if row else ""
    return {"ok": True, "part_id": pid, "video_url": f"/api/parts/{pid}/stream" if pid else None}


@app.post("/api/worker/jobs/{job_id}/complete")
def api_worker_complete(job_id: str, req: WorkerCompleteReq):
    j = db.get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found")

    normalized_parts = []
    for p in req.parts:
        normalized_parts.append({
            "part_index": int(p["part_index"]),
            "total_parts": int(p["total_parts"]),
            "file_path": p.get("file_path") or "",
            "duration": float(p.get("duration") or 0.0),
            "has_cta": bool(p.get("has_cta", False)),
            "cta_text": p.get("cta_text"),
            "is_final": bool(p.get("is_final", False)),
            "gdrive_file_id": p.get("gdrive_file_id"),
            "gdrive_web_link": p.get("gdrive_web_link"),
        })
    if normalized_parts:
        db.replace_video_parts(job_id, normalized_parts)

    new_status = "PENDING_APPROVAL" if req.qa_passed else "QA_FAILED"
    db.update_job(
        job_id,
        status=new_status,
        attempt=int(j.get("attempt") or 0) + 1,
        seed=req.seed,
        winner=req.winner,
        total_duration=req.total_duration,
        num_parts=len(normalized_parts),
        qa_score=req.qa_score,
        qa_passed=1 if req.qa_passed else 0,
        qa_report=req.qa_report,
        gdrive_folder_url=req.gdrive_folder_url,
        error_message=None if req.qa_passed else "QA không đạt ngưỡng tối thiểu",
    )
    db.append_job_log(
        job_id,
        "SYNC",
        f"Remote worker synced: {len(normalized_parts)} part(s), Winner={req.winner}, QA={req.qa_score}/100, Drive={req.gdrive_folder_url or 'local'}",
    )
    pipeline._refresh_batch_status(j["batch_id"])
    return {"ok": True, "job_id": job_id, "status": new_status}


@app.post("/api/settings")
def api_update_settings(patch: dict[str, Any]):
    updated = db.update_settings(patch)
    pipeline.sync_schedule_from_settings()
    return updated


@app.post("/api/credentials/upload")
async def api_upload_credential(
    kind: str = Form(...),  # gdrive | youtube
    file: UploadFile = File(...),
):
    if kind not in ("gdrive", "youtube"):
        raise HTTPException(400, "Invalid credential kind")
    dest = CREDENTIALS_DIR / (
        "gdrive_client_secret.json" if kind == "gdrive" else "youtube_client_secret.json"
    )
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    key = "gdrive_credentials_path" if kind == "gdrive" else "youtube_client_secret_path"
    db.update_settings({key: str(dest)})
    return {"ok": True, "path": str(dest)}


@app.post("/api/gdrive/authorize")
def api_gdrive_authorize():
    try:
        return authorize_gdrive_oauth(db.get_settings())
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/gdrive/test")
def api_gdrive_test():
    try:
        return test_gdrive_connection(db.get_settings())
    except Exception as exc:
        raise HTTPException(400, str(exc))
