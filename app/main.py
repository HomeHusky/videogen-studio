from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import json
import mimetypes
import shutil
import socket
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from app import auth, creative, db, muse, pipeline
from app.agents.antigravity_bridge import get_antigravity_bridge_status
from app.agents.coder import build_external_video_prompt
from app.config import (
    APP_AUTH_ENABLED,
    CREDENTIALS_DIR,
    DATA_DIR,
    INBOX_DIR,
    PUBLIC_APP_URL,
    RAW_IMPORTS_DIR,
    STAGING_DIR,
    WORKER_API_TOKEN,
)
from app.integrations import muse_drive
from app.integrations.gdrive import authorize_gdrive_oauth, test_gdrive_connection
from app.integrations.notifier import notify_job_ready, send_messenger_message, send_test_notification
from app import director
from app import scout_api
from app.recap import router as recap_router
from app.integrations.tts import VOICE_CATALOG, list_elevenlabs_voices, synthesize_speech
from app.memory import _classify_scope, _has_semantic_conflict, consolidate_feedbacks, detect_active_rule_conflicts

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)


def _assert_no_memory_conflicts(allow_conflicts: bool = False) -> None:
    if allow_conflicts:
        return
    conflicts = detect_active_rule_conflicts()
    if conflicts:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Phát hiện quy tắc Memory đang bật bị mâu thuẫn; hãy xử lý trước khi đưa job vào hàng chờ.",
                "conflicts": conflicts,
            },
        )


def _merge_form_creative_payload(
    *,
    brief: str,
    max_part_sec: int | None,
    duration_mode: str | None,
    duration_target_seconds: int | None,
    duration_min_seconds: int | None,
    duration_max_seconds: int | None,
    source_clip_budget: int | None,
    regeneration_budget: int | None,
    allow_trim: bool | None,
    creative_freedom: str | None,
    creative_spec_json: str | None,
    existing_job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if existing_job:
        if isinstance(existing_job.get("creative_spec"), dict):
            raw.update(existing_job["creative_spec"])
        for k in (
            "duration_mode",
            "duration_target_seconds",
            "duration_min_seconds",
            "duration_max_seconds",
            "source_clip_budget",
            "regeneration_budget",
            "allow_trim",
            "creative_freedom",
        ):
            if existing_job.get(k) is not None:
                raw[k] = existing_job[k]
    if creative_spec_json:
        try:
            parsed = json.loads(creative_spec_json)
            if not isinstance(parsed, dict):
                raise ValueError("creative_spec_json must be a JSON object")
            raw.update(parsed)
        except Exception as exc:
            raise HTTPException(422, f"creative_spec_json không hợp lệ: {exc}") from exc
    raw["brief"] = brief
    if max_part_sec is not None:
        raw["max_part_sec"] = max_part_sec
    if duration_mode is not None:
        raw["duration_mode"] = duration_mode
    if duration_target_seconds is not None:
        raw["duration_target_seconds"] = duration_target_seconds
    if duration_min_seconds is not None:
        raw["duration_min_seconds"] = duration_min_seconds
    if duration_max_seconds is not None:
        raw["duration_max_seconds"] = duration_max_seconds
    if source_clip_budget is not None:
        raw["source_clip_budget"] = source_clip_budget
    if regeneration_budget is not None:
        raw["regeneration_budget"] = regeneration_budget
    if allow_trim is not None:
        raw["allow_trim"] = allow_trim
    if creative_freedom is not None:
        raw["creative_freedom"] = creative_freedom
    return raw


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    pipeline.start_scheduler()
    from app import eclipse_batch
    try:
        eclipse_batch.on_deploy()
    except Exception:
        import logging
        logging.exception("Eclipse order could not be initialized")
    yield


app = FastAPI(title="HusVeo — Autonomous Short-Video Studio", lifespan=lifespan)
app.include_router(recap_router)
app.include_router(scout_api.router)
app.include_router(director.router)
app.include_router(muse.router)
app.include_router(muse_drive.router)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/media", StaticFiles(directory=str(DATA_DIR)), name="media")


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    public_paths = (
        "/login",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/health",
        *muse.CONNECTOR_PATHS,
        "/api/webhooks/messenger",
        "/api/intake/openapi.json",
    )
    if path.startswith("/static/") or path in public_paths or muse.is_connector_path(path):
        resp = await call_next(request)
        if path.startswith("/static/") and path.endswith((".js", ".css", ".html")):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    ident = auth.get_request_identity(request)
    if ident is None:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        return RedirectResponse(url="/login", status_code=302)
    return await call_next(request)


def _persist_image_bytes(
    raw_bytes: bytes,
    filename: str = "image.jpg",
    kind: str = "ref_image",
    job_id: str | None = None,
    max_side: int = 1440,
    require_jpeg: bool = False,
) -> str:
    """
    Compress image cleanly to <= 1440px JPEG and persist in DB (`media_blobs`) so
    thumbnails, reference images, and QA sheets survive Render ephemeral disk wipes forever.
    """
    mime = "image/jpeg"
    ext = ".jpg"
    out_bytes = raw_bytes
    try:
        im = Image.open(io.BytesIO(raw_bytes))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        elif im.mode == "L":
            im = im.convert("RGB")
        if max(im.size) > max_side:
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=88, optimize=True)
        out_bytes = buf.getvalue()
    except Exception:
        if require_jpeg:
            raise HTTPException(400, "Ảnh tham chiếu không hợp lệ") from None
        ext = Path(filename).suffix.lower() or ".png"
        mime = mimetypes.guess_type(filename)[0] or "image/png"
    b64 = base64.b64encode(out_bytes).decode("ascii")
    bid = db.save_media_blob(
        data_b64=b64,
        filename=Path(filename).stem + ext,
        mime_type=mime,
        kind=kind,
        job_id=job_id,
    )
    return f"db://{bid}{ext}"


def _to_media_url(abs_path: str | None) -> str | None:
    if not abs_path:
        return None
    if abs_path.startswith("db://"):
        return "/api/media/" + abs_path[5:]
    p = Path(abs_path)
    if not p.exists():
        return None
    try:
        rel = p.resolve().relative_to(DATA_DIR.resolve())
        return "/media/" + rel.as_posix()
    except Exception:
        return None


@app.get("/api/media/{blob_key}")
def api_get_media_blob(blob_key: str):
    blob_id = blob_key.split(".", 1)[0]
    row = db.get_media_blob(blob_id)
    if not row:
        raise HTTPException(404, "Media not found")
    try:
        raw = base64.b64decode(row["data_b64"])
    except Exception:
        raise HTTPException(500, "Corrupt media blob")
    return Response(
        content=raw,
        media_type=row.get("mime_type") or "image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


# Real-time in-memory preview sync progress: key = f"{job_id}:{part_index}"
PREVIEW_SYNC_STATE: dict[str, dict[str, Any]] = {}


def _set_sync_progress(job_id: str, part_index: int, pct: int, stage: str) -> None:
    key = f"{job_id}:{part_index}"
    PREVIEW_SYNC_STATE[key] = {
        "pct": max(0, min(100, int(pct))),
        "stage": stage,
        "updated_at": time.time(),
    }


def _get_sync_progress(job_id: str, part_index: int, has_local: bool) -> tuple[int, str, bool]:
    if has_local:
        return 100, "Sẵn sàng", False
    st = PREVIEW_SYNC_STATE.get(f"{job_id}:{part_index}")
    if st and (time.time() - float(st.get("updated_at", 0))) < 90.0:
        pct = int(st.get("pct", 0))
        return pct, str(st.get("stage") or "Đang đồng bộ preview..."), pct < 100
    return 0, "Đang chờ PC đồng bộ preview...", False


def _is_part_playable(fp: str | None) -> bool:
    if not fp:
        return False
    if fp.startswith("db://"):
        return True
    return Path(fp).exists()


def _decorate_job(j: dict[str, Any]) -> dict[str, Any]:
    j["image_urls"] = [_to_media_url(p) for p in j.get("image_paths", []) if _to_media_url(p)]
    j["qa_sheet_url"] = _to_media_url(j.get("qa_sheet_path"))
    vc = j.get("voice_config") if isinstance(j.get("voice_config"), dict) else {}
    j["voice_audio_url"] = _to_media_url(vc.get("voice_audio_path"))
    for p in j.get("parts", []):
        fp = p.get("file_path")
        has_local = _is_part_playable(fp)
        fid = p.get("gdrive_file_id")
        drive_preview = fid and j.get("source_mode") in ("muse_hook", "scout")
        p["video_url"] = f"/api/parts/{p['id']}/stream" if has_local or drive_preview else None
        if drive_preview and j["source_mode"] == "muse_hook":
            j["poster_url"] = f"/api/parts/{p['id']}/poster"
        p["drive_embed_url"] = f"https://drive.google.com/file/d/{fid}/preview" if fid else None
        pct, stage, active = _get_sync_progress(j["id"], int(p.get("part_index") or 1), has_local or bool(drive_preview))
        p["sync_pct"] = pct
        p["sync_stage"] = stage
        p["sync_active"] = active
    return j


def _try_restore_part_from_gdrive(
    part_id: str,
    job_id: str,
    part_index: int,
    gdrive_file_id: str | None,
) -> Path | None:
    """
    Auto-restore a missing preview MP4 directly from Google Drive (authorized OAuth if configured,
    or anyone-with-link download), then persist into PostgreSQL media_blobs + local stream cache.
    """
    fid = (gdrive_file_id or "").strip()
    if not fid:
        return None
    cache_dir = STAGING_DIR / "_vcache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"gdrive_{part_id}.mp4"
    if cache_path.exists() and cache_path.stat().st_size > 2048:
        return cache_path

    raw_bytes: bytes | None = None
    # 1. Try authorized Google Drive API if server has OAuth/service-account creds
    try:
        from app.integrations.gdrive import _build_drive_service

        settings = db.get_settings()
        svc = _build_drive_service(settings)
        data = svc.files().get_media(fileId=fid).execute()
        if isinstance(data, (bytes, bytearray)) and b"ftyp" in data[:64]:
            raw_bytes = bytes(data)
    except Exception:
        raw_bytes = None

    # 2. Fallback: public/anyone-with-link Drive direct download
    if raw_bytes is None:
        try:
            r = httpx.get(
                f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t",
                follow_redirects=True,
                timeout=35.0,
            )
            if r.status_code == 200 and len(r.content) > 2048 and b"ftyp" in r.content[:64]:
                raw_bytes = r.content
        except Exception:
            raw_bytes = None

    if not raw_bytes:
        return None

    tmp = cache_dir / f"gdrive_{part_id}.mp4.tmp"
    tmp.write_bytes(raw_bytes)
    tmp.replace(cache_path)

    # Persist into PostgreSQL if <= 15 MB so Render restarts never lose it again
    if len(raw_bytes) <= 15 * 1024 * 1024:
        try:
            stored_ref = db.upsert_video_preview_blob(
                job_id, part_index, base64.b64encode(raw_bytes).decode("ascii")
            )
            with db.get_conn() as conn:
                conn.execute("UPDATE video_parts SET file_path = ? WHERE id = ?", (stored_ref, part_id))
        except Exception:
            pass
    return cache_path


@app.get("/api/parts/{part_id}/stream")
def api_stream_part(part_id: str, request: Request):
    with db.get_conn() as conn:
        row = conn.execute(
            """SELECT p.job_id, p.part_index, p.file_path, p.gdrive_file_id, j.source_mode, j.attempt
               FROM video_parts p JOIN jobs j ON j.id=p.job_id WHERE p.id = ?""",
            (part_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Preview video not found")
    fp = str(row["file_path"] or "")
    if row["source_mode"] == "scout":
        return muse_drive.preview(row["gdrive_file_id"], row["job_id"], request.headers.get("range"),
                                  digest=fp.removeprefix("sha256:"))
    if row["source_mode"] == "muse_hook" and row["gdrive_file_id"] and not _is_part_playable(fp):
        return muse_drive.preview(row["gdrive_file_id"], row["job_id"], request.headers.get("range"), version=row["attempt"])
    if fp.startswith("db://"):
        blob_key = fp[5:]
        blob_id = blob_key.split(".", 1)[0]
        cache_dir = STAGING_DIR / "_vcache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / f"{blob_id}.mp4"
        if not cache_path.exists() or cache_path.stat().st_size < 1024:
            blob = db.get_media_blob(blob_id)
            if blob and blob.get("data_b64"):
                tmp_cache = cache_dir / f"{blob_id}.mp4.tmp"
                tmp_cache.write_bytes(base64.b64decode(blob["data_b64"]))
                tmp_cache.replace(cache_path)
            else:
                if row["source_mode"] == "muse_hook" and row["gdrive_file_id"]:
                    return muse_drive.preview(row["gdrive_file_id"], row["job_id"], request.headers.get("range"), version=row["attempt"])
                restored = _try_restore_part_from_gdrive(
                    part_id, row["job_id"], int(row["part_index"] or 1), row.get("gdrive_file_id")
                )
                if restored:
                    return FileResponse(restored, media_type="video/mp4")
                raise HTTPException(404, "Preview video blob missing")
        return FileResponse(cache_path, media_type="video/mp4")
    if fp and Path(fp).exists():
        return FileResponse(fp, media_type="video/mp4")
    restored = _try_restore_part_from_gdrive(
        part_id, row["job_id"], int(row["part_index"] or 1), row.get("gdrive_file_id")
    )
    if restored:
        return FileResponse(restored, media_type="video/mp4")
    raise HTTPException(404, "Preview video not found")


@app.get("/api/health")
def api_health():
    import os
    return {
        "ok": True,
        "auth_enabled": APP_AUTH_ENABLED,
        "db": db.get_db_info(),
        "commit": (os.getenv("RENDER_GIT_COMMIT") or "")[:7] or None,
    }


@app.get("/login", response_class=HTMLResponse)
def login_page():
    html = (STATIC_DIR / "login.html").read_text(encoding="utf-8")
    css_v = _static_ver("styles.css")
    html = html.replace('href="/static/styles.css"', f'href="/static/styles.css?v={css_v}"')
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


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


_STATIC_VER_CACHE: dict[str, tuple[int, int, str]] = {}


def _static_ver(filename: str) -> str:
    p = STATIC_DIR / filename
    try:
        st = p.stat()
        cached = _STATIC_VER_CACHE.get(filename)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        h = hashlib.sha256(p.read_bytes()).hexdigest()[:10]
        _STATIC_VER_CACHE[filename] = (st.st_mtime_ns, st.st_size, h)
        return h
    except Exception:
        return "1"


@app.get("/", response_class=HTMLResponse)
def index():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css_v = _static_ver("styles.css")
    js_v = _static_ver("app.js")
    html = html.replace('href="/static/styles.css"', f'href="/static/styles.css?v={css_v}"')
    html = html.replace('src="/static/app.js"', f'src="/static/app.js?v={js_v}"')
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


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


@app.patch("/api/batches/{batch_id}")
def api_rename_batch(batch_id: str, req: BatchCreateReq):
    if not req.name.strip():
        raise HTTPException(400, "Tên batch không được để trống")
    updated = db.rename_batch(batch_id, req.name.strip())
    if not updated:
        raise HTTPException(404, "Batch not found")
    return updated


@app.delete("/api/batches/{batch_id}")
def api_delete_batch(batch_id: str):
    if not db.delete_batch(batch_id):
        raise HTTPException(404, "Batch not found")
    return {"ok": True, "batch_id": batch_id}


class RunBatchReq(BaseModel):
    agent_id: str = "any"


@app.post("/api/batches/{batch_id}/run")
def api_run_batch(batch_id: str, req: RunBatchReq | None = None):
    batch = db.get_batch(batch_id)
    if not batch:
        raise HTTPException(404, "Batch not found")
    res = pipeline.run_batch_async(batch_id, agent_id=(req.agent_id if req else "any"))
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
    genre: str = Form(""),
    storyboard: str = Form(""),
    narration: str = Form(""),
    batch_id: str = Form(...),
    title: str = Form(...),
    brief: str = Form(...),
    max_part_sec: int | None = Form(None),
    source_mode: str = Form("muse_hook"),
    source_provider: str = Form("muse_hook"),
    platforms_json: str = Form('["youtube_shorts","tiktok"]'),
    target_account_ids_json: str = Form("[]"),
    duration_mode: str | None = Form(None),
    duration_target_seconds: int | None = Form(None),
    duration_min_seconds: int | None = Form(None),
    duration_max_seconds: int | None = Form(None),
    source_clip_budget: int | None = Form(None),
    regeneration_budget: int | None = Form(None),
    allow_trim: bool | None = Form(None),
    creative_freedom: str | None = Form(None),
    creative_spec_json: str | None = Form(None),
    allow_rule_conflicts: bool = Form(False),
    images: list[UploadFile] = File(default=[]),
):
    if not db.get_batch(batch_id):
        raise HTTPException(404, "Batch not found")
    _assert_no_memory_conflicts(allow_conflicts=allow_rule_conflicts)
    try:
        platforms = json.loads(platforms_json)
    except Exception:
        platforms = ["youtube_shorts", "tiktok"]
    try:
        target_account_ids = json.loads(target_account_ids_json)
    except Exception:
        target_account_ids = []

    is_muse = source_provider == "muse_hook"
    if is_muse and (not title.strip() or not brief.strip()):
        raise HTTPException(400, "Muse cần tiêu đề và kịch bản.")

    raw_creative = _merge_form_creative_payload(
        brief=brief.strip(),
        max_part_sec=max_part_sec,
        duration_mode=duration_mode,
        duration_target_seconds=duration_target_seconds,
        duration_min_seconds=duration_min_seconds,
        duration_max_seconds=duration_max_seconds,
        source_clip_budget=source_clip_budget,
        regeneration_budget=regeneration_budget,
        allow_trim=allow_trim,
        creative_freedom=creative_freedom,
        creative_spec_json=creative_spec_json,
    )
    existing_for_dup = db.list_jobs() if raw_creative.get("creative") else None
    try:
        norm, warnings = creative.parse_and_validate_creative_payload(
            raw_creative,
            is_muse=is_muse,
            existing_jobs=existing_for_dup,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    effective_sec = norm["max_part_sec"]
    if is_muse and norm["duration_mode"] == "exact":
        effective_sec = muse.duration(effective_sec)
        if genre:
            if genre not in director.GENRES or effective_sec % 10:
                raise HTTPException(400, "Thể loại hoặc thời lượng không hợp lệ.")
            try:
                director.validate_cut(brief, narration.strip(), effective_sec)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

    if storyboard and (not is_muse or norm["duration_mode"] != "exact"):
        raise HTTPException(400, "Storyboard cần Muse và thời lượng cố định.")
    try:
        edit = director.edit_config(storyboard, genre, effective_sec, narration.strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    saved_paths: list[str] = []
    for idx, up in enumerate(images):
        if not up.filename:
            continue
        raw = await up.read()
        if not raw:
            continue
        saved_paths.append(_persist_image_bytes(
            raw, filename=up.filename, kind="ref_image", require_jpeg=is_muse
        ))

    src = db.get_video_source(source_provider)
    if is_muse:
        mode = "muse_hook"
    elif src and src.get("kind") == "flow_dropin":
        mode = "external_dropin"
    elif source_mode == "external_dropin":
        mode = "external_dropin"
    else:
        mode = "auto_code"

    final_sec = effective_sec if mode == "muse_hook" else max(15, min(90, int(effective_sec)))
    ext_prompt = build_external_video_prompt(title.strip(), brief.strip(), int(final_sec))

    job = db.create_job(
        batch_id=batch_id,
        title=title.strip(),
        brief=brief.strip(),
        image_paths=saved_paths,
        platforms=platforms,
        max_part_sec=final_sec,
        source_mode=mode,
        source_provider=source_provider,
        target_account_ids=target_account_ids,
        external_prompt=ext_prompt,
        duration_mode=norm["duration_mode"],
        duration_target_seconds=norm["duration_target_seconds"],
        duration_min_seconds=norm["duration_min_seconds"],
        duration_max_seconds=norm["duration_max_seconds"],
        source_clip_budget=norm["source_clip_budget"],
        regeneration_budget=norm["regeneration_budget"],
        allow_trim=norm["allow_trim"],
        creative_freedom=norm["creative_freedom"],
        creative_spec=norm["creative_spec"],
        creative_format=norm["creative_format"],
        series_id=norm["series_id"],
        experiment_id=norm["experiment_id"],
        parent_job_id=norm["parent_job_id"],
        voice_config=edit,
        voice_script=narration.strip() if genre else None,
        language="vi" if genre and narration.strip() else "en",
    )
    out = _decorate_job(job)
    if warnings:
        out["validation_warnings"] = warnings
    return out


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


# --- Voiceover Studio & TTS Endpoints (ElevenLabs & Local TTS · VI / EN) ---

class TTSPreviewReq(BaseModel):
    text: str
    language: str = "vi"
    tts_provider: str = "edge_tts"
    voice_id: str = ""
    speed: float = 1.0
    stability: float = 0.5
    similarity_boost: float = 0.75
    model_id: str = ""
    elevenlabs_api_key: str | None = None
    local_tts_url: str | None = None
    local_tts_api_key: str | None = None


@app.get("/api/tts/voices")
def api_tts_voices(request: Request, fetch_elevenlabs: bool = False):
    settings = db.get_settings()
    key = (request.headers.get("x-elevenlabs-key") or settings.get("elevenlabs_api_key") or "").strip()
    el_voices: list[dict[str, Any]] = []
    el_error: str | None = None
    if fetch_elevenlabs:
        if not key:
            el_error = "Chưa nhập ElevenLabs API Key."
        else:
            try:
                el_voices = list_elevenlabs_voices(key)
            except Exception as exc:
                el_error = str(exc)
    return {
        "catalog": VOICE_CATALOG,
        "has_elevenlabs_key": bool(key),
        "elevenlabs_voices": el_voices,
        "elevenlabs_error": el_error,
        "defaults": {
            "local_tts_mode": settings.get("local_tts_mode") or "edge_tts",
            "elevenlabs_model_id": settings.get("elevenlabs_model_id") or "eleven_multilingual_v2",
            "elevenlabs_voice_vi": settings.get("elevenlabs_voice_vi") or "EXAVITQu4vr4xnSDxMaL",
            "elevenlabs_voice_en": settings.get("elevenlabs_voice_en") or "pNInz6obpgDQGcFmaJgB",
            "local_tts_voice_vi": settings.get("local_tts_voice_vi") or "vi-VN-HoaiMyNeural",
            "local_tts_voice_en": settings.get("local_tts_voice_en") or "en-US-AndrewMultilingualNeural",
        },
    }


@app.post("/api/tts/preview")
def api_tts_preview(req: TTSPreviewReq):
    txt = (req.text or "").strip()
    if not txt:
        raise HTTPException(400, "Hãy nhập lời thoại để nghe thử giọng đọc.")
    # Limit preview length to keep response snappy
    snippet = txt[:900]
    lang = "vi" if str(req.language or "vi").lower().startswith("vi") else "en"
    settings = dict(db.get_settings())
    if req.elevenlabs_api_key:
        settings["elevenlabs_api_key"] = req.elevenlabs_api_key.strip()
    if req.local_tts_url:
        settings["local_tts_url"] = req.local_tts_url.strip()
    if req.local_tts_api_key:
        settings["local_tts_api_key"] = req.local_tts_api_key.strip()

    try:
        with tempfile.TemporaryDirectory(prefix="tts_prev_") as tmpdir:
            res = synthesize_speech(
                text=snippet,
                output_dir=Path(tmpdir),
                language=lang,
                tts_provider=req.tts_provider,
                voice_id=req.voice_id,
                settings=settings,
                speed=req.speed,
                stability=req.stability,
                similarity_boost=req.similarity_boost,
                model_id=req.model_id or str(settings.get("elevenlabs_model_id") or "eleven_multilingual_v2"),
                filename_stem="preview",
            )
            audio_bytes = res.audio_path.read_bytes()
    except Exception as exc:
        raise HTTPException(400, f"Lỗi tạo giọng đọc: {exc}")

    return Response(
        content=audio_bytes,
        media_type="audio/mpeg",
        headers={
            "X-Voice-Duration": f"{res.duration:.2f}",
            "X-Voice-Provider": res.provider,
            "X-Voice-Id": res.voice_id,
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/voice/jobs")
async def api_create_voice_job(
    muse_job_id: str = Form(""),
    muse_part_id: str = Form(""),
    batch_id: str = Form(...),
    title: str = Form(...),
    language: str = Form("vi"),
    voice_script: str = Form(...),
    brief: str = Form(""),
    visual_mode: str = Form("kenburns"),
    source_provider: str = Form("src_antigravity"),
    max_part_sec: int = Form(45),
    tts_provider: str = Form("edge_tts"),
    voice_id: str = Form(""),
    speed: float = Form(1.0),
    stability: float = Form(0.5),
    similarity_boost: float = Form(0.75),
    model_id: str = Form("eleven_multilingual_v2"),
    bgm_volume: float = Form(0.16),
    burn_subtitles: bool = Form(True),
    outro_text: str = Form(""),
    platforms_json: str = Form('["youtube_shorts","tiktok"]'),
    target_account_ids_json: str = Form("[]"),
    run_now: bool = Form(True),
    images: list[UploadFile] = File(default=[]),
    video: UploadFile | None = File(default=None),
):
    if not db.get_batch(batch_id):
        raise HTTPException(404, "Batch not found")
    clean_title = title.strip()
    clean_script = voice_script.strip()
    if not clean_title or not clean_script:
        raise HTTPException(400, "Tên video và lời thoại giọng đọc không được để trống.")

    lang = "vi" if str(language or "vi").lower().startswith("vi") else "en"
    vmode = (visual_mode or "kenburns").strip().lower()

    try:
        platforms = json.loads(platforms_json)
    except Exception:
        platforms = ["youtube_shorts", "tiktok"]
    try:
        target_account_ids = json.loads(target_account_ids_json)
    except Exception:
        target_account_ids = []

    saved_paths: list[str] = []
    for idx, up in enumerate(images):
        if not up or not up.filename:
            continue
        raw = await up.read()
        if not raw:
            continue
        saved_paths.append(
            _persist_image_bytes(raw, filename=up.filename or f"scene_{idx + 1}.jpg", kind="ref_image")
        )

    saved_video_path: str | None = None
    if video is not None and video.filename:
        ext = Path(video.filename).suffix or ".mp4"
        dest_dir = RAW_IMPORTS_DIR / "_voice_raw"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"vraw_{db.new_id('clip')}{ext}"
        with dest.open("wb") as f:
            shutil.copyfileobj(video.file, f)
        saved_video_path = str(dest)

    if vmode == "muse_master":
        master = db.get_job(muse_job_id)
        if not master or master["source_mode"] != "muse_hook" or len(master["parts"]) != 1:
            raise HTTPException(400, "Cần bản hình Muse đã dựng xong.")
        part = master["parts"][0]
        if str(part["id"]) != muse_part_id or not part.get("gdrive_file_id") or saved_video_path:
            raise HTTPException(409, "Bản hình đã thay đổi hoặc chưa có trên Drive. Chọn lại video.")
        max_part_sec = max(max_part_sec, int(master["max_part_sec"]) + 3)
    if vmode == "upload_video" and not saved_video_path:
        raise HTTPException(400, "Chế độ upload video cần tải lên file .mp4 gốc.")
    if vmode == "kenburns" and not saved_paths and not saved_video_path:
        raise HTTPException(400, "Chế độ Ken Burns từ ảnh cần tải lên ít nhất 1 ảnh minh họa.")

    voice_config = {
        "tts_provider": tts_provider.strip() or "edge_tts",
        "voice_id": voice_id.strip(),
        "speed": max(0.6, min(1.5, float(speed))),
        "stability": max(0.0, min(1.0, float(stability))),
        "similarity_boost": max(0.0, min(1.0, float(similarity_boost))),
        "model_id": model_id.strip() or "eleven_multilingual_v2",
        "bgm_volume": max(0.0, min(0.8, float(bgm_volume))),
        "burn_subtitles": bool(burn_subtitles),
        "outro_text": outro_text.strip(),
        "visual_mode": vmode,
    }

    visual_brief = (brief or "").strip() or clean_script
    if vmode == "muse_master":
        voice_config.update(master_job=master["id"], master_file=part["gdrive_file_id"],
                            master_attempt=master["attempt"])
    src_mode = "auto_code" if vmode == "cloud_agent" else "voiceover_direct"

    job = db.create_job(
        batch_id=batch_id,
        title=clean_title,
        brief=visual_brief,
        image_paths=saved_paths,
        platforms=platforms,
        max_part_sec=max(15, min(90, int(max_part_sec))),
        source_mode=src_mode,
        source_provider=source_provider if vmode in ("cloud_agent", "external_api") else "src_antigravity",
        target_account_ids=target_account_ids,
        external_prompt=visual_brief,
        video_type="voiceover",
        language=lang,
        voice_script=clean_script,
        voice_config=voice_config,
    )
    if saved_video_path:
        db.update_job(job["id"], raw_video_path=saved_video_path)

    dispatched = None
    if vmode != "cloud_agent" and run_now:
        dispatched = pipeline.run_voiceover_job_async(job["id"], raw_video_path=saved_video_path)

    fresh = db.get_job(job["id"]) or job
    res = _decorate_job(fresh)
    res["dispatched"] = dispatched
    return res


@app.post("/api/voice/jobs/{job_id}/dub")
async def api_voice_dub_job(
    job_id: str,
    language: str | None = Form(None),
    voice_script: str | None = Form(None),
    voice_config_json: str | None = Form(None),
    video: UploadFile | None = File(default=None),
):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")

    patch: dict[str, Any] = {"video_type": "voiceover"}
    if language:
        patch["language"] = "vi" if language.lower().startswith("vi") else "en"
    if voice_script is not None and voice_script.strip():
        patch["voice_script"] = voice_script.strip()
    if voice_config_json:
        try:
            new_vc = json.loads(voice_config_json)
            if isinstance(new_vc, dict):
                merged_vc = dict(job.get("voice_config") or {})
                merged_vc.update({k: v for k, v in new_vc.items() if not k.startswith("master_") and k != "visual_mode"})
                patch["voice_config"] = merged_vc
        except Exception:
            pass

    saved_video_path: str | None = None
    if video is not None and video.filename:
        ext = Path(video.filename).suffix or ".mp4"
        dest_dir = RAW_IMPORTS_DIR / "_voice_raw"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{job_id}_{db.new_id('clip')}{ext}"
        with dest.open("wb") as f:
            shutil.copyfileobj(video.file, f)
        saved_video_path = str(dest)
        patch["raw_video_path"] = saved_video_path

    db.update_job(job_id, **patch)
    dispatched = pipeline.run_voiceover_job_async(job_id, raw_video_path=saved_video_path)
    fresh = db.get_job(job_id) or job
    return {"ok": True, "job": _decorate_job(fresh), "dispatched": dispatched}


class RegenReq(BaseModel):
    note: str | None = None
    agent_id: str = "any"


@app.post("/api/jobs/{job_id}/run")
def api_run_job(job_id: str, req: RegenReq | None = None):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["source_mode"] == "scout":
        raise HTTPException(409, "Scout chạy trên máy dựng.")
    if job["source_mode"] == "muse_hook":
        raise HTTPException(409, "Muse nhận việc qua hook.")
    res = pipeline.run_job_async(
        job_id,
        note=req.note if req else None,
        agent_id=req.agent_id if req else "any",
    )
    res["job_id"] = job_id
    return res


class ApproveReq(BaseModel):
    version: int | None = None
    confirm_memory: bool = False
    platforms: list[str] | None = None
    account_ids: list[str] | None = None


@app.post("/api/jobs/{job_id}/approve")
def api_approve_job(job_id: str, req: ApproveReq | None = None):
    job = db.get_job(job_id)
    if job and job["source_mode"] == "scout":
        return scout_api.decide(job_id, "APPROVED")
    if job and job["source_mode"] == "muse_hook":
        return muse.approve(job, req)
    try:
        tasks = pipeline.approve_job_and_schedule(
            job_id,
            platforms=req.platforms if req else None,
            account_ids=req.account_ids if req else None,
        )
        return {"ok": True, "scheduled_tasks": len(tasks), "tasks": tasks}
    except ValueError as exc:
        raise HTTPException(404, str(exc))


class RevisionReq(BaseModel):
    feedback: str | None = ""
    run_now: bool = False
    agent_id: str = "any"


@app.post("/api/jobs/{job_id}/request-revision")
def api_request_revision(job_id: str, req: RevisionReq):
    """
    Mark a PENDING_APPROVAL video as 'Chưa đồng ý':
    - Appends versioned feedback to jobs.feedback_history (NEVER overwrites prior versions)
    - Records raw feedback into global Feedback Memory inbox
    - Returns job to QUEUED for the next hourly Cloud/PC render cycle (or runs immediately if run_now=True)
    """
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["source_mode"] == "scout":
        raise HTTPException(409, "Chọn chủ đề tiếp theo trong Scout.")
    fb_text = (req.feedback or "").strip()
    try:
        updated = db.append_job_feedback(job_id, fb_text, requeue=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Job not found")
    pipeline._refresh_batch_status(updated["batch_id"])
    dispatch_res: dict[str, Any] | None = None
    if req.run_now and updated["source_mode"] != "muse_hook":
        dispatch_res = pipeline.run_job_async(job_id, note=None, agent_id=req.agent_id or "any")
    return {
        "ok": True,
        "job": _decorate_job(updated),
        "requeued": True,
        "dispatch": dispatch_res,
    }


@app.post("/api/jobs/{job_id}/revise")
async def api_revise_job_with_edits(
    job_id: str,
    title: str = Form(...),
    brief: str = Form(...),
    feedback: str = Form(""),
    batch_id: str | None = Form(None),
    max_part_sec: int | None = Form(None),
    segment_sec: int | None = Form(None),
    keep_image_paths_json: str | None = Form(None),
    duration_mode: str | None = Form(None),
    duration_target_seconds: int | None = Form(None),
    duration_min_seconds: int | None = Form(None),
    duration_max_seconds: int | None = Form(None),
    source_clip_budget: int | None = Form(None),
    regeneration_budget: int | None = Form(None),
    allow_trim: bool | None = Form(None),
    creative_freedom: str | None = Form(None),
    creative_spec_json: str | None = Form(None),
    images: list[UploadFile] = File(default=[]),
):
    """
    Revision with full edits (title, multi-frame brief, duration, segment_sec, reference images, feedback):
    - Validates inputs BEFORE mutating job state
    - Archives previous Muse version & appends versioned feedback (and Memory inbox entry)
    - Applies all edits and returns job to QUEUED for the next Muse render version (v2+)
    """
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["source_mode"] == "scout":
        raise HTTPException(409, "Video Scout được quản lý ở mục Scout.")
    if not title.strip() or not brief.strip():
        raise HTTPException(400, "Tên và kịch bản không được để trống")

    is_muse = job["source_mode"] == "muse_hook"
    if is_muse and job["status"] != "PENDING_APPROVAL":
        raise HTTPException(409, "Video Muse không còn chờ duyệt.")

    raw_creative = _merge_form_creative_payload(
        brief=brief.strip(),
        max_part_sec=job["max_part_sec"] if max_part_sec is None else max_part_sec,
        duration_mode=duration_mode,
        duration_target_seconds=duration_target_seconds,
        duration_min_seconds=duration_min_seconds,
        duration_max_seconds=duration_max_seconds,
        source_clip_budget=source_clip_budget,
        regeneration_budget=regeneration_budget,
        allow_trim=allow_trim,
        creative_freedom=creative_freedom,
        creative_spec_json=creative_spec_json,
        existing_job=job,
    )
    try:
        norm, _warnings = creative.parse_and_validate_creative_payload(raw_creative, is_muse=is_muse)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    final_sec = (
        muse.duration(norm["max_part_sec"])
        if is_muse and norm["duration_mode"] == "exact"
        else (norm["max_part_sec"] if is_muse else max(15, min(90, int(norm["max_part_sec"]))))
    )
    old_batch_id = job["batch_id"]
    new_batch_id = (batch_id or "").strip() or old_batch_id
    if new_batch_id != old_batch_id and not db.get_batch(new_batch_id):
        raise HTTPException(404, "Batch mới không tồn tại")

    if keep_image_paths_json is not None:
        try:
            kept = json.loads(keep_image_paths_json)
            if not isinstance(kept, list):
                kept = list(job.get("image_paths") or [])
        except Exception:
            kept = list(job.get("image_paths") or [])
    else:
        kept = list(job.get("image_paths") or [])

    existing_set = set(job.get("image_paths") or [])
    final_paths = [p for p in kept if p in existing_set]
    for idx, up in enumerate(images):
        if not up.filename:
            continue
        raw = await up.read()
        if not raw:
            continue
        final_paths.append(
            _persist_image_bytes(
                raw,
                filename=up.filename or f"ref_rev_{idx + 1}.jpg",
                require_jpeg=is_muse,
                kind="ref_image",
                job_id=job_id,
            )
        )

    fb_text = (feedback or "").strip()
    try:
        updated = db.append_job_feedback(job_id, fb_text, requeue=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Job not found")

    patch: dict[str, Any] = {
        "title": title.strip(),
        "brief": brief.strip(),
        "batch_id": new_batch_id,
        "max_part_sec": final_sec,
        "image_paths": final_paths,
        "external_prompt": build_external_video_prompt(title.strip(), brief.strip(), int(final_sec)),
        "duration_mode": norm["duration_mode"],
        "duration_target_seconds": norm["duration_target_seconds"],
        "duration_min_seconds": norm["duration_min_seconds"],
        "duration_max_seconds": norm["duration_max_seconds"],
        "source_clip_budget": norm["source_clip_budget"],
        "regeneration_budget": norm["regeneration_budget"],
        "allow_trim": norm["allow_trim"],
        "creative_freedom": norm["creative_freedom"],
        "creative_spec": norm["creative_spec"],
        "creative_format": norm["creative_format"],
        "series_id": norm["series_id"],
        "experiment_id": norm["experiment_id"],
        "parent_job_id": norm["parent_job_id"],
    }
    if segment_sec is not None:
        patch["segment_sec"] = max(3, min(60, int(segment_sec)))
    db.update_job(job_id, **patch)
    db.append_job_log(job_id, "EDIT", f"Cập nhật kịch bản/ảnh & tạo bản v{max(1, int(updated.get('attempt') or 2))}")
    pipeline._refresh_batch_status(new_batch_id)
    if new_batch_id != old_batch_id:
        pipeline._refresh_batch_status(old_batch_id)
    fresh = db.get_job(job_id) or updated
    return {"ok": True, "job": _decorate_job(fresh), "requeued": True}


@app.post("/api/jobs/{job_id}/edit")
async def api_edit_job(
    job_id: str,
    title: str = Form(...),
    brief: str = Form(...),
    batch_id: str | None = Form(None),
    max_part_sec: int | None = Form(None),
    segment_sec: int | None = Form(None),
    source_provider: str | None = Form(None),
    keep_image_paths_json: str | None = Form(None),
    requeue: bool = Form(False),
    voice_script: str | None = Form(None),
    language: str | None = Form(None),
    voice_config_json: str | None = Form(None),
    duration_mode: str | None = Form(None),
    duration_target_seconds: int | None = Form(None),
    duration_min_seconds: int | None = Form(None),
    duration_max_seconds: int | None = Form(None),
    source_clip_budget: int | None = Form(None),
    regeneration_budget: int | None = Form(None),
    allow_trim: bool | None = Form(None),
    creative_freedom: str | None = Form(None),
    creative_spec_json: str | None = Form(None),
    images: list[UploadFile] = File(default=[]),
):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["source_mode"] == "scout":
        raise HTTPException(409, "Video Scout được quản lý ở mục Scout.")
    if not title.strip() or not brief.strip():
        raise HTTPException(400, "Tên và kịch bản không được để trống")

    is_muse = job["source_mode"] == "muse_hook"
    if is_muse:
        if job["status"] == "MUSE_RENDERING" or job.get("parts"):
            raise HTTPException(409, "Hãy tạo job mới để thay đổi video Muse đã nhận.")
        source_provider = None

    raw_creative = _merge_form_creative_payload(
        brief=brief.strip(),
        max_part_sec=job["max_part_sec"] if max_part_sec is None else max_part_sec,
        duration_mode=duration_mode,
        duration_target_seconds=duration_target_seconds,
        duration_min_seconds=duration_min_seconds,
        duration_max_seconds=duration_max_seconds,
        source_clip_budget=source_clip_budget,
        regeneration_budget=regeneration_budget,
        allow_trim=allow_trim,
        creative_freedom=creative_freedom,
        creative_spec_json=creative_spec_json,
        existing_job=job,
    )
    try:
        norm, _warnings = creative.parse_and_validate_creative_payload(raw_creative, is_muse=is_muse)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    if is_muse and norm["duration_mode"] == "exact":
        final_sec = muse.duration(norm["max_part_sec"])
    elif is_muse:
        final_sec = norm["max_part_sec"]
    else:
        final_sec = max(15, min(90, int(norm["max_part_sec"] if max_part_sec is not None else 45)))

    old_batch_id = job["batch_id"]
    new_batch_id = (batch_id or "").strip() or old_batch_id
    if new_batch_id != old_batch_id and not db.get_batch(new_batch_id):
        raise HTTPException(404, "Batch mới không tồn tại")

    if keep_image_paths_json is not None:
        try:
            kept = json.loads(keep_image_paths_json)
            if not isinstance(kept, list):
                kept = list(job.get("image_paths") or [])
        except Exception:
            kept = list(job.get("image_paths") or [])
    else:
        kept = list(job.get("image_paths") or [])

    # Only keep paths that already belonged to this job
    existing_set = set(job.get("image_paths") or [])
    final_paths = [p for p in kept if p in existing_set]

    for idx, up in enumerate(images):
        if not up.filename:
            continue
        raw = await up.read()
        if not raw:
            continue
        final_paths.append(
            _persist_image_bytes(
                raw,
                filename=up.filename or f"ref_edit_{idx + 1}.jpg",
                require_jpeg=is_muse,
                kind="ref_image",
                job_id=job_id,
            )
        )

    patch: dict[str, Any] = {
        "title": title.strip(),
        "brief": brief.strip(),
        "batch_id": new_batch_id,
        "max_part_sec": final_sec,
        "image_paths": final_paths,
        "external_prompt": build_external_video_prompt(title.strip(), brief.strip(), int(final_sec)),
        "duration_mode": norm["duration_mode"],
        "duration_target_seconds": norm["duration_target_seconds"],
        "duration_min_seconds": norm["duration_min_seconds"],
        "duration_max_seconds": norm["duration_max_seconds"],
        "source_clip_budget": norm["source_clip_budget"],
        "regeneration_budget": norm["regeneration_budget"],
        "allow_trim": norm["allow_trim"],
        "creative_freedom": norm["creative_freedom"],
        "creative_spec": norm["creative_spec"],
        "creative_format": norm["creative_format"],
        "series_id": norm["series_id"],
        "experiment_id": norm["experiment_id"],
        "parent_job_id": norm["parent_job_id"],
    }
    if segment_sec is not None:
        patch["segment_sec"] = max(3, min(60, int(segment_sec)))
    if voice_script is not None:
        patch["voice_script"] = voice_script.strip()
    if language is not None and language.strip():
        patch["language"] = "vi" if language.strip().lower().startswith("vi") else "en"
    if voice_config_json:
        try:
            vc_patch = json.loads(voice_config_json)
            if isinstance(vc_patch, dict):
                merged_vc = dict(job.get("voice_config") or {})
                merged_vc.update({k: v for k, v in vc_patch.items() if not k.startswith("master_") and k != "visual_mode"})
                patch["voice_config"] = merged_vc
        except Exception:
            pass
    if source_provider:
        patch["source_provider"] = source_provider
        src = db.get_video_source(source_provider)
        if job.get("video_type") != "voiceover":
            patch["source_mode"] = "external_dropin" if (src and src.get("kind") == "flow_dropin") else "auto_code"
    if requeue:
        patch["status"] = "QUEUED"
        patch["claimed_by"] = None
        patch["lease_until"] = None
        patch["error_message"] = None
        patch["muse_retry_count"] = 0
        patch["muse_retry_after"] = None

    db.update_job(job_id, **patch)
    db.append_job_log(job_id, "EDIT", f"Cập nhật ý tưởng '{title.strip()}'" + (" & đưa lại hàng chờ" if requeue else ""))
    pipeline._refresh_batch_status(new_batch_id)
    if new_batch_id != old_batch_id:
        pipeline._refresh_batch_status(old_batch_id)
    fresh = db.get_job(job_id)
    assert fresh is not None
    return _decorate_job(fresh)


@app.post("/api/jobs/{job_id}/requeue")
def api_requeue_job(job_id: str):
    job = db.get_job(job_id)
    if job and job["source_mode"] == "scout":
        raise HTTPException(409, "Scout chạy trên máy dựng.")
    if not job:
        raise HTTPException(404, "Job not found")
    if job["source_mode"] == "muse_hook" and (job.get("parts") or job["status"] == "MUSE_RENDERING"):
        raise HTTPException(409, "Job Muse đang chạy hoặc đã có video.")
    db.update_job(
        job_id,
        status="QUEUED",
        claimed_by=None,
        lease_until=None,
        error_message=None,
        muse_retry_count=0,
        muse_retry_after=None,
    )
    db.append_job_log(job_id, "QUEUE", "Đưa vào hàng chờ render tự động lượt giờ chẵn tiếp theo.")
    pipeline._refresh_batch_status(job["batch_id"])
    fresh = db.get_job(job_id)
    return {"ok": True, "job": _decorate_job(fresh) if fresh else None}


class BulkDeleteJobsReq(BaseModel):
    job_ids: list[str] = Field(min_length=1, max_length=200)


@app.post("/api/jobs/bulk-delete")
def api_bulk_delete_jobs(req: BulkDeleteJobsReq):
    ids = list(dict.fromkeys(req.job_ids))
    deleted = 0
    batch_ids: set[str] = set()
    for jid in ids:
        bid = db.delete_job(jid)
        if bid:
            deleted += 1
            batch_ids.add(bid)
    for bid in batch_ids:
        pipeline._refresh_batch_status(bid)
    return {"ok": True, "deleted": deleted}


@app.delete("/api/jobs/{job_id}")
def api_delete_job(job_id: str):
    bid = db.delete_job(job_id)
    if not bid:
        raise HTTPException(404, "Job not found")
    pipeline._refresh_batch_status(bid)
    return {"ok": True, "job_id": job_id}


@app.post("/api/jobs/{job_id}/reject")
def api_reject_job(job_id: str):
    job = db.get_job(job_id)
    if job and job["source_mode"] == "scout":
        return scout_api.decide(job_id, "REJECTED")
    if not job:
        raise HTTPException(404, "Job not found")
    if job["source_mode"] == "muse_hook":
        with db.get_conn(immediate=True) as conn:
            changed = conn.execute("UPDATE jobs SET status='REJECTED',updated_at=? WHERE id=? AND status='PENDING_APPROVAL'",
                                   (db.utc_now(), job_id))
            if not changed.rowcount:
                raise HTTPException(409, "Job không còn chờ duyệt.")
        pipeline._refresh_batch_status(job["batch_id"])
        return {"ok": True}
    pipeline.reject_job(job_id)
    return {"ok": True}


# --- Publish Queue ---

@app.get("/api/publish-tasks")
def api_list_publish_tasks(status: str | None = None):
    from app.integrations.publisher import has_auto_publish_creds

    tasks = db.list_publish_tasks(status=status)
    settings = db.get_settings()
    for t in tasks:
        fp = t.get("file_path") or ""
        t["video_url"] = f"/api/parts/{t['part_id']}/stream" if _is_part_playable(fp) or (t["source_mode"] == "muse_hook" and t.get("gdrive_file_id")) else None
        raw_imgs = t.pop("job_image_paths_json", "[]") or "[]"
        qa_path = t.pop("job_qa_sheet_path", None)
        thumb_url = None
        try:
            for p in json.loads(raw_imgs):
                u = _to_media_url(p)
                if u:
                    thumb_url = u
                    break
        except Exception:
            pass
        if not thumb_url:
            thumb_url = _to_media_url(qa_path)
        if not thumb_url and t.get("source_mode") == "muse_hook" and t.get("gdrive_file_id"):
            thumb_url = f"/api/parts/{t['part_id']}/poster"
        t["thumb_url"] = thumb_url
        t["qa_sheet_url"] = _to_media_url(qa_path)
        t["auto_publish_ready"] = has_auto_publish_creds(t, settings)
    return {"tasks": tasks}


class UpdatePublishTaskReq(BaseModel):
    title: str | None = Field(None, max_length=200)
    caption: str | None = Field(None, max_length=4000)
    scheduled_at: str | None = Field(None, max_length=64)
    account_id: str | None = None
    platform: str | None = Field(None, max_length=64)
    reset_status: bool = False


@app.patch("/api/publish-tasks/{task_id}")
def api_update_publish_task(task_id: str, req: UpdatePublishTaskReq):
    task = db.get_publish_task(task_id)
    if not task:
        raise HTTPException(404, "Publish task not found")
    if task["status"] == "PUBLISHED":
        raise HTTPException(409, "Không thể sửa bài đã đăng.")
    patch: dict[str, Any] = {}
    if req.title is not None:
        title = req.title.strip()
        if not title:
            raise HTTPException(422, "Tiêu đề không được để trống.")
        patch["title"] = title
    if req.caption is not None:
        patch["caption"] = req.caption.strip()
    if req.scheduled_at is not None and req.scheduled_at.strip():
        raw_dt = req.scheduled_at.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw_dt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=7)))
            patch["scheduled_at"] = dt.astimezone(timezone.utc).isoformat()
        except ValueError:
            raise HTTPException(422, "Định dạng giờ đăng không hợp lệ.")
    if req.account_id is not None:
        aid = req.account_id.strip()
        if aid:
            acc = db.get_social_account(aid)
            if not acc or not acc.get("active"):
                raise HTTPException(404, "Kênh đăng không tồn tại hoặc đã tắt.")
            patch["account_id"] = acc["id"]
            patch["account_name"] = acc["name"]
            patch["platform"] = acc["platform"]
        else:
            patch["account_id"] = None
            patch["account_name"] = None
            if req.platform and req.platform.strip():
                patch["platform"] = req.platform.strip()
    elif req.platform and req.platform.strip():
        patch["platform"] = req.platform.strip()
    if req.reset_status or (task["status"] == "FAILED" and "scheduled_at" in patch):
        patch["status"] = "SCHEDULED"
        patch["error_message"] = None
    if patch:
        db.update_publish_task(task_id, **patch)
    updated = db.get_publish_task(task_id)
    return {"ok": True, "task": updated}


class BulkDeletePublishReq(BaseModel):
    task_ids: list[str] = Field(min_length=1, max_length=200)


@app.post("/api/publish-tasks/bulk-delete")
def api_bulk_delete_publish_tasks(req: BulkDeletePublishReq):
    deleted = sum(1 for tid in dict.fromkeys(req.task_ids) if db.delete_publish_task(tid))
    return {"ok": True, "deleted": deleted}


class BulkUpdatePublishReq(BaseModel):
    task_ids: list[str] = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=40)
    hashtags: str | None = Field(None, max_length=1000)
    scheduled_at: str | None = Field(None, max_length=64)
    gap_minutes: int = Field(default=0, ge=0, le=10080)


@app.post("/api/publish-tasks/bulk-update")
def api_bulk_update_publish_tasks(req: BulkUpdatePublishReq):
    from app.integrations.publisher import apply_hashtags_to_caption, next_golden_slot, slot_bucket_vn

    ids = list(dict.fromkeys(req.task_ids))
    tasks = [t for tid in ids if (t := db.get_publish_task(tid))]
    if not tasks:
        raise HTTPException(404, "Không tìm thấy bài đăng nào.")
    now_iso = db.utc_now()
    updated = 0

    if req.action == "mark_published":
        for t in tasks:
            if t["status"] != "PUBLISHED":
                db.update_publish_task(t["id"], status="PUBLISHED", published_at=now_iso, remote_url=t.get("remote_url") or "manual://posted", error_message=None)
                updated += 1
        return {"ok": True, "updated": updated}

    if req.action in ("set_hashtags", "append_hashtags"):
        mode = "append" if req.action == "append_hashtags" else "replace"
        raw_tags = (req.hashtags or "").strip()
        for t in tasks:
            if t["status"] == "PUBLISHED":
                continue
            new_cap = apply_hashtags_to_caption(t.get("caption") or "", raw_tags, mode=mode)
            db.update_publish_task(t["id"], caption=new_cap)
            updated += 1
        return {"ok": True, "updated": updated}

    if req.action == "golden_slots":
        selected_set = {t["id"] for t in tasks}
        all_sched = db.list_publish_tasks(status="SCHEDULED")
        occupied_by_key: dict[str, set[str]] = {}
        for row in all_sched:
            if row["id"] in selected_set:
                continue
            key = row.get("account_id") or row.get("platform") or ""
            occupied_by_key.setdefault(key, set()).add(slot_bucket_vn(row["scheduled_at"]))
        base_dt = None
        if req.scheduled_at and req.scheduled_at.strip():
            try:
                base_dt = datetime.fromisoformat(req.scheduled_at.strip().replace("Z", "+00:00"))
                if base_dt.tzinfo is None:
                    base_dt = base_dt.replace(tzinfo=timezone(timedelta(hours=7)))
                base_dt = base_dt.astimezone(timezone.utc)
            except ValueError:
                raise HTTPException(422, "Giờ bắt đầu không hợp lệ.")
        for t in tasks:
            if t["status"] == "PUBLISHED":
                continue
            acc = db.get_social_account(t["account_id"]) if t.get("account_id") else None
            key = t.get("account_id") or t.get("platform") or ""
            occ = occupied_by_key.setdefault(key, set())
            sched = next_golden_slot(acc, occ, after_utc=base_dt)
            db.update_publish_task(t["id"], scheduled_at=sched, status="SCHEDULED", error_message=None)
            updated += 1
        return {"ok": True, "updated": updated}

    if req.action == "set_time":
        if not req.scheduled_at or not req.scheduled_at.strip():
            raise HTTPException(422, "Cần chọn giờ đăng.")
        try:
            base_dt = datetime.fromisoformat(req.scheduled_at.strip().replace("Z", "+00:00"))
            if base_dt.tzinfo is None:
                base_dt = base_dt.replace(tzinfo=timezone(timedelta(hours=7)))
            base_dt = base_dt.astimezone(timezone.utc)
        except ValueError:
            raise HTTPException(422, "Định dạng giờ đăng không hợp lệ.")
        idx = 0
        for t in tasks:
            if t["status"] == "PUBLISHED":
                continue
            sched = (base_dt + timedelta(minutes=idx * req.gap_minutes)).isoformat()
            db.update_publish_task(t["id"], scheduled_at=sched, status="SCHEDULED", error_message=None)
            updated += 1
            idx += 1
        return {"ok": True, "updated": updated}

    raise HTTPException(422, "Hành động không hợp lệ.")


class MarkPublishedReq(BaseModel):
    post_url: str | None = Field(default=None, max_length=1000)
    post_id: str | None = Field(default=None, max_length=200)
    published_at: str | None = Field(default=None, max_length=64)
    caption: str | None = Field(default=None, max_length=4000)
    disclosure_enabled: bool | None = None


@app.post("/api/publish-tasks/{task_id}/mark-published")
def api_mark_publish_task_done(task_id: str, req: MarkPublishedReq | None = None):
    task = db.get_publish_task(task_id)
    if not task:
        raise HTTPException(404, "Publish task not found")
    pub_at = (req.published_at if req and req.published_at else None) or db.utc_now()
    remote_url = (req.post_url if req and req.post_url else None) or task.get("remote_url") or "manual://posted"
    post_id = (req.post_id if req and req.post_id else None) or task.get("post_id")
    caption = (req.caption if req and req.caption is not None else task.get("caption") or "")
    disc_enabled = (
        req.disclosure_enabled
        if req and req.disclosure_enabled is not None
        else bool(task.get("disclosure_enabled"))
    )
    db.update_publish_task(
        task_id,
        status="PUBLISHED",
        published_at=pub_at,
        remote_url=remote_url,
        post_id=post_id,
        caption=caption,
        disclosure_enabled=1 if disc_enabled else 0,
        error_message=None,
    )
    job = db.get_job(task["job_id"])
    pub = db.create_publication(
        job_id=task["job_id"],
        publish_task_id=task_id,
        platform=task["platform"],
        account_id=task.get("account_id"),
        post_id=post_id,
        post_url=remote_url,
        published_at=pub_at,
        caption=caption,
        disclosure_enabled=disc_enabled,
        disclosure=(job.get("disclosure") if job and isinstance(job.get("disclosure"), dict) else None),
    )
    return {"ok": True, "task": db.get_publish_task(task_id), "publication": pub}


@app.delete("/api/publish-tasks/{task_id}")
def api_delete_publish_task(task_id: str):
    if not db.delete_publish_task(task_id):
        raise HTTPException(404, "Publish task not found")
    return {"ok": True, "task_id": task_id}


class ScheduleApprovedJobReq(BaseModel):
    job_id: str | None = Field(None, max_length=128)
    job_ids: list[str] = Field(default_factory=list, max_length=100)
    account_ids: list[str] = Field(default_factory=list, max_length=50)
    platforms: list[str] = Field(default_factory=list, max_length=20)
    use_golden_slots: bool = True
    start_at: str | None = None
    gap_minutes: int = Field(default=180, ge=0, le=10080)


@app.post("/api/publish-tasks/schedule-job")
def api_schedule_approved_job(req: ScheduleApprovedJobReq):
    from app.integrations.publisher import build_channel_metadata, next_golden_slot, slot_bucket_vn

    raw_jids = list(req.job_ids)
    if req.job_id and req.job_id.strip():
        raw_jids.insert(0, req.job_id.strip())
    jids = list(dict.fromkeys(j for j in raw_jids if j))
    if not jids:
        raise HTTPException(422, "Chọn ít nhất 1 video đã duyệt.")

    jobs: list[dict[str, Any]] = []
    for jid in jids:
        job = db.get_job(jid)
        if job and job["source_mode"] == "scout":
            raise HTTPException(409, "Video Scout chỉ đăng thủ công.")
        if not job:
            raise HTTPException(404, f"Job {jid} not found")
        if job["status"] not in ("APPROVED", "PUBLISHED") or not job.get("parts"):
            raise HTTPException(409, f"Video '{job['title']}' chưa duyệt hoặc chưa có file.")
        jobs.append(job)

    targets: list[tuple[str, str | None, str | None, dict[str, Any] | None]] = []
    for aid in dict.fromkeys(req.account_ids):
        acc = db.get_social_account(aid)
        if not acc or not acc.get("active"):
            raise HTTPException(409, "Kênh đăng không còn hoạt động.")
        targets.append((acc["platform"], acc["id"], acc["name"], acc))
    if not targets:
        for plat in dict.fromkeys(p.strip() for p in req.platforms if p.strip()):
            targets.append((plat, None, None, None))
    if not targets:
        raise HTTPException(422, "Chọn ít nhất 1 kênh hoặc nền tảng để lên lịch.")

    if req.start_at and req.start_at.strip():
        try:
            base_dt = datetime.fromisoformat(req.start_at.strip().replace("Z", "+00:00"))
            if base_dt.tzinfo is None:
                base_dt = base_dt.replace(tzinfo=timezone(timedelta(hours=7)))
            base_dt = base_dt.astimezone(timezone.utc)
        except ValueError:
            raise HTTPException(422, "Giờ bắt đầu không hợp lệ.")
    else:
        base_dt = datetime.now(timezone.utc) + timedelta(minutes=2)

    existing_sched = db.list_publish_tasks(status="SCHEDULED")
    occupied_by_key: dict[str, set[str]] = {}
    for row in existing_sched:
        key = row.get("account_id") or row.get("platform") or ""
        occupied_by_key.setdefault(key, set()).add(slot_bucket_vn(row["scheduled_at"]))

    created: list[dict[str, Any]] = []
    step_by_key: dict[str, int] = {}
    for job in jobs:
        parts = job["parts"]
        total_parts = len(parts)
        disclosure = job.get("disclosure") if isinstance(job.get("disclosure"), dict) else None
        disc_enabled = (
            bool(disclosure.get("platform_label_required") or disclosure.get("ai_generated"))
            if disclosure
            else None
        )
        for idx, part in enumerate(parts):
            for plat, aid, aname, acc in targets:
                key = aid or plat
                if req.use_golden_slots:
                    occ = occupied_by_key.setdefault(key, set())
                    sched_iso = next_golden_slot(acc, occ, after_utc=base_dt)
                else:
                    step = step_by_key.get(key, 0)
                    sched_iso = (base_dt + timedelta(minutes=step * req.gap_minutes)).isoformat()
                    step_by_key[key] = step + 1
                title, caption = build_channel_metadata(
                    job_title=job["title"],
                    winner=job.get("winner"),
                    part_index=int(part.get("part_index") or (idx + 1)),
                    total_parts=total_parts,
                    cta_text=part.get("cta_text"),
                    language=job.get("language") or "en",
                    video_type=job.get("video_type") or "silent_game",
                    account=acc,
                    creative=job.get("creative"),
                )
                created.append(
                    db.create_publish_task(
                        job_id=job["id"],
                        part_id=part["id"],
                        platform=plat,
                        account_id=aid,
                        account_name=aname,
                        title=title,
                        caption=caption,
                        scheduled_at=sched_iso,
                        disclosure_enabled=disc_enabled,
                        disclosure=disclosure,
                    )
                )
    return {"ok": True, "created": len(created), "tasks": created}


@app.post("/api/publish-tasks/{task_id}/publish-now")
def api_publish_now(task_id: str):
    return pipeline.execute_publish_task(task_id)


# --- Settings & Credentials ---

@app.get("/api/settings")
def api_get_settings():
    s = db.get_settings()
    with db.get_conn() as conn:
        config = conn.fetchone("SELECT paused, key_hash, video_limit, clip_limit, worker_limit FROM muse_connector WHERE id=1")
        workers = muse.list_workers_summary(conn)
        s["muse_limits"] = {k: config[k] for k in ("video_limit", "clip_limit", "worker_limit")}
        s["muse_paused"] = bool(config["paused"])
        s["muse_workers"] = workers
        s["muse_configured"] = any(w["configured"] for w in workers)
    from app.ai_pool import parse_key_pool
    s["gemini_key_count"] = len(parse_key_pool((s.get("gemini_api_keys") or "") or (s.get("gemini_api_key") or "")))
    s["openrouter_key_count"] = len(parse_key_pool(s.get("openrouter_api_keys") or ""))
    s["has_gemini_key"] = s["gemini_key_count"] > 0
    s["has_groq_key"] = bool((s.get("groq_api_key") or "").strip())
    s["gemini_api_key"] = ""
    s["gemini_api_keys"] = ""
    s["openrouter_api_keys"] = ""
    s["groq_api_key"] = ""
    s["has_nine_router_password"] = bool((s.get("nine_router_password") or "").strip())
    s["nine_router_password"] = ""
    s["has_elevenlabs_key"] = bool((s.get("elevenlabs_api_key") or "").strip())
    s["antigravity_bridge"] = get_antigravity_bridge_status()
    s["db_info"] = db.get_db_info()
    s["active_workers"] = db.list_active_workers()
    s["public_app_url"] = PUBLIC_APP_URL
    s["messenger_webhook_url"] = f"{PUBLIC_APP_URL}/api/webhooks/messenger"
    s["cloud_repo_url"] = "https://github.com/HomeHusky/videogen-studio"
    s["cloud_env_block"] = f"REMOTE_APP_URL={PUBLIC_APP_URL}\nWORKER_API_TOKEN={WORKER_API_TOKEN}"
    s["intake_endpoint_url"] = f"{PUBLIC_APP_URL}/api/intake/ideas"
    s["intake_openapi_url"] = f"{PUBLIC_APP_URL}/api/intake/openapi.json"
    effective_intake_key = (s.get("intake_api_key") or "").strip() or WORKER_API_TOKEN
    s["intake_effective_key"] = effective_intake_key
    s["intake_ai_prompt"] = (
        f"POST {PUBLIC_APP_URL}/api/intake/ideas\n"
        f"Header: X-API-Key: {effective_intake_key}\n"
        "Content-Type: application/json\n"
        'Body JSON: {"batch_name":"Batch AI","auto_run":false,"items":[{"title":"...","brief":"[REF:1] Opening shot...\\n\\n[REF:1,2] Escalation...\\n\\n[REF:2] Climax payoff...","max_part_sec":30,"images":[{"url":"https://..."},{"filename":"ref.jpg","base64":"data:image/jpeg;base64,..."}]}]}\n'
        f"GET {PUBLIC_APP_URL}/api/intake/status\n\n"
        "Quy tắc viết brief chất lượng cao cho Muse Cloud (video dọc 9:16):\n"
        "- max_part_sec: 10–60 giây (mỗi cảnh = 10s; khuyên dùng 20s hoặc 30s).\n"
        "- BẮT BUỘC chia mỗi cảnh 10s thành 1 đoạn cách nhau 1 dòng trống (\\n\\n); tổng số đoạn = ceil(max_part_sec / 10).\n"
        "- VIẾT PROMPT TIẾNG ANH ĐIỆN ẢNH trực tiếp cho AI Video: Subject + 1–2 động tác vật lý dứt khoát + góc máy năng động + chất liệu/ánh sáng + âm thanh hiện trường (diegetic SFX). Hook hành động ngay giây 0–2.\n"
        "- Khi có >= 2 ảnh tham chiếu, gắn tag `[REF:1]`, `[REF:2]` hoặc `[REF:1,2]` ở đầu từng cảnh để backend chỉ gửi đúng ảnh khớp cảnh đó (tránh AI morph/trôi nhân vật).\n"
        "- Tránh viết câu phủ định dài ('no text/no subtitle/no music...'), tránh nhồi quá 2 hành động/cảnh 10s, tránh cảnh đông quân kiểu RTS."
    )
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
        src_cfg = db.get_video_source(j.get("source_provider") or "src_antigravity")
        out.append({
            "job_id": j["id"],
            "batch_id": j["batch_id"],
            "batch_name": batch["name"] if batch else j["batch_id"],
            "title": j["title"],
            "brief": j["brief"],
            "video_type": j.get("video_type", "silent_game"),
            "language": j.get("language", "en"),
            "voice_script": j.get("voice_script") or "",
            "voice_config": j.get("voice_config") or {},
            "image_urls": dj["image_urls"],
            "max_part_sec": j["max_part_sec"],
            "source_provider": j.get("source_provider", "src_antigravity"),
            "source_config": src_cfg,
            "status": j["status"],
            "attempt": j["attempt"],
            "user_note": j.get("user_note"),
            "feedback_history": j.get("feedback_history") or [],
        })

    return {
        "count": len(out),
        "settings": {
            "min_qa_score": settings.get("min_qa_score", 80),
            "min_part_seconds": settings.get("min_part_seconds", 30),
            "max_repair_rounds": settings.get("max_repair_rounds", 2),
            "cta_pool": settings.get("cta_pool"),
            "cta_pool_vi": settings.get("cta_pool_vi"),
            "gdrive_enabled": settings.get("gdrive_enabled", True),
            "gdrive_folder_id": settings.get("gdrive_folder_id", ""),
            "watermark_enabled": settings.get("watermark_enabled", True),
            "watermark_text": settings.get("watermark_text", "@husveo"),
            "watermark_position": settings.get("watermark_position", "top_left"),
            "watermark_opacity": settings.get("watermark_opacity", 0.62),
            "elevenlabs_api_key": settings.get("elevenlabs_api_key", ""),
            "elevenlabs_model_id": settings.get("elevenlabs_model_id", "eleven_multilingual_v2"),
            "elevenlabs_voice_vi": settings.get("elevenlabs_voice_vi", "EXAVITQu4vr4xnSDxMaL"),
            "elevenlabs_voice_en": settings.get("elevenlabs_voice_en", "pNInz6obpgDQGcFmaJgB"),
            "local_tts_mode": settings.get("local_tts_mode", "edge_tts"),
            "local_tts_url": settings.get("local_tts_url", ""),
            "local_tts_api_key": settings.get("local_tts_api_key", ""),
            "local_tts_voice_vi": settings.get("local_tts_voice_vi", "vi-VN-HoaiMyNeural"),
            "local_tts_voice_en": settings.get("local_tts_voice_en", "en-US-AndrewMultilingualNeural"),
        },
        "memory": db.get_active_memory_digest(),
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
    raw = await file.read()
    db_ref = _persist_image_bytes(raw, filename="qa_sheet.jpg", kind="qa_sheet", job_id=job_id, max_side=1600)
    db.update_job(job_id, qa_sheet_path=db_ref)
    return {"ok": True, "qa_sheet_url": _to_media_url(db_ref)}


@app.post("/api/worker/jobs/{job_id}/ref-images")
async def api_worker_upload_ref_images(job_id: str, files: list[UploadFile] = File(...)):
    """Backfill / attach persistent reference images to an existing job in PostgreSQL."""
    j = db.get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found")
    refs: list[str] = []
    for idx, up in enumerate(files[:8]):
        raw = await up.read()
        if not raw:
            continue
        refs.append(_persist_image_bytes(raw, filename=up.filename or f"ref_{idx + 1}.jpg", kind="ref_image", job_id=job_id))
    if refs:
        db.update_job(job_id, image_paths_json=json.dumps(refs))
    return {"ok": True, "job_id": job_id, "image_urls": [_to_media_url(r) for r in refs]}


class WorkerCompleteReq(BaseModel):
    winner: str | None = None
    seed: int | None = None
    total_duration: float = 0.0
    qa_score: int = 85
    qa_passed: bool = True
    qa_report: dict[str, Any] | None = None
    gdrive_folder_url: str | None = None
    parts: list[dict[str, Any]] = []


class SyncProgressReq(BaseModel):
    pct: int = 0
    stage: str = "Đang đồng bộ preview..."


@app.post("/api/worker/jobs/{job_id}/parts/{part_index}/sync-progress")
def api_worker_sync_progress(job_id: str, part_index: int, req: SyncProgressReq):
    _set_sync_progress(job_id, part_index, req.pct, req.stage)
    return {"ok": True, "pct": req.pct, "stage": req.stage}


@app.post("/api/worker/jobs/{job_id}/parts/{part_index}/video")
async def api_worker_upload_part_video(
    request: Request,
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
    tmp_dest = job_dir / f"part_{part_index}.mp4.tmp"

    try:
        total_bytes = int(request.headers.get("content-length") or 0)
    except Exception:
        total_bytes = 0
    received = 0
    _set_sync_progress(job_id, part_index, 25, "Đang tải video preview lên server...")

    with tmp_dest.open("wb") as f:
        while True:
            chunk = await file.read(65536)
            if not chunk:
                break
            f.write(chunk)
            received += len(chunk)
            if total_bytes > 0:
                pct = min(98, 25 + int((received / total_bytes) * 73))
                _set_sync_progress(job_id, part_index, pct, f"Đang tải preview ({pct}%)...")
            else:
                _set_sync_progress(job_id, part_index, 65, "Đang tải preview...")

    tmp_dest.replace(dest)

    stored_ref = str(dest)
    raw_bytes = dest.read_bytes()
    # Persist lightweight preview MP4 (<= 15 MB) into PostgreSQL media_blobs so Render disk wipes NEVER lose it!
    if 1024 <= len(raw_bytes) <= 15 * 1024 * 1024:
        _set_sync_progress(job_id, part_index, 96, "Đang lưu vĩnh viễn vào DB...")
        stored_ref = db.upsert_video_preview_blob(
            job_id, part_index, base64.b64encode(raw_bytes).decode("ascii")
        )
        # Pre-warm lazy stream cache immediately for instant first playback
        cache_dir = STAGING_DIR / "_vcache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        blob_id = stored_ref[5:].split(".", 1)[0]
        (cache_dir / f"{blob_id}.mp4").write_bytes(raw_bytes)

    with db.get_conn() as conn:
        conn.execute(
            "UPDATE video_parts SET file_path = ? WHERE job_id = ? AND part_index = ?",
            (stored_ref, job_id, part_index),
        )
        row = conn.execute(
            "SELECT id FROM video_parts WHERE job_id = ? AND part_index = ?",
            (job_id, part_index),
        ).fetchone()
    pid = row["id"] if row else ""
    _set_sync_progress(job_id, part_index, 100, "Sẵn sàng")
    return {"ok": True, "part_id": pid, "persistent": stored_ref.startswith("db://"), "video_url": f"/api/parts/{pid}/stream" if pid else None}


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

    qa_report = dict(req.qa_report) if isinstance(req.qa_report, dict) else None
    qa_passed = bool(req.qa_passed)
    mem_log_part = ""
    if qa_report and isinstance(qa_report.get("memory_audit"), dict):
        ma = qa_report["memory_audit"]
        total_mem = int(ma.get("total_active") or 0)
        if total_mem > 0:
            applied_mem = int(ma.get("applied") or 0)
            na_mem = int(ma.get("not_applicable") or 0)
            mem_log_part = f", Memory={applied_mem}/{total_mem}" + (f" ({na_mem} N/A)" if na_mem else "")
            if not ma.get("all_passed"):
                qa_passed = False

    hard_fails = (qa_report or {}).get("hard_fails") or []
    fail_reason = "; ".join(str(x) for x in hard_fails if x)[:360] if hard_fails else "QA không đạt ngưỡng tối thiểu"

    new_status = "PENDING_APPROVAL" if qa_passed else "QA_FAILED"
    db.update_job(
        job_id,
        status=new_status,
        claimed_by=None,
        lease_until=None,
        attempt=int(j.get("attempt") or 0) + 1,
        seed=req.seed,
        winner=req.winner,
        total_duration=req.total_duration,
        num_parts=len(normalized_parts),
        qa_score=req.qa_score,
        qa_passed=1 if qa_passed else 0,
        qa_report=qa_report,
        gdrive_folder_url=req.gdrive_folder_url,
        error_message=None if qa_passed else fail_reason,
    )
    db.append_job_log(
        job_id,
        "SYNC",
        f"Remote worker synced: {len(normalized_parts)} part(s), Winner={req.winner}, QA={req.qa_score}/100{mem_log_part}, Drive={req.gdrive_folder_url or 'local'}",
    )
    pipeline._refresh_batch_status(j["batch_id"])
    notify_res: dict[str, Any] = {}
    if qa_passed:
        fresh = db.get_job(job_id)
        if fresh:
            notify_res = notify_job_ready(fresh, db.get_settings())
    return {"ok": True, "job_id": job_id, "status": new_status, "notified": notify_res}


# --- Multi-Worker Atomic Lease Endpoints ---

class WorkerClaimReq(BaseModel):
    worker_id: str
    providers: list[str] | None = None
    batch_id: str | None = None
    lease_seconds: int = 600


@app.post("/api/worker/claim")
def api_worker_claim(req: WorkerClaimReq):
    job = db.claim_next_job(
        worker_id=req.worker_id.strip() or "worker",
        providers=req.providers,
        batch_id=req.batch_id,
        lease_seconds=max(60, min(3600, int(req.lease_seconds))),
    )
    if not job:
        return {"claimed": False, "job": None}
    dj = _decorate_job(job)
    batch = db.get_batch(job["batch_id"])
    settings = db.get_settings()
    src_cfg = db.get_video_source(job.get("source_provider") or "src_antigravity")
    db.append_job_log(job["id"], "LEASE", f"Claimed exclusively by worker '{req.worker_id}'")
    return {
        "claimed": True,
        "settings": {
            "min_qa_score": settings.get("min_qa_score", 80),
            "min_part_seconds": settings.get("min_part_seconds", 30),
            "max_repair_rounds": settings.get("max_repair_rounds", 2),
            "cta_pool": settings.get("cta_pool"),
            "cta_pool_vi": settings.get("cta_pool_vi"),
            "gdrive_enabled": settings.get("gdrive_enabled", True),
            "gdrive_folder_id": settings.get("gdrive_folder_id", ""),
            "watermark_enabled": settings.get("watermark_enabled", True),
            "watermark_text": settings.get("watermark_text", "@husveo"),
            "watermark_position": settings.get("watermark_position", "top_left"),
            "watermark_opacity": settings.get("watermark_opacity", 0.62),
            "elevenlabs_api_key": settings.get("elevenlabs_api_key", ""),
            "elevenlabs_model_id": settings.get("elevenlabs_model_id", "eleven_multilingual_v2"),
            "elevenlabs_voice_vi": settings.get("elevenlabs_voice_vi", "EXAVITQu4vr4xnSDxMaL"),
            "elevenlabs_voice_en": settings.get("elevenlabs_voice_en", "pNInz6obpgDQGcFmaJgB"),
            "local_tts_mode": settings.get("local_tts_mode", "edge_tts"),
            "local_tts_url": settings.get("local_tts_url", ""),
            "local_tts_api_key": settings.get("local_tts_api_key", ""),
            "local_tts_voice_vi": settings.get("local_tts_voice_vi", "vi-VN-HoaiMyNeural"),
            "local_tts_voice_en": settings.get("local_tts_voice_en", "en-US-AndrewMultilingualNeural"),
        },
        "job": {
            "job_id": job["id"],
            "batch_id": job["batch_id"],
            "batch_name": batch["name"] if batch else job["batch_id"],
            "title": job["title"],
            "brief": job["brief"],
            "video_type": job.get("video_type", "silent_game"),
            "language": job.get("language", "en"),
            "voice_script": job.get("voice_script") or "",
            "voice_config": job.get("voice_config") or {},
            "image_urls": dj["image_urls"],
            "max_part_sec": job["max_part_sec"],
            "duration_mode": job.get("duration_mode") or "exact",
            "duration_target_seconds": job.get("duration_target_seconds"),
            "duration_min_seconds": job.get("duration_min_seconds"),
            "duration_max_seconds": job.get("duration_max_seconds"),
            "creative_freedom": job.get("creative_freedom") or "strict",
            "creative_format": job.get("creative_format"),
            "creative": job.get("creative"),
            "requires_winner": creative.requires_winner(job),
            "source_provider": job.get("source_provider", "src_antigravity"),
            "source_config": src_cfg,
            "claimed_by": job.get("claimed_by"),
            "lease_until": job.get("lease_until"),
            "attempt": job.get("attempt", 0),
            "user_note": job.get("user_note"),
            "feedback_history": job.get("feedback_history") or [],
        },
        "memory": db.get_active_memory_digest(),
    }


class WorkerLeaseReq(BaseModel):
    worker_id: str
    lease_seconds: int = 600
    reason: str = ""


@app.post("/api/worker/jobs/{job_id}/heartbeat")
def api_worker_heartbeat(job_id: str, req: WorkerLeaseReq):
    ok = db.heartbeat_job_lease(job_id, req.worker_id, max(60, min(3600, int(req.lease_seconds))))
    if not ok:
        raise HTTPException(409, "Lease not held by this worker")
    return {"ok": True}


@app.post("/api/worker/jobs/{job_id}/release")
def api_worker_release(job_id: str, req: WorkerLeaseReq):
    db.release_job_lease(job_id, req.worker_id, req.reason)
    return {"ok": True}


@app.get("/api/worker/active")
def api_worker_active():
    db.release_expired_leases()
    return {"workers": db.list_active_workers(), "db": db.get_db_info()}


# --- Connected Agents Registry, Live Status, Manual Run & Per-Agent Schedules ---

@app.get("/api/agents")
def api_list_agents():
    cloud_cmds = db.list_pending_cloud_commands()
    return {
        "agents": db.list_agents(),
        "commands": db.list_agent_commands(limit=15),
        "cloud_pending": [c for c in cloud_cmds if c["status"] == "PENDING"],
        "cloud_running": [c for c in cloud_cmds if c["status"] == "RUNNING"],
    }


CLOUD_PROVIDER_LABELS: dict[str, str] = {
    "antigravity_cloud": "Antigravity Cloud (Every hour)",
    "codex_cloud": "OpenAI Codex Cloud",
    "claude_cloud": "Claude Code Cloud",
    "custom_cloud": "GitHub Actions / Custom Cron",
}


class CloudClaimReq(BaseModel):
    worker_id: str = "cloud-agy"
    name: str | None = None
    provider: str = "antigravity_cloud"
    render_backend: str = "auto"


class CloudCompleteReq(BaseModel):
    status: str = "DONE"
    result_msg: str | None = None
    worker_id: str | None = None


@app.get("/api/worker/cloud-dispatch")
def api_cloud_dispatch_peek():
    """Lightweight check for scheduled Cloud Agents (returns should_run=false if idle)."""
    cloud_cmds = db.list_pending_cloud_commands()
    pending = [c for c in cloud_cmds if c["status"] == "PENDING"]
    running = [c for c in cloud_cmds if c["status"] == "RUNNING"]
    queued_jobs = db.list_jobs(status="QUEUED")
    return {
        "should_run": bool(pending and queued_jobs),
        "pending_count": len(pending),
        "running_count": len(running),
        "queued_jobs": len(queued_jobs),
        "pending_commands": pending,
    }


@app.post("/api/worker/cloud-dispatch/claim")
def api_cloud_dispatch_claim(req: CloudClaimReq | None = None):
    """
    Atomically claim 1 one-shot Cloud Dispatch trigger AND auto-register/heartbeat this
    scheduled Cloud Engine (Antigravity / Codex / Claude Code / Custom Cron) in Agents!
    """
    wid = (req.worker_id if req else "cloud-agy").strip() or "cloud-agy"
    wname = (req.name if req and req.name else wid).strip()
    raw_prov = (req.provider if req else "antigravity_cloud").strip().lower()
    prov_aliases = {
        "antigravity": "antigravity_cloud",
        "antigravity_cloud": "antigravity_cloud",
        "codex": "codex_cloud",
        "codex_cloud": "codex_cloud",
        "claude": "claude_cloud",
        "claude_code": "claude_cloud",
        "claude_cloud": "claude_cloud",
        "custom": "custom_cloud",
        "cron": "custom_cloud",
        "github_actions": "custom_cloud",
        "custom_cloud": "custom_cloud",
    }
    provider_kind = prov_aliases.get(raw_prov, "antigravity_cloud")
    render_backend = (req.render_backend if req else "auto").strip().lower() or "auto"
    host_label = CLOUD_PROVIDER_LABELS.get(provider_kind, "Cloud Render Engine")
    if render_backend and render_backend != "auto":
        host_label = f"{host_label} · {render_backend}"

    caps = ["antigravity_code", "webgl_3d", "ffmpeg_9x16", "gdrive", "cloud", provider_kind, f"backend:{render_backend}"]
    settings = db.get_settings()
    auto_pick = bool(settings.get("cloud_auto_pick_queued", True))
    cmd = db.claim_cloud_dispatch(worker_id=wid, auto_pick_queued=auto_pick)
    agent = db.upsert_agent_heartbeat(
        agent_id=wid,
        name=wname,
        kind=provider_kind,
        hostname=host_label,
        capabilities=caps,
        state="BUSY" if cmd else "AVAILABLE",
        current_job_id=cmd.get("job_id") if cmd else None,
    )
    if not cmd:
        return {"should_run": False, "command": None, "agent_registered": agent["id"], "provider": provider_kind, "render_backend": render_backend}
    return {
        "should_run": True,
        "command_id": cmd["id"],
        "command": cmd["command"],
        "batch_id": cmd.get("batch_id"),
        "job_id": cmd.get("job_id"),
        "note": cmd.get("note"),
        "trigger_source": cmd.get("trigger_source"),
        "agent_registered": agent["id"],
        "provider": provider_kind,
        "render_backend": render_backend,
    }


@app.post("/api/worker/cloud-dispatch/{cmd_id}/complete")
def api_cloud_dispatch_complete(cmd_id: str, req: CloudCompleteReq | None = None):
    """Clear the one-shot Cloud Dispatch trigger and mark Cloud Agent AVAILABLE again."""
    st = req.status if req else "DONE"
    msg = (req.result_msg if req else None) or "Cloud one-shot dispatch finished and auto-cleared."
    db.complete_agent_command(cmd_id, status=st, result_msg=msg)
    if req and req.worker_id:
        ag = db.get_agent(req.worker_id)
        if ag:
            low_msg = msg.lower()
            if st.upper() == "FAILED" and any(k in low_msg for k in ("quota", "rate limit", "429", "exhausted", "hết quota")):
                db.mark_agent_quota_exhausted(ag["id"], hours=5.0)
            db.upsert_agent_heartbeat(
                agent_id=ag["id"],
                name=ag.get("raw_name") or ag["name"],
                kind=ag.get("kind") or "antigravity_cloud",
                hostname=ag.get("hostname") or "Cloud Render Engine",
                capabilities=ag.get("capabilities") or ["antigravity_code", "cloud"],
                state="AVAILABLE",
                current_job_id=None,
            )
    return {"ok": True, "command_id": cmd_id, "status": st}


@app.delete("/api/worker/cloud-dispatch")
def api_cloud_dispatch_cancel():
    canceled = db.cancel_pending_cloud_commands()
    return {"ok": True, "canceled": canceled}


class AgentPollReq(BaseModel):
    agent_id: str
    name: str
    kind: str = "antigravity_native"
    hostname: str = ""
    capabilities: list[str] = ["antigravity_code", "gdrive"]
    state: str = "AVAILABLE"  # AVAILABLE | BUSY
    current_job_id: str | None = None
    quota: dict[str, Any] | None = None


@app.post("/api/agents/poll")
def api_agent_poll(req: AgentPollReq):
    agent = db.upsert_agent_heartbeat(
        agent_id=req.agent_id,
        name=req.name,
        kind=req.kind,
        hostname=req.hostname,
        capabilities=req.capabilities,
        state=req.state,
        current_job_id=req.current_job_id,
        quota=req.quota,
    )
    # Only assign new command when agent reports AVAILABLE
    cmd = db.poll_command_for_agent(req.agent_id) if req.state == "AVAILABLE" else None
    return {"ok": True, "agent": agent, "command": cmd}


class AgentScheduleReq(BaseModel):
    schedule_enabled: bool
    schedule_time: str = "06:00"


@app.post("/api/agents/{agent_id}/schedule")
def api_agent_schedule(agent_id: str, req: AgentScheduleReq):
    ag = db.update_agent_schedule(agent_id, req.schedule_enabled, req.schedule_time)
    if not ag:
        raise HTTPException(404, "Agent not found")
    return {"ok": True, "agent": ag}


class AgentProfilePatchReq(BaseModel):
    custom_name: str | None = None
    quota_limit_5h: int | None = None
    quota_limit_weekly: int | None = None
    mark_exhausted: bool | None = None
    reset_usage_5h: bool = False


@app.patch("/api/agents/{agent_id}")
def api_patch_agent(agent_id: str, req: AgentProfilePatchReq):
    ag = db.update_agent_profile(
        agent_id=agent_id,
        custom_name=req.custom_name,
        quota_limit_5h=req.quota_limit_5h,
        quota_limit_weekly=req.quota_limit_weekly,
        mark_exhausted=req.mark_exhausted,
        reset_usage_5h=req.reset_usage_5h,
    )
    if not ag:
        raise HTTPException(404, "Agent not found")
    return {"ok": True, "agent": ag}


@app.post("/api/agents/{agent_id}/trigger")
def api_agent_trigger(agent_id: str):
    ag = db.get_agent(agent_id)
    if not ag:
        raise HTTPException(404, "Agent not found")
    cmd = db.enqueue_agent_command(
        target_agent_id=agent_id,
        command="run_batch",
        trigger_source="manual_button",
    )
    return {"ok": True, "command": cmd, "agent": ag}


class AgentCmdCompleteReq(BaseModel):
    status: str = "DONE"
    conversation_id: str | None = None
    result_msg: str | None = None


@app.post("/api/agents/commands/{cmd_id}/complete")
def api_agent_command_complete(cmd_id: str, req: AgentCmdCompleteReq):
    db.complete_agent_command(cmd_id, req.status, req.conversation_id, req.result_msg)
    return {"ok": True}


@app.delete("/api/agents/{agent_id}")
def api_delete_agent(agent_id: str):
    db.delete_agent(agent_id)
    return {"ok": True}


# --- Pluggable Video Sources (Muse AI / Google Flow / Custom API) ---

class VideoSourceCreateReq(BaseModel):
    name: str
    kind: str = "muse_api"  # antigravity_code | muse_api | flow_dropin | custom_webhook
    endpoint_url: str = ""
    auth_token: str = ""
    model_name: str = ""


@app.get("/api/video-sources")
def api_list_video_sources():
    return {"sources": db.list_video_sources()}


@app.post("/api/video-sources")
def api_create_video_source(req: VideoSourceCreateReq):
    if not req.name.strip():
        raise HTTPException(400, "Tên nguồn render không được để trống")
    return db.create_video_source(
        name=req.name,
        kind=req.kind,
        endpoint_url=req.endpoint_url,
        auth_token=req.auth_token,
        model_name=req.model_name,
    )


@app.delete("/api/video-sources/{source_id}")
def api_delete_video_source(source_id: str):
    db.delete_video_source(source_id)
    return {"ok": True}


# --- Multi-Account Social Channels ---

class SocialAccountCreateReq(BaseModel):
    name: str
    platform: str  # youtube_shorts | tiktok | instagram_reels | webhook
    handle: str = ""
    credentials: dict[str, Any] = {}
    gdrive_folder_id: str = ""


@app.get("/api/social-accounts")
def api_list_social_accounts():
    from app.integrations.publisher import format_golden_slots

    # Mask sensitive token strings on read while keeping handle/profile/presets visible
    accounts = db.list_social_accounts()
    for a in accounts:
        creds = a.get("credentials") or {}
        a["profile_id"] = creds.get("profile_id", "")
        a["webhook_url"] = creds.get("webhook_url", "")
        a["golden_slots"] = format_golden_slots(creds.get("golden_slots"))
        a["default_caption_template"] = creds.get("default_caption_template", "")
        a["default_hashtags"] = creds.get("default_hashtags", "")
        a["auto_publish_ready"] = bool(
            (creds.get("access_token") or "").strip()
            or (creds.get("webhook_url") or "").strip()
            or (creds.get("youtube_token_path") or "").strip()
        )
        a["credentials"] = {k: ("***" if "token" in k.lower() and v else v) for k, v in creds.items()}
    return {"accounts": accounts}


@app.post("/api/social-accounts")
def api_create_social_account(req: SocialAccountCreateReq):
    if not req.name.strip():
        raise HTTPException(400, "Tên kênh không được để trống")
    return db.create_social_account(
        name=req.name,
        platform=req.platform,
        handle=req.handle,
        credentials=req.credentials,
        gdrive_folder_id=req.gdrive_folder_id,
    )


@app.put("/api/social-accounts/{account_id}")
def api_update_social_account(account_id: str, req: SocialAccountCreateReq):
    if not req.name.strip():
        raise HTTPException(400, "Tên kênh không được để trống")
    updated = db.update_social_account(
        account_id=account_id,
        name=req.name,
        platform=req.platform,
        handle=req.handle,
        credentials=req.credentials,
        gdrive_folder_id=req.gdrive_folder_id,
    )
    if not updated:
        raise HTTPException(404, "Kênh không tồn tại")
    return updated


@app.delete("/api/social-accounts/{account_id}")
def api_delete_social_account(account_id: str):
    db.delete_social_account(account_id)
    return {"ok": True}


# --- Facebook Messenger Notification & Webhook ---

class TestNotifyReq(BaseModel):
    channel: str = "messenger"  # messenger | telegram


@app.post("/api/notifications/test")
def api_test_notification(req: TestNotifyReq):
    res = send_test_notification(req.channel, db.get_settings())
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Gửi thông báo thất bại")
    return res


@app.get("/api/webhooks/messenger")
def api_messenger_verify(request: Request):
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    expected = (db.get_settings().get("messenger_verify_token") or "").strip()
    if mode == "subscribe" and expected and token == expected:
        return HTMLResponse(content=str(challenge or ""), status_code=200)
    raise HTTPException(403, "Invalid Messenger verify token")


@app.post("/api/webhooks/messenger")
async def api_messenger_webhook(request: Request):
    """
    Receives incoming Messenger messages from your Facebook Page.
    Automatically captures your PSID (so you never have to look it up manually)
    and refreshes Meta's 24-hour messaging window!
    """
    body = await request.json()
    settings = db.get_settings()
    token = (settings.get("messenger_page_access_token") or "").strip()

    for entry in body.get("entry") or []:
        for ev in entry.get("messaging") or []:
            sender_id = (ev.get("sender") or {}).get("id")
            if not sender_id:
                continue
            # Auto-bind PSID if not set yet or user sends "connect"
            msg_text = ((ev.get("message") or {}).get("text") or "").strip().lower()
            if not settings.get("messenger_recipient_psid") or msg_text in ("connect", "ketnoi", "ok", "hi", "start"):
                db.update_settings({"messenger_recipient_psid": str(sender_id), "messenger_enabled": True})
                if token:
                    pending = len(db.list_jobs(status="PENDING_APPROVAL"))
                    send_messenger_message(
                        token,
                        str(sender_id),
                        f"HusVeo đã kết nối Messenger (PSID: {sender_id}). Hiện có {pending} video đang chờ duyệt.",
                        buttons=[{"type": "web_url", "url": f"{PUBLIC_APP_URL}/", "title": "Mở HusVeo"}],
                    )
    return {"ok": True}


class ReviewVideoSyncReq(BaseModel):
    enabled: bool = Field(strict=True)


@app.put("/api/settings/review-video-sync")
def api_update_review_video_sync(req: ReviewVideoSyncReq):
    updated = db.update_settings({"review_video_sync_enabled": req.enabled})
    return {"review_video_sync_enabled": updated["review_video_sync_enabled"]}


@app.post("/api/settings")
def api_update_settings(patch: dict[str, Any]):
    from app.ai_pool import parse_key_pool
    from app.integrations.nine_router import normalize_nine_router_url

    clean = dict(patch)
    clean.pop("review_video_sync_enabled", None)  # Saved by the dedicated preview switch.
    # Never overwrite stored AI secret pools or 9Router password when UI sends blank inputs
    for secret_field in ("groq_api_key", "gemini_api_keys", "openrouter_api_keys", "gemini_api_key", "nine_router_password"):
        if secret_field in clean and not str(clean.get(secret_field) or "").strip():
            clean.pop(secret_field, None)
    if "nine_router_url" in clean:
        raw_nr = str(clean.get("nine_router_url") or "").strip()
        if raw_nr:
            try:
                clean["nine_router_url"] = normalize_nine_router_url(raw_nr)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        else:
            clean["nine_router_url"] = ""
    updated = db.update_settings(clean)
    pipeline.sync_schedule_from_settings()
    updated["gemini_key_count"] = len(parse_key_pool((updated.get("gemini_api_keys") or "") or (updated.get("gemini_api_key") or "")))
    updated["openrouter_key_count"] = len(parse_key_pool(updated.get("openrouter_api_keys") or ""))
    updated["has_groq_key"] = bool((updated.get("groq_api_key") or "").strip())
    updated["has_nine_router_password"] = bool((updated.get("nine_router_password") or "").strip())
    updated["gemini_api_key"] = ""
    updated["gemini_api_keys"] = ""
    updated["openrouter_api_keys"] = ""
    updated["groq_api_key"] = ""
    updated["nine_router_password"] = ""
    return updated


class OptimizeScenesReq(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    brief: str = Field(default="", max_length=8000)
    feedback: str = Field(default="", max_length=2000)
    total_seconds: int = Field(ge=10, le=60)
    frame_seconds: int = Field(default=10, ge=3, le=60)
    current_scenes: list[str] = Field(default_factory=list, max_length=20)
    ref_count: int = Field(default=0, ge=0, le=8)


def _split_frame_durations(total_seconds: int, frame_seconds: int) -> list[int]:
    durations: list[int] = []
    rem = int(total_seconds)
    step = max(3, min(60, int(frame_seconds)))
    while rem > 0:
        d = min(step, rem)
        durations.append(d)
        rem -= d
    return durations


def _extract_json_scenes(raw_text: str, expected_count: int) -> list[str]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3].strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        data = json.loads(text[start : end + 1])
        scenes = data.get("scenes")
        if isinstance(scenes, list):
            cleaned = [str(x).strip() for x in scenes if str(x).strip()]
            if len(cleaned) >= expected_count:
                return cleaned[:expected_count]
            if cleaned:
                while len(cleaned) < expected_count:
                    cleaned.append(cleaned[-1])
                return cleaned
    raise ValueError("AI không trả về đúng danh sách JSON scenes.")


@app.post("/api/ai/optimize-scenes")
def api_ai_optimize_scenes(req: OptimizeScenesReq):
    from app.ai_pool import complete_with_pool

    settings = db.get_settings()
    durations = _split_frame_durations(req.total_seconds, req.frame_seconds)
    n = len(durations)
    slots_desc = []
    t = 0
    for idx, dur in enumerate(durations, 1):
        slots_desc.append(f"Khung {idx}: {t}s–{t + dur}s ({dur} giây)")
        t += dur

    active_rules = db.list_memory_rules(active_only=True)
    mem_text = "\n".join(f"- {r['rule_text']}" for r in active_rules[:12]) if active_rules else "(Chưa có)"
    source_brief = "\n\n".join(s.strip() for s in req.current_scenes if s.strip()) or req.brief.strip()

    ref_rule = (
        f"The job has {req.ref_count} reference images (numbered 1..{req.ref_count}). "
        "Prefix EVERY scene with `[REF:1]`, `[REF:2]`, or `[REF:1,2]` using ONLY the image(s) whose subject/form belongs in that shot, so characters never morph across conflicting references. "
        if req.ref_count >= 2
        else ""
    )
    system_prompt = (
        "You are a viral vertical 9:16 short-form video director specializing in generative AI video prompts (Muse Video). "
        "Rewrite the concept into EXACTLY the requested number of sequential shots in crisp, natural, cinematic ENGLISH. "
        "Strict craft rules:\n"
        "1. HOOK IN 0-2s: Shot 1 starts mid-action with urgent facial expression and clear visual stakes — never a slow static intro.\n"
        "2. MAX 1-2 PHYSICAL BEATS PER SHOT: Each 10s shot has at most 1-2 concrete physical actions so motion stays weighty, legible, and physically coherent.\n"
        "3. SHOT ANATOMY: Specify Subject (locked appearance/outfit/material), Kinetic Action & facial expression, Camera movement (tracking, whip-pan, low-angle push-in, handheld), Lighting/Texture, and punchy Diegetic SFX.\n"
        "4. POSITIVE VISUAL LANGUAGE ONLY: Never include meta instructions or negative phrasing like 'no text', 'no subtitles', '100% match ref', 'Winner:', or 'do not raise music pitch' — describe only what the camera sees and hears.\n"
        "5. CONTINUITY & PAYOFF: Maintain matching location and lighting across cuts; the final shot delivers an unmistakable, punchy climax/winner payoff.\n"
        + (f"6. REFERENCE BINDING: {ref_rule}\n" if ref_rule else "")
        + 'Return ONLY valid JSON: {"scenes": ["...", "..."]}.'
    )
    fb_block = f"\n\nRevision feedback from previous render (MUST fix):\n{req.feedback.strip()}" if req.feedback.strip() else ""
    user_prompt = (
        f"Title: {req.title.strip()}\n"
        f"Total duration: {req.total_seconds}s · Split into EXACTLY {n} shots:\n"
        + "\n".join(slots_desc)
        + (f"\nReference images attached: {req.ref_count}" if req.ref_count else "")
        + f"\n\nActive Memory rules (follow when relevant):\n{mem_text}"
        + fb_block
        + f"\n\nSource brief / notes:\n{source_brief or req.title.strip()}\n\n"
        f"Return JSON with `scenes` containing EXACTLY {n} cinematic English shot prompts."
    )

    try:
        content, provider_lbl, used_model = complete_with_pool(settings, system_prompt, user_prompt, json_mode=True)
        scenes = _extract_json_scenes(content, n)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc

    return {"ok": True, "provider": provider_lbl, "model": used_model, "durations": durations, "scenes": scenes}


# --- claude-mem Style Feedback Memory Endpoints ---

def _build_memory_payload() -> dict[str, Any]:
    rules = db.list_memory_rules(active_only=False)
    feedbacks = db.list_feedback_entries(limit=200)
    conflicts = detect_active_rule_conflicts(rules)
    return {
        "rules": rules,
        "feedbacks": feedbacks,
        "conflicts": conflicts,
        "stats": {
            "new_feedbacks": sum(1 for f in feedbacks if f.get("status") == "NEW"),
            "total_feedbacks": len(feedbacks),
            "active_rules": sum(1 for r in rules if r.get("active")),
            "total_rules": len(rules),
            "conflict_count": max(sum(1 for r in rules if r.get("conflict_flag")), len(conflicts)),
        },
    }


@app.get("/api/memory")
def api_get_memory():
    return _build_memory_payload()


@app.get("/api/memory/conflicts")
def api_get_memory_conflicts():
    conflicts = detect_active_rule_conflicts()
    return {"ok": True, "has_conflicts": bool(conflicts), "conflicts": conflicts}


class ConsolidateReq(BaseModel):
    reprocess_all: bool = False


@app.post("/api/memory/consolidate")
def api_consolidate_memory(req: ConsolidateReq | None = None):
    summary = consolidate_feedbacks(reprocess_all=False)
    return {"ok": True, "summary": summary, **_build_memory_payload()}


class MemoryRuleCreateReq(BaseModel):
    topic: str = "GENERAL"  # VISUAL | PHYSICS | AUDIO | ENDING | TEXT | GENERAL
    rule_text: str
    rationale: str = ""
    polarity: str = "RULE"
    priority: str = "should"  # must | should | nice_to_have
    scope: str | None = None  # character | setting | style | story | audio | other


@app.post("/api/memory/rules")
def api_create_memory_rule(req: MemoryRuleCreateReq):
    txt = req.rule_text.strip()
    if not txt:
        raise HTTPException(400, "Nội dung quy tắc không được để trống")
    prio = (req.priority or "should").strip().lower()
    if prio not in creative.MEMORY_PRIORITIES:
        raise HTTPException(422, "priority phải là 'must', 'should' hoặc 'nice_to_have'")
    if req.scope is not None and req.scope.strip().lower() not in creative.MEMORY_SCOPES:
        raise HTTPException(422, "scope phải thuộc character|setting|style|story|audio|other")
    resolved_scope = req.scope.strip().lower() if req.scope else _classify_scope(txt, req.topic)

    existing_active = db.list_memory_rules(active_only=True)
    conflict_targets = [
        r for r in existing_active
        if _has_semantic_conflict(
            txt,
            (req.topic or "GENERAL").upper(),
            r["rule_text"],
            r["topic"],
            scope_a=resolved_scope,
            scope_b=r.get("scope"),
            polarity_a=req.polarity,
            polarity_b=r.get("polarity"),
        )
    ]
    for other in conflict_targets:
        db.update_memory_rule(other["id"], conflict_flag=True)

    rule = db.create_memory_rule(
        topic=req.topic,
        rule_text=txt,
        rationale=(req.rationale or "").strip(),
        polarity=req.polarity,
        priority=prio,
        scope=resolved_scope,
        conflict_flag=bool(conflict_targets),
    )
    return {"ok": True, "rule": rule, **_build_memory_payload()}


class MemoryRulePatchReq(BaseModel):
    topic: str | None = None
    rule_text: str | None = None
    rationale: str | None = None
    polarity: str | None = None
    priority: str | None = None
    scope: str | None = None
    active: bool | None = None
    conflict_flag: bool | None = None


@app.patch("/api/memory/rules/{rule_id}")
def api_patch_memory_rule(rule_id: str, req: MemoryRulePatchReq):
    if req.priority is not None and req.priority.strip().lower() not in creative.MEMORY_PRIORITIES:
        raise HTTPException(422, "priority phải là 'must', 'should' hoặc 'nice_to_have'")
    if req.scope is not None and req.scope.strip().lower() not in creative.MEMORY_SCOPES:
        raise HTTPException(422, "scope phải thuộc character|setting|style|story|audio|other")
    patch = {k: v for k, v in req.model_dump().items() if v is not None}
    updated = db.update_memory_rule(rule_id, **patch)
    if not updated:
        raise HTTPException(404, "Memory rule not found")
    return {"ok": True, "rule": updated, **_build_memory_payload()}


@app.delete("/api/memory/rules/{rule_id}")
def api_delete_memory_rule(rule_id: str):
    db.delete_memory_rule(rule_id)
    return {"ok": True, **_build_memory_payload()}


@app.delete("/api/memory/feedbacks/{fb_id}")
def api_delete_feedback_entry(fb_id: str):
    db.delete_feedback_entry(fb_id)
    return {"ok": True, **_build_memory_payload()}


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


# --- Open AI Intake Gateway (Push strategies, scripts & reference images from any AI) ---

def _is_safe_public_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return False
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def _save_intake_images(batch_id: str, raw_images: list[Any], require_jpeg: bool = False) -> list[str]:
    if not raw_images:
        return []
    saved: list[str] = []
    max_bytes = 15 * 1024 * 1024  # 15 MB per image

    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        for idx, item in enumerate(raw_images[:8]):
            url = ""
            b64_raw = ""
            fname = ""
            if isinstance(item, str):
                s = item.strip()
                if s.startswith("http://") or s.startswith("https://"):
                    url = s
                elif s.startswith("data:image/") or len(s) > 120:
                    b64_raw = s
            elif isinstance(item, dict):
                url = str(item.get("url") or "").strip()
                b64_raw = str(item.get("base64") or item.get("data") or "").strip()
                fname = str(item.get("filename") or "").strip()

            if b64_raw:
                b64_data = b64_raw.split(",", 1)[1] if (b64_raw.startswith("data:") and "," in b64_raw) else b64_raw
                try:
                    raw = base64.b64decode(b64_data, validate=False)
                except Exception:
                    continue
                if not raw or len(raw) > max_bytes:
                    continue
                saved.append(_persist_image_bytes(raw, filename=fname or f"ref_{idx + 1}.jpg", kind="ref_image", require_jpeg=require_jpeg))
            elif url and _is_safe_public_url(url):
                try:
                    resp = client.get(url)
                    if resp.status_code != 200:
                        continue
                    content = resp.content
                    if not content or len(content) > max_bytes:
                        continue
                    saved.append(_persist_image_bytes(content, filename=fname or f"ref_{idx + 1}.jpg", kind="ref_image", require_jpeg=require_jpeg))
                except Exception:
                    continue
    return saved


def _resolve_intake_batch(batch_id: str | None, batch_name: str | None) -> dict[str, Any]:
    if batch_id:
        existing = db.get_batch(batch_id)
        if existing:
            return existing
    if batch_name and batch_name.strip():
        target = batch_name.strip()
        for b in db.list_batches():
            if (b.get("name") or "").strip().lower() == target.lower():
                return b
        return db.create_batch(target)
    batches = db.list_batches()
    if batches:
        return batches[0]
    vn_today = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%d/%m")
    return db.create_batch(f"AI Intake {vn_today}")


@app.get("/api/intake/status")
def api_intake_status():
    batches = db.list_batches()
    agents = db.list_agents()
    jobs = db.list_jobs()
    online_agents = [
        {"id": a["id"], "name": a["name"], "status": a["live_status"]}
        for a in agents
        if a.get("live_status") != "OFFLINE"
    ]
    return {
        "ok": True,
        "app_url": PUBLIC_APP_URL,
        "batches": [{"id": b["id"], "name": b["name"], "job_count": b.get("job_count", 0)} for b in batches[:10]],
        "online_agents": online_agents,
        "counts": {
            "queued": sum(1 for j in jobs if j["status"] == "QUEUED"),
            "pending_approval": sum(1 for j in jobs if j["status"] == "PENDING_APPROVAL"),
            "approved": sum(1 for j in jobs if j["status"] == "APPROVED"),
        },
        "video_sources": [{"id": s["id"], "name": s["name"], "kind": s["kind"]} for s in db.list_video_sources()],
    }


@app.post("/api/intake/ideas")
async def api_intake_ideas(request: Request):
    """
    Open AI Intake Endpoint: accepts either a single idea JSON object
    `{title, brief|segments, images?, ...}` OR `{batch_id?, batch_name?, auto_run?, agent_id?, items: [...]}`.
    Supports all optional P0/P1 creative fields (duration_mode, budgets, creative_freedom, creative brief,
    flexible beat segments, bibles, captions, audio, rights, disclosure, experiment metadata).
    """
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(payload, dict):
        raise HTTPException(400, "JSON body must be an object")

    _assert_no_memory_conflicts(allow_conflicts=bool(payload.get("allow_rule_conflicts")))

    raw_items = payload.get("items")
    if raw_items is None:
        if payload.get("title") and (payload.get("brief") or payload.get("segments")):
            raw_items = [payload]
        else:
            raise HTTPException(422, "Provide `items: [{title, brief, ...}]` or `{title, brief}`")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(422, "`items` must be a non-empty list")

    batch = _resolve_intake_batch(payload.get("batch_id"), payload.get("batch_name"))
    settings = db.get_settings()
    default_plats = settings.get("default_platforms") or ["youtube_shorts", "tiktok"]
    default_max_sec = int(settings.get("max_part_seconds") or 45)
    existing_jobs = db.list_jobs()

    created_jobs: list[dict[str, Any]] = []
    for item in raw_items[:20]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        brief = str(item.get("brief") or "").strip()
        if not brief and isinstance(item.get("segments"), list):
            seg_prompts = [str(s.get("prompt") or "").strip() for s in item["segments"] if isinstance(s, dict) and str(s.get("prompt") or "").strip()]
            brief = "\n\n".join(seg_prompts)
        if not title or not brief:
            continue

        source_provider = str(item.get("source_provider") or "muse_hook").strip() or "muse_hook"
        is_muse = source_provider == "muse_hook"
        raw_item = dict(item)
        raw_item["brief"] = brief
        if raw_item.get("max_part_sec") is None and raw_item.get("duration_seconds") is None and raw_item.get("duration_mode") != "range":
            raw_item["max_part_sec"] = 20 if is_muse else default_max_sec

        try:
            norm, warnings = creative.parse_and_validate_creative_payload(
                raw_item,
                is_muse=is_muse,
                existing_jobs=existing_jobs,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        if is_muse:
            mode = "muse_hook"
            max_part = muse.duration(norm["max_part_sec"]) if norm["duration_mode"] == "exact" else norm["max_part_sec"]
        else:
            src = db.get_video_source(source_provider)
            mode = "external_dropin" if (src and src.get("kind") == "flow_dropin") else "auto_code"
            max_part = max(15, min(90, int(norm["max_part_sec"])))

        plats = item.get("platforms") if isinstance(item.get("platforms"), list) and item.get("platforms") else default_plats
        target_accs = item.get("target_account_ids") if isinstance(item.get("target_account_ids"), list) else []

        img_list = item.get("images") or ([] if not item.get("image_url") else [item.get("image_url")])
        saved_paths = _save_intake_images(batch["id"], img_list if isinstance(img_list, list) else [], require_jpeg=(mode == "muse_hook"))

        ext_prompt = build_external_video_prompt(title, brief, max_part)
        job = db.create_job(
            batch_id=batch["id"],
            title=title,
            brief=brief,
            image_paths=saved_paths,
            platforms=plats,
            max_part_sec=max_part,
            source_mode=mode,
            source_provider=source_provider,
            target_account_ids=target_accs,
            external_prompt=ext_prompt,
            duration_mode=norm["duration_mode"],
            duration_target_seconds=norm["duration_target_seconds"],
            duration_min_seconds=norm["duration_min_seconds"],
            duration_max_seconds=norm["duration_max_seconds"],
            source_clip_budget=norm["source_clip_budget"],
            regeneration_budget=norm["regeneration_budget"],
            allow_trim=norm["allow_trim"],
            creative_freedom=norm["creative_freedom"],
            creative_spec=norm["creative_spec"],
            creative_format=norm["creative_format"],
            series_id=norm["series_id"],
            experiment_id=norm["experiment_id"],
            parent_job_id=norm["parent_job_id"],
        )
        existing_jobs.append(job)
        db.append_job_log(job["id"], "INTAKE", f"Pushed via AI Intake API ({len(saved_paths)} image(s))")
        dj = _decorate_job(job)
        created_jobs.append({
            "id": dj["id"],
            "title": dj["title"],
            "status": dj["status"],
            "max_part_sec": dj["max_part_sec"],
            "duration_mode": dj["duration_mode"],
            "creative_freedom": dj["creative_freedom"],
            "source_clip_budget": dj.get("source_clip_budget"),
            "regeneration_budget": dj.get("regeneration_budget", 0),
            "validation_warnings": warnings,
            "image_count": len(saved_paths),
            "image_urls": dj["image_urls"],
        })

    if not created_jobs:
        raise HTTPException(422, "No valid items with both `title` and `brief`")

    dispatched_cmd = None
    if payload.get("auto_run"):
        target_agent = str(payload.get("agent_id") or "any")
        online = [a for a in db.list_agents() if a.get("live_status") != "OFFLINE"]
        if online:
            dispatched_cmd = db.enqueue_agent_command(
                target_agent_id=target_agent,
                command="run_batch",
                batch_id=batch["id"],
                trigger_source="ai_intake",
            )

    return {
        "ok": True,
        "batch_id": batch["id"],
        "batch_name": batch["name"],
        "created_count": len(created_jobs),
        "jobs": created_jobs,
        "auto_run_dispatched": bool(dispatched_cmd),
        "app_url": f"{PUBLIC_APP_URL}/#ideas",
    }


@app.post("/api/intake/upload")
async def api_intake_upload(
    title: str = Form(...),
    brief: str = Form(...),
    batch_id: str = Form(""),
    batch_name: str = Form(""),
    max_part_sec: int = Form(20),
    source_provider: str = Form("muse_hook"),
    auto_run: bool = Form(False),
    duration_mode: str | None = Form(None),
    duration_target_seconds: int | None = Form(None),
    duration_min_seconds: int | None = Form(None),
    duration_max_seconds: int | None = Form(None),
    source_clip_budget: int | None = Form(None),
    regeneration_budget: int | None = Form(None),
    allow_trim: bool | None = Form(None),
    creative_freedom: str | None = Form(None),
    creative_spec_json: str | None = Form(None),
    allow_rule_conflicts: bool = Form(False),
    images: list[UploadFile] = File(default=[]),
):
    """Multipart alternative for AI/CLI tools pushing binary local image files directly."""
    _assert_no_memory_conflicts(allow_conflicts=allow_rule_conflicts)
    batch = _resolve_intake_batch(batch_id or None, batch_name or None)
    is_muse = source_provider == "muse_hook"

    raw_creative = _merge_form_creative_payload(
        brief=brief.strip(),
        max_part_sec=max_part_sec,
        duration_mode=duration_mode,
        duration_target_seconds=duration_target_seconds,
        duration_min_seconds=duration_min_seconds,
        duration_max_seconds=duration_max_seconds,
        source_clip_budget=source_clip_budget,
        regeneration_budget=regeneration_budget,
        allow_trim=allow_trim,
        creative_freedom=creative_freedom,
        creative_spec_json=creative_spec_json,
    )
    existing_for_dup = db.list_jobs() if raw_creative.get("creative") else None
    try:
        norm, warnings = creative.parse_and_validate_creative_payload(
            raw_creative,
            is_muse=is_muse,
            existing_jobs=existing_for_dup,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    saved_paths: list[str] = []
    if images:
        for idx, up in enumerate(images[:8]):
            if not up.filename:
                continue
            raw = await up.read()
            if not raw:
                continue
            saved_paths.append(_persist_image_bytes(raw, filename=up.filename or f"ref_{idx + 1}.jpg", kind="ref_image", require_jpeg=is_muse))

    settings = db.get_settings()
    plats = settings.get("default_platforms") or ["youtube_shorts", "tiktok"]
    if is_muse:
        mode = "muse_hook"
        final_sec = muse.duration(norm["max_part_sec"]) if norm["duration_mode"] == "exact" else norm["max_part_sec"]
    else:
        src = db.get_video_source(source_provider)
        mode = "external_dropin" if (src and src.get("kind") == "flow_dropin") else "auto_code"
        final_sec = max(15, min(90, int(norm["max_part_sec"])))
    ext_prompt = build_external_video_prompt(title.strip(), brief.strip(), final_sec)
    job = db.create_job(
        batch_id=batch["id"],
        title=title.strip(),
        brief=brief.strip(),
        image_paths=saved_paths,
        platforms=plats,
        max_part_sec=final_sec,
        source_mode=mode,
        source_provider=source_provider,
        external_prompt=ext_prompt,
        duration_mode=norm["duration_mode"],
        duration_target_seconds=norm["duration_target_seconds"],
        duration_min_seconds=norm["duration_min_seconds"],
        duration_max_seconds=norm["duration_max_seconds"],
        source_clip_budget=norm["source_clip_budget"],
        regeneration_budget=norm["regeneration_budget"],
        allow_trim=norm["allow_trim"],
        creative_freedom=norm["creative_freedom"],
        creative_spec=norm["creative_spec"],
        creative_format=norm["creative_format"],
        series_id=norm["series_id"],
        experiment_id=norm["experiment_id"],
        parent_job_id=norm["parent_job_id"],
    )
    db.append_job_log(job["id"], "INTAKE", f"Pushed via AI Intake Upload ({len(saved_paths)} image(s))")

    dispatched = False
    if auto_run and any(a.get("live_status") != "OFFLINE" for a in db.list_agents()):
        db.enqueue_agent_command(
            target_agent_id="any",
            command="run_batch",
            batch_id=batch["id"],
            trigger_source="ai_intake",
        )
        dispatched = True

    dj = _decorate_job(job)
    return {
        "ok": True,
        "batch_id": batch["id"],
        "batch_name": batch["name"],
        "job": {
            "id": dj["id"],
            "title": dj["title"],
            "status": dj["status"],
            "duration_mode": dj["duration_mode"],
            "creative_freedom": dj["creative_freedom"],
            "validation_warnings": warnings,
            "image_count": len(saved_paths),
            "image_urls": dj["image_urls"],
        },
        "auto_run_dispatched": dispatched,
        "app_url": f"{PUBLIC_APP_URL}/#ideas",
    }


@app.get("/api/intake/openapi.json")
def api_intake_openapi():
    """Minimal OpenAPI 3.1 schema ready to import into ChatGPT Custom GPT Actions, Claude, or n8n."""
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "VideoGen Studio AI Intake API",
            "version": "1.0.0",
            "description": "Push game video ideas, scripts, and reference images directly into VideoGen Studio scheduled batches.",
        },
        "servers": [{"url": PUBLIC_APP_URL}],
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            }
        },
        "security": [{"ApiKeyAuth": []}],
        "paths": {
            "/api/intake/status": {
                "get": {
                    "operationId": "getIntakeStatus",
                    "summary": "List active batches, queued counts, and online agents",
                    "responses": {"200": {"description": "Current pipeline status"}},
                }
            },
            "/api/intake/ideas": {
                "post": {
                    "operationId": "pushGameIdeas",
                    "summary": "Push one or more game video scripts + reference images into a scheduled batch",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "batch_id": {"type": "string", "description": "Optional existing batch ID"},
                                        "batch_name": {"type": "string", "description": "Optional batch name (reused or created)"},
                                        "auto_run": {"type": "boolean", "default": False, "description": "Dispatch immediately if an agent is online"},
                                        "items": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "required": ["title"],
                                                "properties": {
                                                    "title": {"type": "string"},
                                                    "brief": {"type": "string"},
                                                    "max_part_sec": {"type": "integer", "default": 26},
                                                    "duration_mode": {"type": "string", "enum": ["exact", "range"], "default": "exact"},
                                                    "duration_target_seconds": {"type": "integer"},
                                                    "duration_min_seconds": {"type": "integer"},
                                                    "duration_max_seconds": {"type": "integer"},
                                                    "source_clip_budget": {"type": "integer"},
                                                    "regeneration_budget": {"type": "integer", "default": 0},
                                                    "allow_trim": {"type": "boolean"},
                                                    "creative_freedom": {"type": "string", "enum": ["strict", "balanced", "high"], "default": "strict"},
                                                    "must_keep": {"type": "array", "items": {"type": "string"}},
                                                    "can_change": {"type": "array", "items": {"type": "string"}},
                                                    "avoid": {"type": "array", "items": {"type": "string"}},
                                                    "creative": {"type": "object"},
                                                    "segments": {"type": "array", "items": {"type": "object"}},
                                                    "character_bible": {"type": "object"},
                                                    "set_bible": {"type": "object"},
                                                    "captions": {"type": "object"},
                                                    "audio": {"type": "object"},
                                                    "rights": {"type": "object"},
                                                    "disclosure": {"type": "object"},
                                                    "experiment_id": {"type": "string"},
                                                    "hypothesis": {"type": "string"},
                                                    "variant_id": {"type": "string"},
                                                    "changed_variable": {"type": "string"},
                                                    "parent_job_id": {"type": "string"},
                                                    "images": {
                                                        "type": "array",
                                                        "items": {
                                                            "type": "object",
                                                            "properties": {
                                                                "url": {"type": "string"},
                                                                "filename": {"type": "string"},
                                                                "base64": {"type": "string"},
                                                            },
                                                        },
                                                    },
                                                },
                                            },
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Queued jobs created"}},
                }
            },
        },
    }


# --- Personal AI Coding Accounts & 9Router Quota Tracker (Settings UI) ---

class AiAccountCreateReq(BaseModel):
    provider: str = Field(default="codex", max_length=60)
    label: str = Field(min_length=1, max_length=160)
    email: str = Field(default="", max_length=160)
    plan_name: str = Field(default="", max_length=80)
    renewal_date: str = Field(default="", max_length=20)
    billing_cycle: str = Field(default="monthly", max_length=20)
    cost_amount: float = Field(default=0.0, ge=0.0)
    cost_currency: str = Field(default="USD", max_length=10)
    status: str = Field(default="active", max_length=20)
    notes: str = Field(default="", max_length=1000)
    quotas: list[dict[str, Any]] | None = None


class AiAccountUpdateReq(BaseModel):
    provider: str | None = Field(default=None, max_length=60)
    label: str | None = Field(default=None, max_length=160)
    email: str | None = Field(default=None, max_length=160)
    plan_name: str | None = Field(default=None, max_length=80)
    renewal_date: str | None = Field(default=None, max_length=20)
    billing_cycle: str | None = Field(default=None, max_length=20)
    cost_amount: float | None = Field(default=None, ge=0.0)
    cost_currency: str | None = Field(default=None, max_length=10)
    status: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=1000)
    quotas: list[dict[str, Any]] | None = None


class SyncNineRouterReq(BaseModel):
    url: str | None = Field(default=None, max_length=400)
    password: str | None = Field(default=None, max_length=300)
    alert_days: int | None = Field(default=None, ge=0, le=60)
    force: bool = False


def _build_ai_accounts_response(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.integrations.nine_router import decorate_ai_account, summarize_ai_accounts

    s = settings if settings is not None else db.get_settings()
    alert_days = int(s.get("ai_renewal_alert_days") or 3)
    raw = db.list_ai_coding_accounts()
    decorated = [decorate_ai_account(a, alert_days=alert_days) for a in raw]
    # Sort: overdue/today/soon first by days_left, then by provider & label
    order_rank = {"overdue": 0, "today": 1, "soon": 2, "ok": 3, "unset": 4}
    decorated.sort(
        key=lambda a: (
            order_rank.get(a.get("renewal_state") or "unset", 5),
            a.get("days_left") if isinstance(a.get("days_left"), int) else 99999,
            (a.get("provider") or ""),
            (a.get("label") or "").lower(),
        )
    )
    return {
        "accounts": decorated,
        "summary": summarize_ai_accounts(decorated),
        "config": {
            "nine_router_url": (s.get("nine_router_url") or "").strip(),
            "has_nine_router_password": bool((s.get("nine_router_password") or "").strip()),
            "ai_renewal_alert_days": alert_days,
        },
    }


@app.get("/api/ai-accounts")
def api_list_ai_accounts():
    return _build_ai_accounts_response()


@app.post("/api/ai-accounts")
def api_create_ai_account(req: AiAccountCreateReq):
    from app.integrations.nine_router import decorate_ai_account

    created = db.create_ai_coding_account(
        provider=req.provider,
        label=req.label,
        source="manual",
        email=req.email,
        plan_name=req.plan_name,
        renewal_date=req.renewal_date,
        billing_cycle=req.billing_cycle,
        cost_amount=req.cost_amount,
        cost_currency=req.cost_currency,
        status=req.status,
        quotas=req.quotas or [],
        notes=req.notes,
    )
    s = db.get_settings()
    return {
        "ok": True,
        "account": decorate_ai_account(created, alert_days=int(s.get("ai_renewal_alert_days") or 3)),
        **_build_ai_accounts_response(s),
    }


@app.patch("/api/ai-accounts/{account_id}")
def api_update_ai_account(account_id: str, req: AiAccountUpdateReq):
    from app.integrations.nine_router import decorate_ai_account

    patch = req.model_dump(exclude_none=True)
    updated = db.update_ai_coding_account(account_id, patch)
    if not updated:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản AI.")
    s = db.get_settings()
    return {
        "ok": True,
        "account": decorate_ai_account(updated, alert_days=int(s.get("ai_renewal_alert_days") or 3)),
        **_build_ai_accounts_response(s),
    }


@app.post("/api/ai-accounts/{account_id}/renew")
def api_renew_ai_account(account_id: str):
    from app.integrations.nine_router import decorate_ai_account

    updated = db.advance_ai_coding_account_renewal(account_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản AI.")
    s = db.get_settings()
    return {
        "ok": True,
        "account": decorate_ai_account(updated, alert_days=int(s.get("ai_renewal_alert_days") or 3)),
        **_build_ai_accounts_response(s),
    }


@app.delete("/api/ai-accounts/{account_id}")
def api_delete_ai_account(account_id: str):
    ok = db.delete_ai_coding_account(account_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản AI.")
    return {"ok": True, **_build_ai_accounts_response()}


@app.post("/api/ai-accounts/sync-9router")
def api_sync_nine_router(req: SyncNineRouterReq | None = None):
    from app.integrations.nine_router import normalize_nine_router_url, sync_from_nine_router

    body = req or SyncNineRouterReq()
    s = db.get_settings()
    raw_url = (body.url if body.url is not None else s.get("nine_router_url") or "").strip()
    pwd = (body.password if (body.password and body.password.strip()) else s.get("nine_router_password") or "").strip()

    if not raw_url:
        raise HTTPException(status_code=400, detail="Vui lòng nhập URL 9Router trên Render (ví dụ: https://my-9router.onrender.com).")
    if not pwd:
        raise HTTPException(status_code=400, detail="Vui lòng nhập mật khẩu dashboard 9Router.")

    try:
        norm_url = normalize_nine_router_url(raw_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Persist updated 9Router config before/with sync so user doesn't have to hit Save twice
    cfg_patch: dict[str, Any] = {"nine_router_url": norm_url}
    if body.password and body.password.strip():
        cfg_patch["nine_router_password"] = body.password.strip()
    if body.alert_days is not None:
        cfg_patch["ai_renewal_alert_days"] = int(body.alert_days)
    s = db.update_settings(cfg_patch)

    try:
        sync_res = sync_from_nine_router(norm_url, pwd, force_refresh=body.force)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    synced_at = db.utc_now()
    for item in sync_res.get("items") or []:
        db.upsert_synced_ai_coding_account(
            source="9router",
            external_id=item["external_id"],
            provider=item["provider"],
            label=item["label"],
            email=item.get("email") or "",
            plan_name=item.get("plan_name") or "",
            status=item.get("status") or "active",
            quotas=item.get("quotas") or [],
            usage_message=item.get("usage_message") or "",
            synced_at=synced_at,
        )

    payload = _build_ai_accounts_response(s)
    return {
        "ok": True,
        "synced_count": len(sync_res.get("items") or []),
        "total_connections": sync_res.get("total_connections", 0),
        "sync_errors": sync_res.get("errors") or [],
        "synced_at": synced_at,
        **payload,
    }


@app.post("/api/ai-accounts/notify-renewals")
def api_notify_ai_account_renewals():
    from app.integrations.nine_router import build_renewal_notification_text
    from app.integrations.notifier import send_messenger_message, send_telegram_message

    s = db.get_settings()
    payload = _build_ai_accounts_response(s)
    alert_days = int(s.get("ai_renewal_alert_days") or 3)
    msg = build_renewal_notification_text(payload["accounts"], alert_days=alert_days)

    results: dict[str, Any] = {}
    if s.get("telegram_enabled"):
        results["telegram"] = send_telegram_message(
            bot_token=s.get("telegram_bot_token", ""),
            chat_id=s.get("telegram_chat_id", ""),
            text=msg,
        )
    if s.get("messenger_enabled"):
        results["messenger"] = send_messenger_message(
            page_access_token=s.get("messenger_page_access_token", ""),
            recipient_psid=s.get("messenger_recipient_psid", ""),
            text=msg,
            buttons=[{"type": "web_url", "url": f"{PUBLIC_APP_URL}/#settings", "title": "Mở Cài đặt"}],
        )
    if not results:
        raise HTTPException(
            status_code=400,
            detail="Chưa bật Telegram hoặc Messenger trong mục Thông báo điện thoại.",
        )
    ok = any(r.get("ok") for r in results.values())
    return {"ok": ok, "message": msg, "channels": results}


# --- P2: Publications, Time-Series Analytics Snapshots & Controlled Experiments ---

class PublicationCreateReq(BaseModel):
    job_id: str = Field(min_length=1, max_length=128)
    platform: str = Field(min_length=1, max_length=64)
    account_id: str | None = Field(default=None, max_length=128)
    publish_task_id: str | None = Field(default=None, max_length=128)
    post_id: str | None = Field(default=None, max_length=200)
    post_url: str | None = Field(default=None, max_length=1000)
    published_at: str | None = Field(default=None, max_length=64)
    caption: str = Field(default="", max_length=4000)
    disclosure_enabled: bool | None = None
    disclosure: dict[str, Any] | None = None


@app.post("/api/publications")
def api_create_publication(req: PublicationCreateReq):
    job = db.get_job(req.job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job_disc = job.get("disclosure") if isinstance(job.get("disclosure"), dict) else None
    disc = req.disclosure if req.disclosure is not None else job_disc
    if req.disclosure_enabled is not None:
        disc_enabled = bool(req.disclosure_enabled)
    elif disc:
        disc_enabled = bool(disc.get("platform_label_required") or disc.get("ai_generated"))
    else:
        disc_enabled = False
    pub = db.create_publication(
        job_id=req.job_id,
        publish_task_id=req.publish_task_id,
        platform=req.platform,
        account_id=req.account_id,
        post_id=req.post_id,
        post_url=req.post_url,
        published_at=req.published_at,
        caption=req.caption,
        disclosure_enabled=disc_enabled,
        disclosure=disc,
    )
    return {"ok": True, "publication": pub}


@app.get("/api/publications")
def api_list_publications(
    job_id: str | None = None,
    platform: str | None = None,
    account_id: str | None = None,
):
    return {"publications": db.list_publications(job_id=job_id, platform=platform, account_id=account_id)}


@app.get("/api/jobs/{job_id}/publications")
def api_list_job_publications(job_id: str):
    if not db.get_job(job_id):
        raise HTTPException(404, "Job not found")
    return {"publications": db.list_publications(job_id=job_id)}


class AnalyticsSnapshotCreateReq(BaseModel):
    job_id: str | None = Field(default=None, max_length=128)
    publication_id: str | None = Field(default=None, max_length=128)
    platform: str = Field(default="", max_length=64)
    account_id: str | None = Field(default=None, max_length=128)
    window_label: str = Field(default="custom", max_length=32)  # 24h | 72h | 7d | custom
    captured_at: str | None = Field(default=None, max_length=64)
    views: int = Field(default=0, ge=0)
    unique_viewers: int | None = Field(default=None, ge=0)
    avg_view_duration_sec: float | None = Field(default=None, ge=0)
    completion_rate: float | None = Field(default=None, ge=0, le=100)
    likes: int = Field(default=0, ge=0)
    comments: int = Field(default=0, ge=0)
    shares: int = Field(default=0, ge=0)
    saves: int = Field(default=0, ge=0)
    follows: int = Field(default=0, ge=0)
    traffic_source: dict[str, Any] = Field(default_factory=dict)
    retention_curve: list[creative.RetentionPoint] = Field(default_factory=list, max_length=300)
    biggest_drop_second: float | None = Field(default=None, ge=0)
    biggest_drop_beat: str | None = Field(default=None, max_length=64)
    raw_metrics: dict[str, Any] = Field(default_factory=dict)


def _save_analytics_snapshot_for_job(job_id: str, req: AnalyticsSnapshotCreateReq) -> dict[str, Any]:
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    win = (req.window_label or "custom").strip().lower()
    if win not in creative.ANALYTICS_WINDOWS:
        raise HTTPException(422, "window_label phải là '24h', '72h', '7d' hoặc 'custom'")

    pub = db.get_publication(req.publication_id) if req.publication_id else None
    if req.publication_id and not pub:
        raise HTTPException(404, "Publication not found")

    platform = req.platform.strip() or (pub.get("platform") if pub else "") or ((job.get("creative") or {}).get("platform") if isinstance(job.get("creative"), dict) else "") or ""
    account_id = req.account_id or (pub.get("account_id") if pub else None)

    # Normalize completion_rate to 0..100 if given as 0..1 ratio
    comp_rate = req.completion_rate
    if comp_rate is not None and 0.0 < comp_rate <= 1.0:
        comp_rate = round(comp_rate * 100.0, 2)

    curve_dicts = [p.model_dump(exclude_none=True) for p in req.retention_curve]
    beat_timings = None
    qa_rep = job.get("qa_report")
    if isinstance(qa_rep, dict) and isinstance(qa_rep.get("creative_report"), dict):
        beat_timings = qa_rep["creative_report"].get("beat_timings")
    drop_info = creative.analyze_retention_drop(
        curve_dicts,
        beat_timings=beat_timings,
        segments=job.get("segments") if isinstance(job.get("segments"), list) else None,
    )
    drop_sec = req.biggest_drop_second if req.biggest_drop_second is not None else drop_info["biggest_drop_second"]
    drop_beat = req.biggest_drop_beat or drop_info["biggest_drop_beat"]
    drop_delta = drop_info["biggest_drop_delta"]

    snap = db.create_analytics_snapshot(
        job_id=job_id,
        publication_id=req.publication_id,
        platform=platform,
        account_id=account_id,
        window_label=win,
        captured_at=req.captured_at,
        views=req.views,
        unique_viewers=req.unique_viewers,
        avg_view_duration_sec=req.avg_view_duration_sec,
        completion_rate=comp_rate,
        likes=req.likes,
        comments=req.comments,
        shares=req.shares,
        saves=req.saves,
        follows=req.follows,
        traffic_source=req.traffic_source,
        retention_curve=curve_dicts,
        biggest_drop_second=drop_sec,
        biggest_drop_beat=drop_beat,
        biggest_drop_delta=drop_delta,
        raw_metrics=req.raw_metrics,
    )
    snap["rates_per_1k"] = creative.compute_snapshot_rates(snap)
    return snap


@app.post("/api/analytics/snapshots")
def api_create_analytics_snapshot(req: AnalyticsSnapshotCreateReq):
    if not (req.job_id or "").strip():
        raise HTTPException(422, "job_id is required")
    snap = _save_analytics_snapshot_for_job(req.job_id.strip(), req)
    return {"ok": True, "snapshot": snap}


@app.post("/api/jobs/{job_id}/analytics")
def api_create_job_analytics_snapshot(job_id: str, req: AnalyticsSnapshotCreateReq):
    snap = _save_analytics_snapshot_for_job(job_id, req)
    return {"ok": True, "snapshot": snap}


@app.get("/api/jobs/{job_id}/analytics")
def api_get_job_analytics(job_id: str, window_label: str | None = None):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    snaps = db.list_analytics_snapshots(job_id=job_id, window_label=window_label)
    for s in snaps:
        s["rates_per_1k"] = creative.compute_snapshot_rates(s)
    pubs = db.list_publications(job_id=job_id)
    latest = snaps[-1] if snaps else None
    bench_snaps = db.list_benchmark_snapshots(
        account_id=latest.get("account_id") if latest else None,
        platform=latest.get("platform") if latest and latest.get("platform") else None,
        creative_format=job.get("creative_format"),
        window_label=latest.get("window_label") if latest and latest.get("window_label") != "custom" else None,
        exclude_job_id=job_id,
    )
    if not bench_snaps and latest and latest.get("window_label") != "custom":
        bench_snaps = db.list_benchmark_snapshots(
            account_id=latest.get("account_id"),
            platform=latest.get("platform") or None,
            creative_format=job.get("creative_format"),
            window_label=None,
            exclude_job_id=job_id,
        )
    benchmarks = creative.compute_median_benchmarks(bench_snaps)
    feedback = creative.build_data_driven_feedback(latest, benchmarks)
    return {
        "job_id": job_id,
        "creative_format": job.get("creative_format"),
        "publications": pubs,
        "snapshots": snaps,
        "benchmarks": benchmarks,
        "feedback": feedback,
    }


@app.get("/api/experiments")
def api_list_experiments():
    jobs = db.list_jobs()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for j in jobs:
        eid = (j.get("experiment_id") or "").strip()
        if eid:
            grouped.setdefault(eid, []).append(j)
    experiments = []
    for eid, ejobs in grouped.items():
        experiments.append({
            "experiment_id": eid,
            "job_count": len(ejobs),
            "formats": sorted({j.get("creative_format") or "other" for j in ejobs}),
            "variants": [
                {
                    "job_id": j["id"],
                    "title": j["title"],
                    "status": j["status"],
                    "variant_id": (j.get("experiment") or {}).get("variant_id"),
                    "changed_variable": (j.get("experiment") or {}).get("changed_variable"),
                    "hypothesis": (j.get("experiment") or {}).get("hypothesis"),
                    "parent_job_id": j.get("parent_job_id"),
                }
                for j in ejobs
            ],
        })
    return {"experiments": experiments, "plans": db.list_experiment_plans()}


class ExperimentPlanHypothesis(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    hypothesis: str = Field(min_length=1, max_length=600)
    changed_variable: str = Field(default="hook", max_length=128)
    hook_type: str = Field(default="impossible", max_length=64)
    open_loop: str = Field(default="", max_length=400)
    payoff: str = Field(default="", max_length=500)
    brief: str = Field(default="", max_length=4000)
    segments: list[dict[str, Any]] | None = None


class ExperimentPlanFormat(BaseModel):
    format: str = Field(min_length=1, max_length=64)
    hypotheses: list[ExperimentPlanHypothesis] = Field(min_length=1, max_length=10)


class ExperimentPlanCreateReq(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    account_id: str | None = None
    platform: str = Field(default="multi", max_length=64)
    evaluation_window_hours: int = Field(default=72, ge=24, le=168)
    duration_min_seconds: int = Field(default=20, ge=10, le=30)
    duration_max_seconds: int = Field(default=30, ge=15, le=45)
    regeneration_budget: int = Field(default=1, ge=0, le=3)
    creative_freedom: str = Field(default="balanced", max_length=32)
    auto_create_jobs: bool = True
    formats: list[ExperimentPlanFormat] = Field(min_length=1, max_length=6)


@app.post("/api/experiments/plans")
def api_create_experiment_plan(req: ExperimentPlanCreateReq):
    if req.duration_min_seconds > req.duration_max_seconds:
        raise HTTPException(422, "duration_min_seconds must be <= duration_max_seconds")
    if req.auto_create_jobs:
        _assert_no_memory_conflicts()
    batch = db.create_batch(f"Test Plan: {req.name.strip()}") if req.auto_create_jobs else None
    plan_id_placeholder = db.new_id("exp")
    created_job_ids: list[str] = []
    format_jobs: dict[str, list[str]] = {}

    if req.auto_create_jobs and batch:
        for fmt_spec in req.formats:
            fmt_name = fmt_spec.format.strip().lower()
            if fmt_name not in creative.CREATIVE_FORMATS:
                raise HTTPException(422, f"Unsupported format: {fmt_name}")
            format_jobs[fmt_name] = []
            for idx, hyp in enumerate(fmt_spec.hypotheses, 1):
                brief_text = (hyp.brief or "").strip() or (
                    f"Hook ({hyp.hook_type}): {hyp.open_loop or hyp.hypothesis}\n\n"
                    f"Escalation: Build tension cleanly with 1-2 clear physical actions.\n\n"
                    f"Payoff: {hyp.payoff or 'Clear unexpected payoff.'}"
                )
                raw_item: dict[str, Any] = {
                    "brief": brief_text,
                    "duration_mode": "range",
                    "duration_min_seconds": req.duration_min_seconds,
                    "duration_max_seconds": req.duration_max_seconds,
                    "duration_target_seconds": (req.duration_min_seconds + req.duration_max_seconds) // 2,
                    "source_clip_budget": max(2, min(3, (req.duration_max_seconds + 9) // 10)),
                    "regeneration_budget": req.regeneration_budget,
                    "allow_trim": True,
                    "creative_freedom": req.creative_freedom,
                    "creative": {
                        "format": fmt_name,
                        "platform": req.platform,
                        "hook_type": hyp.hook_type if hyp.hook_type in creative.HOOK_TYPES else "other",
                        "open_loop": hyp.open_loop or hyp.hypothesis,
                        "payoff": hyp.payoff or "Clear payoff matching the open loop",
                    },
                    "experiment": {
                        "experiment_id": plan_id_placeholder,
                        "hypothesis": hyp.hypothesis,
                        "variant_id": f"{fmt_name}_v{idx}",
                        "changed_variable": hyp.changed_variable,
                    },
                }
                if hyp.segments:
                    raw_item["segments"] = hyp.segments
                try:
                    norm, _ = creative.parse_and_validate_creative_payload(raw_item, is_muse=True)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                job = db.create_job(
                    batch_id=batch["id"],
                    title=hyp.title.strip(),
                    brief=brief_text,
                    image_paths=[],
                    platforms=[req.platform] if req.platform != "multi" else ["youtube_shorts", "tiktok"],
                    max_part_sec=norm["max_part_sec"],
                    source_mode="muse_hook",
                    source_provider="muse_hook",
                    duration_mode=norm["duration_mode"],
                    duration_target_seconds=norm["duration_target_seconds"],
                    duration_min_seconds=norm["duration_min_seconds"],
                    duration_max_seconds=norm["duration_max_seconds"],
                    source_clip_budget=norm["source_clip_budget"],
                    regeneration_budget=norm["regeneration_budget"],
                    allow_trim=norm["allow_trim"],
                    creative_freedom=norm["creative_freedom"],
                    creative_spec=norm["creative_spec"],
                    creative_format=fmt_name,
                    experiment_id=plan_id_placeholder,
                )
                created_job_ids.append(job["id"])
                format_jobs[fmt_name].append(job["id"])

    plan = db.create_experiment_plan(
        name=req.name.strip(),
        batch_id=batch["id"] if batch else None,
        account_id=req.account_id,
        platform=req.platform,
        evaluation_window_hours=req.evaluation_window_hours,
        status="RUNNING" if created_job_ids else "PLANNED",
        config={
            "experiment_id": plan_id_placeholder,
            "duration_min_seconds": req.duration_min_seconds,
            "duration_max_seconds": req.duration_max_seconds,
            "creative_freedom": req.creative_freedom,
            "formats": [f.model_dump() for f in req.formats],
            "format_jobs": format_jobs,
            "job_ids": created_job_ids,
        },
    )
    return {"ok": True, "plan": plan, "batch_id": batch["id"] if batch else None, "created_job_ids": created_job_ids}


@app.get("/api/experiments/plans")
def api_list_experiment_plans():
    return {"plans": db.list_experiment_plans()}


@app.get("/api/experiments/plans/{plan_id}/evaluate")
def api_evaluate_experiment_plan(plan_id: str, window_label: str = "72h"):
    plan = db.get_experiment_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Experiment plan not found")
    cfg = plan.get("config") or {}
    exp_id = cfg.get("experiment_id")
    plan_jobs = db.list_jobs_by_experiment(exp_id) if exp_id else []
    if not plan_jobs and cfg.get("job_ids"):
        plan_jobs = [j for jid in cfg["job_ids"] if (j := db.get_job(jid))]

    # Collect target-window (e.g. 72h) or latest snapshot for each job
    job_snaps: dict[str, dict[str, Any]] = {}
    for j in plan_jobs:
        snaps = db.list_analytics_snapshots(job_id=j["id"])
        preferred = [s for s in snaps if s.get("window_label") == window_label.lower()]
        chosen = preferred[-1] if preferred else (snaps[-1] if snaps else None)
        if chosen:
            chosen["rates_per_1k"] = creative.compute_snapshot_rates(chosen)
            job_snaps[j["id"]] = chosen

    # Channel baseline median: prefer channel history if account_id given, else plan-wide observed snapshots
    channel_snaps = db.list_benchmark_snapshots(
        account_id=plan.get("account_id"),
        platform=plan.get("platform") if plan.get("platform") and plan.get("platform") != "multi" else None,
        window_label=window_label.lower() if window_label.lower() != "custom" else None,
    )
    baseline_pool = channel_snaps if len(channel_snaps) >= 2 else list(job_snaps.values())
    channel_median = creative.compute_median_benchmarks(baseline_pool)

    by_format: dict[str, list[dict[str, Any]]] = {}
    for j in plan_jobs:
        fmt = j.get("creative_format") or "other"
        by_format.setdefault(fmt, []).append(j)

    format_results: list[dict[str, Any]] = []
    for fmt, fjobs in by_format.items():
        fsnaps = [job_snaps[j["id"]] for j in fjobs if j["id"] in job_snaps]
        fmed = creative.compute_median_benchmarks(fsnaps)
        # Multi-metric scoring vs channel median (NOT views-only!)
        checks = []
        for metric_key in (
            "median_avg_view_duration_sec",
            "median_completion_rate",
            "median_shares_per_1k",
            "median_saves_per_1k",
            "median_follows_per_1k",
        ):
            fv = fmed.get(metric_key)
            cv = channel_median.get(metric_key)
            if fv is not None and cv is not None and cv > 0:
                checks.append(fv >= cv)
        if not fsnaps:
            recommendation = "awaiting_72h_data"
        elif checks and sum(checks) >= max(1, (len(checks) + 1) // 2):
            recommendation = "keep_and_scale"
        elif checks and sum(checks) >= 1:
            recommendation = "iterate"
        else:
            recommendation = "pause" if checks else "insufficient_benchmark_data"

        format_results.append({
            "format": fmt,
            "job_count": len(fjobs),
            "measured_count": len(fsnaps),
            "format_medians": fmed,
            "signals_above_channel_median": sum(checks),
            "signals_compared": len(checks),
            "recommendation": recommendation,
        })

    return {
        "plan_id": plan_id,
        "name": plan["name"],
        "evaluation_window_hours": plan["evaluation_window_hours"],
        "window_label": window_label,
        "channel_median": channel_median,
        "formats": format_results,
    }


@app.get("/api/experiments/{experiment_id}")
def api_get_experiment(experiment_id: str):
    ejobs = db.list_jobs_by_experiment(experiment_id)
    if not ejobs:
        raise HTTPException(404, "Experiment not found")
    variants = []
    for j in ejobs:
        snaps = db.list_analytics_snapshots(job_id=j["id"])
        latest = snaps[-1] if snaps else None
        if latest:
            latest["rates_per_1k"] = creative.compute_snapshot_rates(latest)
        variants.append({
            "job_id": j["id"],
            "title": j["title"],
            "status": j["status"],
            "creative_format": j.get("creative_format"),
            "experiment": j.get("experiment") or {},
            "latest_analytics": latest,
            "snapshot_count": len(snaps),
        })
    return {"experiment_id": experiment_id, "variants": variants}


