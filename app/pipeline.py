from __future__ import annotations

import shutil
import base64
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app import db
from app.integrations import muse_drive
from app.agents.antigravity_bridge import dispatch_to_antigravity
from app.agents.coder import build_external_video_prompt, generate_and_render_game
from app.agents.reviewer import review_job_outputs
from app.config import RAW_IMPORTS_DIR, STAGING_DIR
from app.integrations.gdrive import upload_job_to_gdrive
from app.integrations.notifier import notify_job_ready
from app.integrations.publisher import build_english_metadata, has_auto_publish_creds, publish_task_now
from app.integrations.tts import (
    build_kenburns_video_from_images,
    dub_video_with_voiceover,
    synthesize_speech,
)
from app.integrations.video_sources import fetch_video_from_external_source
from app.video_sdk.harness import run_simulation_harness
from app.video_sdk.rules import contains_vietnamese
from app.video_sdk.video_post import probe_media, process_raw_video_dropin

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="video_worker")
_scheduler = BackgroundScheduler()
_lock = threading.Lock()
_active_jobs: set[str] = set()


def _log(job_id: str, stage: str, msg: str) -> None:
    db.append_job_log(job_id, stage, msg)


def process_single_job(job_id: str, user_override_feedback: str | None = None) -> None:
    with _lock:
        if job_id in _active_jobs:
            return
        _active_jobs.add(job_id)

    try:
        job = db.get_job(job_id)
        if not job:
            return
        settings = db.get_settings()
        batch = db.get_batch(job["batch_id"])
        batch_name = batch["name"] if batch else job["batch_id"]
        job_dir = STAGING_DIR / job["batch_id"] / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        max_repair = int(settings.get("max_repair_rounds", 2))
        qa_feedback = user_override_feedback or job.get("user_note")
        prev_code: str | None = None
        if job.get("sim_code_path") and Path(job["sim_code_path"]).exists():
            prev_code = Path(job["sim_code_path"]).read_text(encoding="utf-8")

        final_qa: dict[str, Any] | None = None
        last_parts: list[dict[str, Any]] = []
        last_res = None

        for round_idx in range(1, max_repair + 2):
            db.update_job(job_id, status="CODING", attempt=round_idx, error_message=None)
            _log(job_id, "STAGE_1", f"Starting dynamic game build round {round_idx}/{max_repair + 1}")

            try:
                res, sim_path = generate_and_render_game(
                    job_dir=job_dir,
                    title=job["title"],
                    brief=job["brief"],
                    image_paths=job["image_paths"],
                    settings=settings,
                    max_part_sec=int(job["max_part_sec"]),
                    qa_feedback=qa_feedback,
                    previous_code=prev_code,
                    log_cb=lambda m: _log(job_id, "CODER", m),
                )
            except Exception as exc:
                db.update_job(job_id, status="FAILED", error_message=str(exc))
                _log(job_id, "ERROR", str(exc))
                return

            last_res = res
            if sim_path.exists():
                prev_code = sim_path.read_text(encoding="utf-8")

            if not res.ok or not res.parts:
                db.update_job(
                    job_id,
                    status="FAILED",
                    sim_code_path=str(sim_path),
                    error_message=res.error or "Render harness failed",
                )
                _log(job_id, "ERROR", res.error or "Render harness failed")
                return

            last_parts = db.replace_video_parts(job_id, res.parts)
            db.update_job(
                job_id,
                status="QA_REVIEW",
                seed=res.seed,
                winner=res.winner,
                total_duration=res.total_duration,
                num_parts=len(last_parts),
                sim_code_path=str(sim_path),
                qa_sheet_path=res.qa_sheet_path,
            )

            _log(job_id, "STAGE_2", f"Running QA Reviewer Agent on {len(last_parts)} part(s)...")
            qa_report = review_job_outputs(
                job_dir=job_dir,
                title=job["title"],
                brief=job["brief"],
                image_paths=job["image_paths"],
                parts=last_parts,
                winner=res.winner,
                qa_sheet_path=res.qa_sheet_path,
                sim_code_path=sim_path,
                settings=settings,
                log_cb=lambda m: _log(job_id, "QA", m),
            )
            final_qa = qa_report
            db.update_job(
                job_id,
                qa_score=qa_report["total_score"],
                qa_passed=1 if qa_report["passed"] else 0,
                qa_report=qa_report,
            )
            _log(
                job_id,
                "QA",
                f"Score: {qa_report['total_score']}/100 | Passed: {qa_report['passed']} | {qa_report.get('summary_vi', '')}",
            )

            if qa_report["passed"]:
                break

            if round_idx <= max_repair:
                qa_feedback = (
                    f"QA Reviewer rejected previous render (score {qa_report['total_score']}/100). "
                    f"Hard fails: {qa_report.get('hard_fails')}. "
                    f"Fix instructions: {qa_report.get('fix_instructions')}"
                )
                _log(job_id, "REPAIR", f"Sending QA feedback back to Coder Agent: {qa_feedback[:240]}")
                db.update_job(job_id, status="REPAIRING")

        if not final_qa or not final_qa["passed"]:
            db.update_job(
                job_id,
                status="QA_FAILED",
                error_message=f"QA score {final_qa['total_score'] if final_qa else 0}/100 below threshold or hard-fail.",
            )
            _refresh_batch_status(job["batch_id"])
            return

        # Stage 2.5: Optional Google Drive Upload
        if settings.get("gdrive_enabled"):
            db.update_job(job_id, status="UPLOADING_GDRIVE")
            try:
                gd = upload_job_to_gdrive(
                    batch_name=batch_name,
                    job_title=job["title"],
                    parts=last_parts,
                    qa_sheet_path=last_res.qa_sheet_path if last_res else None,
                    settings=settings,
                    log_cb=lambda m: _log(job_id, "GDRIVE", m),
                )
                for up in gd["parts"]:
                    db.update_video_part_gdrive(up["part_id"], up["file_id"], up["web_link"])
                db.update_job(job_id, gdrive_folder_url=gd["folder_url"])
                _log(job_id, "GDRIVE", f"Uploaded to Google Drive: {gd['folder_url']}")
            except Exception as exc:
                _log(job_id, "GDRIVE_WARN", f"Google Drive upload failed (kept locally): {exc}")

        db.update_job(job_id, status="PENDING_APPROVAL", claimed_by=None, lease_until=None)
        _log(job_id, "READY", "Ready for human review & final approval!")
        _refresh_batch_status(job["batch_id"])
        updated_job = db.get_job(job_id)
        if updated_job:
            notify_job_ready(updated_job, settings)

    finally:
        with _lock:
            _active_jobs.discard(job_id)


def _refresh_batch_status(batch_id: str) -> None:
    jobs = db.list_jobs(batch_id=batch_id)
    if not jobs:
        return
    running_states = {"MUSE_RENDERING", "QUEUED", "CODING", "RENDERING", "QA_REVIEW", "REPAIRING", "UPLOADING_GDRIVE"}
    if any(j["status"] in running_states for j in jobs):
        db.update_batch_status(batch_id, "RUNNING")
    else:
        db.update_batch_status(batch_id, "READY_FOR_REVIEW", finished_at=db.utc_now())


def run_batch_async(batch_id: str, agent_id: str = "any") -> dict[str, Any]:
    jobs = db.list_jobs(batch_id=batch_id)
    target_jobs = [
        j for j in jobs
        if j.get("source_mode", "auto_code") == "auto_code"
        and j["status"] in ("QUEUED", "FAILED", "QA_FAILED")
    ]
    if not target_jobs:
        return {"started_jobs": 0, "mode": "none"}

    settings = db.get_settings()
    mode = (settings.get("ai_auth_mode") or "antigravity_native").lower()
    db.update_batch_status(batch_id, "RUNNING", started_at=db.utc_now())

    external_api_jobs = []
    code_jobs = []
    for j in target_jobs:
        src = db.get_video_source(j.get("source_provider") or "")
        if src and src.get("kind") in ("veo_api", "muse_api", "kling_api", "custom_webhook"):
            external_api_jobs.append(j)
        else:
            code_jobs.append(j)

    for j in external_api_jobs:
        _executor.submit(process_external_api_source_job, j["id"])

    if not code_jobs:
        return {"started_jobs": len(external_api_jobs), "mode": "external_api"}

    if mode != "api_key":
        for j in code_jobs:
            db.update_job(j["id"], status="QUEUED", error_message=None)

        # Explicit Cloud one-shot dispatch OR no local PC agent online -> queue one-shot Cloud trigger
        agents = db.list_agents()
        online_agents = [a for a in agents if a["live_status"] in ("AVAILABLE", "BUSY")]
        if agent_id == "cloud":
            cmd = db.enqueue_cloud_dispatch(
                command="run_batch",
                batch_id=batch_id,
                trigger_source="cloud_button",
            )
            msg = "Đã đặt chạy Cloud 1 lần (Cloud Automation sẽ tự quét, render và tự xóa lệnh sau khi xong)."
            for j in code_jobs:
                _log(j["id"], "CLOUD_DISPATCH", f"{msg} ({cmd['id']})")
            return {
                "started_jobs": len(target_jobs),
                "mode": "cloud_dispatch",
                "command_id": cmd["id"],
                "message": msg,
            }

        if online_agents or (agent_id and agent_id not in ("any", "cloud")):
            cmd = db.enqueue_agent_command(
                target_agent_id=agent_id or "any",
                command="run_batch",
                batch_id=batch_id,
                trigger_source="manual_button",
            )
            target_label = next((a["name"] for a in agents if a["id"] == agent_id), "bất kỳ Agent nào rảnh")
            for j in code_jobs:
                _log(j["id"], "DISPATCH", f"Đã gửi lệnh chạy ngay ({cmd['id']}) tới {target_label}.")
            return {
                "started_jobs": len(target_jobs),
                "mode": "agent_command",
                "command_id": cmd["id"],
                "target_agent": target_label,
                "online_agents": len(online_agents),
            }

        # Fallback: direct local Antigravity ConversationService if running locally inside Antigravity
        disp = dispatch_to_antigravity(
            batch_id=batch_id,
            model=settings.get("antigravity_model") or "pro",
        )
        if disp.get("ok"):
            cid = disp.get("conversation_id", "")
            for j in code_jobs:
                _log(j["id"], "ANTIGRAVITY", f"Worker spawned (conversation {cid}).")
            return {
                "started_jobs": len(target_jobs),
                "mode": "antigravity_native",
                "conversation_id": cid,
            }

        # No local PC online -> automatically enqueue one-shot Cloud Dispatch!
        cmd = db.enqueue_cloud_dispatch(
            command="run_batch",
            batch_id=batch_id,
            trigger_source="cloud_button",
        )
        msg = "PC đang tắt — đã đặt chạy Cloud 1 lần (Cloud Automation sẽ tự quét và tự xóa lệnh khi xong)."
        for j in code_jobs:
            _log(j["id"], "CLOUD_DISPATCH", f"{msg} ({cmd['id']})")
        return {
            "started_jobs": len(target_jobs),
            "mode": "cloud_dispatch",
            "command_id": cmd["id"],
            "message": msg,
        }

    for j in code_jobs:
        _executor.submit(process_single_job, j["id"])
    return {"started_jobs": len(target_jobs), "mode": "api_key"}


def run_job_async(job_id: str, note: str | None = None, agent_id: str = "any") -> dict[str, Any]:
    original = db.get_job(job_id)
    if original and original["source_mode"] == "muse_hook":
        raise ValueError("Muse nhận việc qua hook.")
    if note is not None and note.strip():
        db.append_job_feedback(job_id, note.strip(), requeue=False)
    db.update_job(job_id, status="QUEUED", error_message=None)
    job = db.get_job(job_id)
    if job:
        src = db.get_video_source(job.get("source_provider") or "")
        if src and src.get("kind") in ("veo_api", "muse_api", "kling_api", "custom_webhook"):
            _executor.submit(process_external_api_source_job, job_id)
            return {"ok": True, "mode": "external_api"}

    settings = db.get_settings()
    mode = (settings.get("ai_auth_mode") or "antigravity_native").lower()

    if mode != "api_key":
        agents = db.list_agents()
        online_agents = [a for a in agents if a["live_status"] in ("AVAILABLE", "BUSY")]
        if agent_id == "cloud":
            cmd = db.enqueue_cloud_dispatch(
                command="run_job",
                batch_id=job["batch_id"] if job else None,
                job_id=job_id,
                note=note,
                trigger_source="cloud_button",
            )
            msg = "Đã đặt chạy Cloud 1 lần cho video này (xong sẽ tự xóa lệnh)."
            _log(job_id, "CLOUD_DISPATCH", f"{msg} ({cmd['id']})")
            return {"ok": True, "mode": "cloud_dispatch", "command_id": cmd["id"], "message": msg}

        if online_agents or (agent_id and agent_id not in ("any", "cloud")):
            cmd = db.enqueue_agent_command(
                target_agent_id=agent_id or "any",
                command="run_job",
                batch_id=job["batch_id"] if job else None,
                job_id=job_id,
                note=note,
                trigger_source="manual_button",
            )
            target_label = next((a["name"] for a in agents if a["id"] == agent_id), "Agent đang rảnh")
            _log(job_id, "DISPATCH", f"Đã gửi lệnh chạy ngay ({cmd['id']}) tới {target_label}.")
            return {"ok": True, "mode": "agent_command", "command_id": cmd["id"], "target_agent": target_label}

        disp = dispatch_to_antigravity(
            job_id=job_id,
            note=note,
            model=settings.get("antigravity_model") or "pro",
        )
        if disp.get("ok"):
            cid = disp.get("conversation_id", "")
            _log(job_id, "ANTIGRAVITY", f"Worker spawned (conversation {cid}).")
            return {"ok": True, "mode": "antigravity_native", "conversation_id": cid}

        cmd = db.enqueue_cloud_dispatch(
            command="run_job",
            batch_id=job["batch_id"] if job else None,
            job_id=job_id,
            note=note,
            trigger_source="cloud_button",
        )
        msg = "PC đang tắt — đã đặt chạy Cloud 1 lần (xong sẽ tự xóa lệnh)."
        _log(job_id, "CLOUD_DISPATCH", f"{msg} ({cmd['id']})")
        return {"ok": True, "mode": "cloud_dispatch", "command_id": cmd["id"], "message": msg}

    _executor.submit(process_single_job, job_id, note)
    return {"ok": True, "mode": "api_key"}


def process_raw_dropin_job(
    job_id: str, raw_video_path: str, winner_name: str | None = None
) -> dict[str, Any]:
    """
    Post-process a raw MP4 created in Google Flow / Muse AI / Gemini Web:
    Normalize 9:16 -> Auto-Split -> Burn EN Bio CTA + Winner Card -> QA Agent -> GDrive -> Pending Approval.
    """
    with _lock:
        if job_id in _active_jobs:
            return db.get_job(job_id) or {}
        _active_jobs.add(job_id)

    try:
        job = db.get_job(job_id)
        if not job:
            raise ValueError("Job not found")
        settings = db.get_settings()
        batch = db.get_batch(job["batch_id"])
        batch_name = batch["name"] if batch else job["batch_id"]
        job_dir = STAGING_DIR / job["batch_id"] / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        db.update_job(
            job_id,
            status="RENDERING",
            raw_video_path=raw_video_path,
            attempt=(job.get("attempt") or 0) + 1,
            error_message=None,
        )
        _log(job_id, "DROP_IN", f"Processing raw video from Google Flow / Muse AI: {Path(raw_video_path).name}")

        res = process_raw_video_dropin(
            raw_video_path=Path(raw_video_path),
            output_dir=job_dir,
            max_part_sec=int(job["max_part_sec"]),
            winner_name=winner_name,
            width=int(settings.get("video_width", 1080)),
            height=int(settings.get("video_height", 1920)),
            fps=30,
            cta_pool=settings.get("cta_pool"),
            log_cb=lambda m: _log(job_id, "POST_PROC", m),
        )
        if not res.ok or not res.parts:
            db.update_job(job_id, status="FAILED", error_message=res.error or "Post-processing failed")
            _log(job_id, "ERROR", res.error or "Post-processing failed")
            return db.get_job(job_id) or {}

        parts = db.replace_video_parts(job_id, res.parts)
        db.update_job(
            job_id,
            status="QA_REVIEW",
            winner=res.winner,
            total_duration=res.total_duration,
            num_parts=len(parts),
            qa_sheet_path=res.qa_sheet_path,
        )

        qa_report = review_job_outputs(
            job_dir=job_dir,
            title=job["title"],
            brief=job["brief"],
            image_paths=job["image_paths"],
            parts=parts,
            winner=res.winner,
            qa_sheet_path=res.qa_sheet_path,
            sim_code_path=None,
            settings=settings,
            log_cb=lambda m: _log(job_id, "QA", m),
        )
        db.update_job(
            job_id,
            qa_score=qa_report["total_score"],
            qa_passed=1 if qa_report["passed"] else 0,
            qa_report=qa_report,
        )
        _log(job_id, "QA", f"Score {qa_report['total_score']}/100 | Passed={qa_report['passed']}")

        if not qa_report["passed"]:
            db.update_job(job_id, status="QA_FAILED", error_message=qa_report.get("summary_vi"))
            _refresh_batch_status(job["batch_id"])
            return db.get_job(job_id) or {}

        if settings.get("gdrive_enabled") and Path(settings.get("gdrive_token_path") or "").exists():
            db.update_job(job_id, status="UPLOADING_GDRIVE")
            try:
                gd = upload_job_to_gdrive(
                    batch_name=batch_name,
                    job_title=job["title"],
                    parts=parts,
                    qa_sheet_path=res.qa_sheet_path,
                    settings=settings,
                    log_cb=lambda m: _log(job_id, "GDRIVE", m),
                )
                for up in gd["parts"]:
                    db.update_video_part_gdrive(up["part_id"], up["file_id"], up["web_link"])
                db.update_job(job_id, gdrive_folder_url=gd["folder_url"])
            except Exception as exc:
                _log(job_id, "GDRIVE_WARN", f"GDrive sync skipped: {exc}")

        db.update_job(job_id, status="PENDING_APPROVAL", claimed_by=None, lease_until=None)
        _log(job_id, "READY", "Drop-in video processed & ready for human approval!")
        _refresh_batch_status(job["batch_id"])
        updated_job = db.get_job(job_id)
        if updated_job:
            notify_job_ready(updated_job, settings)
        return updated_job or {}
    finally:
        with _lock:
            _active_jobs.discard(job_id)


def run_raw_dropin_async(job_id: str, raw_video_path: str, winner_name: str | None = None) -> None:
    _executor.submit(process_raw_dropin_job, job_id, raw_video_path, winner_name)


def _scan_raw_imports_folder() -> None:
    settings = db.get_settings()
    if not settings.get("watch_raw_imports", True):
        return
    processed_dir = RAW_IMPORTS_DIR / "_processed"
    processed_dir.mkdir(parents=True, exist_ok=True)

    for mp4 in sorted(RAW_IMPORTS_DIR.glob("*.mp4")):
        if not mp4.is_file() or mp4.stat().st_size < 10_000:
            continue
        dest = processed_dir / f"{db.new_id('imp')}_{mp4.name}"
        try:
            mp4.rename(dest)
        except Exception:
            continue
        batches = db.list_batches()
        batch_id = batches[0]["id"] if batches else db.create_batch("Auto-Import Flow / Muse")["id"]
        title = mp4.stem.replace("_", " ").replace("-", " ").strip().title() or "Imported Clip"
        job = db.create_job(
            batch_id=batch_id,
            title=title,
            brief=f"Auto-imported from raw_imports/{mp4.name} (Google Flow / Muse AI / Gemini Web).",
            image_paths=[],
            platforms=settings.get("default_platforms") or ["youtube_shorts", "tiktok"],
            max_part_sec=int(settings.get("max_part_seconds", 45)),
            source_mode="external_dropin",
            external_prompt=build_external_video_prompt(title, title, int(settings.get("max_part_seconds", 45))),
            initial_status="RENDERING",
        )
        run_raw_dropin_async(job["id"], str(dest), winner_name=None)


def process_external_api_source_job(job_id: str) -> None:
    """Execute a pluggable external video source (e.g., Muse AI API / custom webhook) -> Harness -> QA -> Notify."""
    job = db.get_job(job_id)
    if not job:
        return
    src = db.get_video_source(job.get("source_provider") or "")
    if not src or src.get("kind") not in ("veo_api", "muse_api", "kling_api", "custom_webhook"):
        return
    raw_dest = RAW_IMPORTS_DIR / "_external" / f"{job_id}_raw.mp4"
    db.update_job(job_id, status="RENDERING", error_message=None)
    try:
        prompt_en = job.get("external_prompt") or build_external_video_prompt(
            job["title"], job["brief"], int(job["max_part_sec"])
        )
        fetch_video_from_external_source(
            source=src,
            title=job["title"],
            prompt_en=prompt_en,
            image_paths=job.get("image_paths") or [],
            output_mp4=raw_dest,
            log_cb=lambda m: _log(job_id, "SOURCE_API", m),
        )
        process_raw_dropin_job(job_id, str(raw_dest), winner_name=None)
    except Exception as exc:
        db.update_job(job_id, status="FAILED", error_message=str(exc))
        _log(job_id, "ERROR", str(exc))
        _refresh_batch_status(job["batch_id"])


def _materialize_job_images(job: dict[str, Any], target_dir: Path) -> list[str]:
    """Ensure db:// persisted images are written to local files inside target_dir for FFmpeg/API use."""
    out: list[str] = []
    target_dir.mkdir(parents=True, exist_ok=True)
    for idx, p in enumerate(job.get("image_paths") or [], start=1):
        ps = str(p or "").strip()
        if not ps:
            continue
        if ps.startswith("db://"):
            blob_id = ps[5:].split(".", 1)[0]
            blob = db.get_media_blob(blob_id)
            if blob and blob.get("data_b64"):
                mime = str(blob.get("mime_type") or "image/png").lower()
                ext = ".jpg" if "jpeg" in mime or "jpg" in mime else (".webp" if "webp" in mime else ".png")
                dest = target_dir / f"scene_{idx:02d}{ext}"
                dest.write_bytes(base64.b64decode(blob["data_b64"]))
                out.append(str(dest))
        elif Path(ps).exists():
            out.append(ps)
    return out


def process_voiceover_job(job_id: str, raw_video_path: str | None = None) -> dict[str, Any]:
    """
    Complete end-to-end Voiceover Video pipeline (Vietnamese or English):
      1. Synthesize narration audio + SRT subtitles via ElevenLabs API or Local TTS (Edge / HTTP / Offline).
      2. Prepare base 9:16 visual track:
         - Uploaded raw `.mp4` (if provided), OR
         - External Video API (Veo 3 / Muse AI / Kling / Webhook), OR
         - Smooth 1080x1920 Ken Burns slideshow built automatically from uploaded storyboard images.
      3. Mix narration + ducked BGM + optional burned UTF-8 Safe-Zone subtitles.
      4. Split into parts with language-matched (VI or EN) CTA & outro cards + qa_sheet.jpg.
      5. Persist audio preview, qa_sheet.jpg, and video parts into DB blobs so Render plays natively.
      6. Mark PENDING_APPROVAL and notify user!
    """
    with _lock:
        if job_id in _active_jobs:
            return db.get_job(job_id) or {}
        _active_jobs.add(job_id)

    try:
        job = db.get_job(job_id)
        if not job:
            return {}
        settings = db.get_settings()
        batch = db.get_batch(job["batch_id"])
        batch_name = batch["name"] if batch else job["batch_id"]
        lang = "vi" if str(job.get("language") or "vi").lower().startswith("vi") else "en"
        vc = dict(job.get("voice_config") or {})
        script = (job.get("voice_script") or job.get("brief") or "").strip()
        if not script:
            raise RuntimeError("Thiếu lời thoại giọng đọc (voice_script).")

        job_dir = STAGING_DIR / job["batch_id"] / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        attempt = int(job.get("attempt") or 0) + 1
        db.update_job(job_id, status="RENDERING", attempt=attempt, error_message=None)

        # Pin the selected Drive revision so a retry never uses a later edit.
        if vc.get("visual_mode") == "muse_master" and not raw_video_path:
            master_path = job_dir / "muse_master.mp4"
            if not master_path.exists():
                with muse_drive.local_video(vc["master_file"], vc["master_job"], vc["master_attempt"]) as source:
                    temp = master_path.with_suffix(".partial")
                    shutil.copyfile(source, temp)
                    temp.replace(master_path)
            raw_video_path = str(master_path)

        if vc.get("auto_cut"):
            from app.editor import finish
            result = finish(job, raw_video_path, job_dir, settings, batch_name)
            _refresh_batch_status(job["batch_id"])
            return result

        # Step 1: Synthesize speech (ElevenLabs or Local TTS)
        tts_provider = str(vc.get("tts_provider") or settings.get("local_tts_mode") or "edge_tts")
        voice_id = str(vc.get("voice_id") or "")
        speed = float(vc.get("speed") or 1.0)
        stability = float(vc.get("stability") if vc.get("stability") is not None else 0.5)
        similarity = float(vc.get("similarity_boost") if vc.get("similarity_boost") is not None else 0.75)
        model_id = str(vc.get("model_id") or settings.get("elevenlabs_model_id") or "eleven_multilingual_v2")

        _log(job_id, "TTS", f"Đang tạo giọng đọc ({tts_provider} · {lang.upper()})...")
        tts_res = synthesize_speech(
            text=script,
            output_dir=job_dir,
            language=lang,
            tts_provider=tts_provider,
            voice_id=voice_id,
            settings=settings,
            speed=speed,
            stability=stability,
            similarity_boost=similarity,
            model_id=model_id,
            filename_stem="voiceover",
        )
        # Persist voiceover audio blob so user can replay it in Voice Studio UI
        audio_blob_id = db.save_media_blob(
            base64.b64encode(tts_res.audio_path.read_bytes()).decode("ascii"),
            filename="voiceover.mp3",
            mime_type="audio/mpeg",
            kind="voice_audio",
            job_id=job_id,
        )
        vc["tts_provider"] = tts_res.provider
        vc["voice_id"] = tts_res.voice_id
        vc["voice_audio_path"] = f"db://{audio_blob_id}.mp3"
        vc["voice_duration"] = tts_res.duration
        db.update_job(job_id, voice_config=vc)
        _log(job_id, "TTS", f"Tạo giọng đọc xong: {tts_res.duration:.1f}s ({tts_res.provider} / {tts_res.voice_id})")

        # Step 2: Obtain base visual video track
        local_imgs = _materialize_job_images(job, job_dir / "refs")
        base_video: Path | None = None
        cand_raw = raw_video_path or job.get("raw_video_path")
        if cand_raw and Path(str(cand_raw)).exists():
            base_video = Path(str(cand_raw))
            _log(job_id, "VISUAL", f"Dùng video gốc tải lên: {base_video.name}")
        else:
            src = db.get_video_source(job.get("source_provider") or "")
            if src and src.get("kind") in ("veo_api", "muse_api", "kling_api", "custom_webhook"):
                _log(job_id, "SOURCE_API", f"Đang gọi {src['name']} tạo hình ảnh nền...")
                ext_mp4 = job_dir / "external_visual.mp4"
                prompt_visual = job.get("external_prompt") or job.get("brief") or script
                base_video = fetch_video_from_external_source(
                    source=src,
                    title=job["title"],
                    prompt_en=prompt_visual,
                    image_paths=local_imgs,
                    output_mp4=ext_mp4,
                    log_cb=lambda m: _log(job_id, "SOURCE_API", m),
                )
            elif local_imgs:
                _log(job_id, "VISUAL", f"Dựng video 9:16 Ken Burns từ {len(local_imgs)} ảnh minh họa ({tts_res.duration:.1f}s)...")
                base_video = build_kenburns_video_from_images(
                    image_paths=local_imgs,
                    target_duration=tts_res.duration,
                    out_mp4=job_dir / "kenburns_base.mp4",
                    width=1080,
                    height=1920,
                    fps=30,
                    log_cb=lambda m: _log(job_id, "VISUAL", m),
                )
            else:
                raise RuntimeError(
                    "Chưa có video gốc (.mp4) hoặc ảnh minh họa để dựng hình. "
                    "Hãy tải lên ít nhất 1 ảnh, 1 video .mp4, hoặc dùng chế độ Cloud Agent."
                )

        # Step 3: Dub voiceover + duck original audio + optional Safe-Zone subtitles
        dubbed_mp4 = job_dir / "dubbed_master.mp4"
        burn_subs = bool(vc.get("burn_subtitles", True))
        bgm_vol = float(vc.get("bgm_volume") if vc.get("bgm_volume") is not None else 0.16)
        dub_video_with_voiceover(
            base_video_path=base_video,
            preserve_cut=vc.get("visual_mode") == "muse_master",
            voice_audio_path=tts_res.audio_path,
            out_mp4=dubbed_mp4,
            srt_path=tts_res.srt_path,
            burn_subtitles=burn_subs,
            bgm_volume=bgm_vol,
            width=1080,
            height=1920,
            fps=30,
            log_cb=lambda m: _log(job_id, "DUB", m),
        )

        # Step 4: Split parts + language-matched CTA & outro + QA contact sheet
        cta_pool = settings.get("cta_pool_vi") if lang == "vi" else settings.get("cta_pool")
        outro_title = (vc.get("outro_text") or "").strip() or None
        res = process_raw_video_dropin(
            raw_video_path=dubbed_mp4,
            normalized_input=True,
            output_dir=job_dir,
            max_part_sec=int(job.get("max_part_sec") or settings.get("max_part_seconds", 45)),
            winner_name=outro_title,
            width=1080,
            height=1920,
            fps=30,
            cta_pool=cta_pool,
            language=lang,
            log_cb=lambda m: _log(job_id, "POST", m),
        )
        if not res.ok or not res.parts:
            raise RuntimeError(res.error or "Hậu kỳ video giọng đọc thất bại.")

        # Persist QA sheet & mobile video previews in DB blobs so Render plays reliably
        qa_sheet_ref = res.qa_sheet_path
        if res.qa_sheet_path and Path(res.qa_sheet_path).exists():
            qa_blob_id = db.save_media_blob(
                base64.b64encode(Path(res.qa_sheet_path).read_bytes()).decode("ascii"),
                filename="qa_sheet.jpg",
                mime_type="image/jpeg",
                kind="qa_sheet",
                job_id=job_id,
            )
            qa_sheet_ref = f"db://{qa_blob_id}.jpg"

        persisted_parts: list[dict[str, Any]] = []
        cache_dir = STAGING_DIR / "_vcache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        for p_meta in res.parts:
            p_copy = dict(p_meta)
            fp = Path(p_meta.get("file_path") or "")
            pidx = int(p_meta.get("part_index") or 1)
            if fp.exists():
                raw_bytes = fp.read_bytes()
                if 1024 <= len(raw_bytes) <= 15 * 1024 * 1024:
                    stored_ref = db.upsert_video_preview_blob(
                        job_id, pidx, base64.b64encode(raw_bytes).decode("ascii")
                    )
                    blob_id = stored_ref[5:].split(".", 1)[0]
                    (cache_dir / f"{blob_id}.mp4").write_bytes(raw_bytes)
                    p_copy["file_path"] = stored_ref
            persisted_parts.append(p_copy)

        parts = db.replace_video_parts(job_id, persisted_parts)
        gdrive_parts = [
            {**p_row, "file_path": p_meta.get("file_path") or p_row.get("file_path")}
            for p_row, p_meta in zip(parts, res.parts)
        ]

        # Language-appropriate QA report (Vietnamese videos allow Vietnamese; English enforces 0% VI)
        vi_in_en = (lang == "en") and contains_vietnamese(script)
        outputs = [probe_media(Path(part["file_path"])) for part in res.parts]
        failures = []
        if vi_in_en:
            failures.append("Phát hiện tiếng Việt trong kịch bản video tiếng Anh")
        if not all(info["has_audio"] for info in outputs):
            failures.append("Thiếu luồng âm thanh")
        if not all((info["width"], info["height"]) == (1080, 1920) for info in outputs):
            failures.append("Sai kích thước khung hình")
        if sum(info["duration"] for info in outputs) + 0.15 < tts_res.duration:
            failures.append("Video ngắn hơn lời đọc")
        qa_report = {
            "passed": not failures,
            "technical_status": "failed" if failures else "passed",
            "hard_fails": failures,
            "outputs": outputs,
            "voice_meta": {
                "language": lang,
                "tts_provider": tts_res.provider,
                "voice_id": tts_res.voice_id,
                "voice_duration": tts_res.duration,
                "burn_subtitles": burn_subs,
            },
            "summary_vi": (
                f"Video giọng đọc {'Tiếng Việt' if lang == 'vi' else 'Tiếng Anh'} ({tts_res.provider}) "
                f"dài {res.total_duration:.1f}s · {len(parts)} phần. "
                + (" · ".join(failures) if failures else "Đạt kiểm tra kỹ thuật. Cần duyệt nội dung và nhịp kể.")
            ),
        }

        if settings.get("gdrive_enabled") and Path(settings.get("gdrive_token_path") or "").exists():
            db.update_job(job_id, status="UPLOADING_GDRIVE")
            try:
                gd = upload_job_to_gdrive(
                    batch_name=batch_name,
                    job_title=job["title"],
                    parts=gdrive_parts,
                    qa_sheet_path=res.qa_sheet_path,
                    settings=settings,
                    log_cb=lambda m: _log(job_id, "GDRIVE", m),
                )
                for up in gd["parts"]:
                    db.update_video_part_gdrive(up["part_id"], up["file_id"], up["web_link"])
                db.update_job(job_id, gdrive_folder_url=gd["folder_url"])
            except Exception as exc:
                _log(job_id, "GDRIVE_WARN", f"GDrive sync skipped: {exc}")

        db.update_job(
            job_id,
            status="PENDING_APPROVAL" if qa_report["passed"] else "QA_FAILED",
            winner=outro_title or ("Giọng Việt" if lang == "vi" else "EN Voice"),
            total_duration=res.total_duration,
            num_parts=len(parts),
            qa_sheet_path=qa_sheet_ref,
            qa_score=None,
            qa_passed=1 if qa_report["passed"] else 0,
            qa_report=qa_report,
            claimed_by=None,
            lease_until=None,
        )
        _log(job_id, "READY", "Video giọng đọc đã hoàn tất & sẵn sàng duyệt!")
        _refresh_batch_status(job["batch_id"])
        updated_job = db.get_job(job_id)
        if updated_job and qa_report["passed"]:
            notify_job_ready(updated_job, settings)
        return updated_job or {}
    except Exception as exc:
        db.update_job(job_id, status="FAILED", error_message=str(exc), claimed_by=None, lease_until=None)
        _log(job_id, "ERROR", str(exc))
        j = db.get_job(job_id)
        if j:
            _refresh_batch_status(j["batch_id"])
        return j or {}
    finally:
        with _lock:
            _active_jobs.discard(job_id)


def run_voiceover_job_async(job_id: str, raw_video_path: str | None = None) -> None:
    _executor.submit(process_voiceover_job, job_id, raw_video_path)


def approve_job_and_schedule(
    job_id: str,
    platforms: list[str] | None = None,
    account_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    job = db.get_job(job_id)
    if not job:
        raise ValueError("Job not found")
    settings = db.get_settings()
    interval_hours = max(1, int(settings.get("part_publish_interval_hours", 4)))

    # Prefer explicit multi-channel social accounts when configured on job or request
    chosen_acc_ids = account_ids if account_ids is not None else (job.get("target_account_ids") or [])
    resolved_accounts = [a for aid in chosen_acc_ids if (a := db.get_social_account(aid))]
    if not resolved_accounts:
        active_accounts = db.list_social_accounts(active_only=True)
        if active_accounts and not platforms:
            resolved_accounts = active_accounts

    created_tasks: list[dict[str, Any]] = []
    base_time = datetime.now(timezone.utc) + timedelta(minutes=2)

    for part in job["parts"]:
        idx = part["part_index"]
        total = part["total_parts"]
        sched = (base_time + timedelta(hours=(idx - 1) * interval_hours)).isoformat()
        title, caption = build_english_metadata(
            job_title=job["title"],
            winner=job.get("winner"),
            part_index=idx,
            total_parts=total,
            cta_text=part.get("cta_text"),
            language=job.get("language") or "en",
            video_type=job.get("video_type") or "silent_game",
        )
        if resolved_accounts:
            for acc in resolved_accounts:
                t = db.create_publish_task(
                    job_id=job_id,
                    part_id=part["id"],
                    platform=acc["platform"],
                    account_id=acc["id"],
                    account_name=acc["name"],
                    title=title,
                    caption=caption,
                    scheduled_at=sched,
                )
                created_tasks.append(t)
        else:
            chosen_platforms = platforms or job.get("platforms") or settings.get("default_platforms") or ["youtube_shorts"]
            for plat in chosen_platforms:
                t = db.create_publish_task(
                    job_id=job_id,
                    part_id=part["id"],
                    platform=plat,
                    title=title,
                    caption=caption,
                    scheduled_at=sched,
                )
                created_tasks.append(t)

    db.update_job(job_id, status="APPROVED")
    _log(job_id, "APPROVED", f"Approved by user. Scheduled {len(created_tasks)} publish task(s).")
    return created_tasks


def reject_job(job_id: str) -> None:
    db.prune_job_video_blobs(job_id)
    db.update_job(job_id, status="REJECTED")
    _log(job_id, "REJECTED", "Rejected by user during final review.")


def execute_publish_task(task_id: str) -> dict[str, Any]:
    tasks = db.list_publish_tasks()
    task = next((t for t in tasks if t["id"] == task_id), None)
    if not task:
        raise ValueError("Publish task not found")
    settings = db.get_settings()
    db.update_publish_task(task_id, status="PUBLISHING", error_message=None)
    try:
        if task.get("source_mode") == "muse_hook" and task.get("gdrive_file_id"):
            with muse_drive.local_video(task["gdrive_file_id"], task["job_id"], task["attempt"]) as video:
                remote_url = publish_task_now({**task, "file_path": str(video)}, settings)
        else:
            remote_url = publish_task_now(task, settings)
        db.update_publish_task(
            task_id,
            status="PUBLISHED",
            published_at=db.utc_now(),
            remote_url=remote_url,
            error_message=None,
        )
        return {"ok": True, "remote_url": remote_url}
    except Exception as exc:
        db.update_publish_task(task_id, status="FAILED", error_message=str(exc))
        return {"ok": False, "error": str(exc)}


def _scheduled_morning_run() -> None:
    batches = db.list_batches()
    for b in batches:
        if b["status"] == "DRAFT":
            run_batch_async(b["id"])


def _scheduled_publish_poll() -> None:
    now_iso = db.utc_now()
    settings = db.get_settings()
    tasks = db.list_publish_tasks(status="SCHEDULED")
    for t in tasks:
        if t["scheduled_at"] <= now_iso and has_auto_publish_creds(t, settings):
            _executor.submit(execute_publish_task, t["id"])


def _check_per_agent_schedules() -> None:
    """Check per-agent daily schedules (Vietnam UTC+7) and dispatch only if QUEUED jobs exist."""
    vn_now = datetime.now(timezone(timedelta(hours=7)))
    today_str = vn_now.strftime("%Y-%m-%d")
    cur_hhmm = vn_now.strftime("%H:%M")

    agents = db.list_agents()
    due_agents = [
        a for a in agents
        if a.get("schedule_enabled")
        and (a.get("schedule_time") or "") == cur_hhmm
        and a.get("last_scheduled_date") != today_str
    ]
    if not due_agents:
        return

    # Only trigger if there are actually queued/unfinished jobs (never re-run PENDING_APPROVAL!)
    queued = [
        j for j in db.list_jobs()
        if j.get("source_mode", "auto_code") == "auto_code"
        and j["status"] in ("QUEUED", "FAILED", "QA_FAILED", "REPAIRING")
    ]
    for ag in due_agents:
        db.mark_agent_scheduled_today(ag["id"], today_str)
        if queued:
            db.enqueue_agent_command(
                target_agent_id=ag["id"],
                command="run_batch",
                trigger_source="schedule",
            )


def _liveness_reaper_tick() -> None:
    try:
        db.release_expired_leases(stale_minutes=25)
    except Exception:
        pass


def start_scheduler() -> None:
    if _scheduler.running:
        return
    _scheduler.add_job(_scheduled_publish_poll, "interval", seconds=60, id="publish_poller", replace_existing=True)
    _scheduler.add_job(_scan_raw_imports_folder, "interval", seconds=15, id="raw_import_watcher", replace_existing=True)
    _scheduler.add_job(_check_per_agent_schedules, "interval", seconds=30, id="agent_schedule_checker", replace_existing=True)
    _scheduler.add_job(_liveness_reaper_tick, "interval", seconds=120, id="liveness_reaper", replace_existing=True)
    sync_schedule_from_settings()
    _scheduler.start()


def sync_schedule_from_settings() -> None:
    # Legacy fixed 06:00 daily batch runner removed in favor of autonomous hourly Cloud polling.
    job_id = "daily_batch_runner"
    if _scheduler.get_job(job_id):
        _scheduler.remove_job(job_id)


def run_demo_self_test(batch_id: str, max_part_sec: int = 20) -> dict[str, Any]:
    """
    Runs a built-in sandbox simulation through the EXACT same Harness -> Auto-Split ->
    English Bio CTA -> Winner Banner -> QA Reviewer -> Pending Approval pipeline
    so the user can test the entire Web App end-to-end immediately (even before setting GEMINI_API_KEY).
    """
    demo_code = '''
import math
import random
from PIL import Image, ImageDraw
from app.video_sdk import (
    BaseGameSim, SimStatus, SAFE_TOP, SAFE_BOTTOM, SAFE_LEFT, SAFE_RIGHT,
    load_font, draw_glow_circle, draw_rounded_badge,
)

class DemoOrbDuelSim(BaseGameSim):
    def reset(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.time = 0.0
        self.sound_events.clear()
        self._combo_idx = 0
        self.cx, self.cy = self.width // 2, 920
        self.arena_r = 410
        self.red_hp = 100.0
        self.blue_hp = 100.0
        self.orbs = [
            {"team": "RED", "x": self.cx - 170.0, "y": self.cy - 40.0, "vx": 380.0, "vy": 260.0, "r": 46.0, "color": (244, 63, 94), "angle": 0.0},
            {"team": "BLUE", "x": self.cx + 170.0, "y": self.cy + 40.0, "vx": -350.0, "vy": -290.0, "r": 46.0, "color": (56, 189, 248), "angle": 1.2},
        ]
        self.sparks = []
        self._winner = None
        self._tension = 0.2

    def step(self, dt: float) -> None:
        if self._winner:
            return
        speed_mult = 1.0 + min(1.3, self.time / 24.0)
        # Gentle magnetic duel pull so orbs actively clash instead of orbiting forever
        a, b = self.orbs[0], self.orbs[1]
        pdx, pdy = b["x"] - a["x"], b["y"] - a["y"]
        pdist = max(1.0, math.hypot(pdx, pdy))
        pull = 420.0 * (1.5 if self.time > 18.0 else 1.0)
        a["vx"] += (pdx / pdist) * pull * dt
        a["vy"] += (pdy / pdist) * pull * dt
        b["vx"] -= (pdx / pdist) * pull * dt
        b["vy"] -= (pdy / pdist) * pull * dt

        for o in self.orbs:
            spd = math.hypot(o["vx"], o["vy"])
            target_spd = 520.0 * speed_mult
            if spd > 1.0:
                o["vx"] = (o["vx"] / spd) * min(spd, target_spd)
                o["vy"] = (o["vy"] / spd) * min(spd, target_spd)
            o["angle"] += dt * 7.5 * speed_mult
            o["x"] += o["vx"] * dt
            o["y"] += o["vy"] * dt
            dx, dy = o["x"] - self.cx, o["y"] - self.cy
            dist = math.hypot(dx, dy)
            max_d = self.arena_r - o["r"]
            if dist > max_d and dist > 0:
                nx, ny = dx / dist, dy / dist
                o["x"] = self.cx + nx * max_d
                o["y"] = self.cy + ny * max_d
                dot = o["vx"] * nx + o["vy"] * ny
                o["vx"] = (o["vx"] - 2 * dot * nx) + self.rng.uniform(-45, 45)
                o["vy"] = (o["vy"] - 2 * dot * ny) + self.rng.uniform(-45, 45)
                self.emit_note(wave="marimba", volume=0.22, pan=nx * 0.6)

        dx, dy = b["x"] - a["x"], b["y"] - a["y"]
        dist = math.hypot(dx, dy)
        min_d = a["r"] + b["r"]
        if dist < min_d and dist > 0:
            nx, ny = dx / dist, dy / dist
            overlap = min_d - dist
            a["x"] -= nx * overlap * 0.55
            a["y"] -= ny * overlap * 0.55
            b["x"] += nx * overlap * 0.55
            b["y"] += ny * overlap * 0.55
            a["vx"], b["vx"] = -nx * 540.0 + self.rng.uniform(-90, 90), nx * 540.0 + self.rng.uniform(-90, 90)
            a["vy"], b["vy"] = -ny * 540.0 + self.rng.uniform(-90, 90), ny * 540.0 + self.rng.uniform(-90, 90)

            dmg_scale = 1.0 + (1.1 if self.time > 18.0 else 0.0)
            if self.rng.random() < 0.54:
                self.blue_hp = max(0.0, self.blue_hp - self.rng.uniform(3.2, 5.8) * dmg_scale)
            else:
                self.red_hp = max(0.0, self.red_hp - self.rng.uniform(3.2, 5.8) * dmg_scale)
            self.emit_sfx(wave="boom", freq=220.0, duration=0.14, volume=0.35)
            mx, my = (a["x"] + b["x"]) / 2, (a["y"] + b["y"]) / 2
            for _ in range(10):
                ang = self.rng.uniform(0, math.tau)
                spd = self.rng.uniform(120, 420)
                self.sparks.append([mx, my, math.cos(ang) * spd, math.sin(ang) * spd, 0.35])

        self.sparks = [[x + vx * dt, y + vy * dt, vx * 0.94, vy * 0.94, life - dt] for x, y, vx, vy, life in self.sparks if life - dt > 0]
        min_hp = min(self.red_hp, self.blue_hp)
        self._tension = min(1.0, max(0.1, 1.0 - min_hp / 100.0 + (0.2 if abs(self.red_hp - self.blue_hp) < 15 else 0.0)))
        if self.red_hp <= 0:
            self._winner = "BLUE"
        elif self.blue_hp <= 0:
            self._winner = "RED"

    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        draw.rectangle((0, 0, self.width, self.height), fill=(9, 12, 22))
        title = "SUDDEN DEATH!" if self.time > 20.0 else "BLADE DUEL: WHO WINS?"
        draw_rounded_badge(draw, (110, SAFE_TOP, self.width - 110, SAFE_TOP + 96), title, fill=(18, 24, 42), outline=(250, 204, 21) if self.time > 20 else (56, 189, 248), font_size=44)

        # HP bars inside safe zone
        draw_rounded_badge(draw, (80, SAFE_TOP + 122, 510, SAFE_TOP + 196), f"RED  {int(self.red_hp)} HP", fill=(45, 16, 26), outline=(244, 63, 94), font_size=38)
        draw_rounded_badge(draw, (570, SAFE_TOP + 122, 1000, SAFE_TOP + 196), f"BLUE  {int(self.blue_hp)} HP", fill=(14, 34, 52), outline=(56, 189, 248), font_size=38)

        # Circular neon arena
        r = self.arena_r
        draw.ellipse((self.cx - r, self.cy - r, self.cx + r, self.cy + r), fill=(15, 20, 34), outline=(226, 232, 240), width=10)

        for x, y, _, _, life in self.sparks:
            sr = max(3, int(life * 20))
            draw.ellipse((x - sr, y - sr, x + sr, y + sr), fill=(254, 240, 138))

        for o in self.orbs:
            # Spinning blade spikes
            for k in range(4):
                ang = o["angle"] + k * (math.pi / 2)
                bx = o["x"] + math.cos(ang) * (o["r"] + 24)
                by = o["y"] + math.sin(ang) * (o["r"] + 24)
                draw.line((o["x"], o["y"], bx, by), fill=(250, 204, 21), width=10)
            draw_glow_circle(draw, o["x"], o["y"], o["r"], o["color"])
            hp = int(self.red_hp if o["team"] == "RED" else self.blue_hp)
            fnt = load_font(34, bold=True)
            tb = draw.textbbox((0, 0), str(hp), font=fnt)
            draw.text((o["x"] - (tb[2] - tb[0]) / 2, o["y"] - (tb[3] - tb[1]) / 2 - 4), str(hp), fill=(15, 23, 42), font=fnt)

        draw_rounded_badge(draw, (190, SAFE_BOTTOM - 90, self.width - 190, SAFE_BOTTOM), f"TIME  {self.time:04.1f}s", fill=(18, 24, 42), outline=(148, 163, 184), font_size=36)

    def get_status(self) -> SimStatus:
        return SimStatus(winner=self._winner, tension=self._tension, scores={"RED": self.red_hp, "BLUE": self.blue_hp})
'''
    job = db.create_job(
        batch_id=batch_id,
        title="Demo Blade Duel (Multi-Part Test)",
        brief="Sandbox pipeline verification: Red vs Blue spinning blade orbs in circular arena with Sudden Death escalation.",
        image_paths=[],
        platforms=["youtube_shorts", "tiktok"],
        max_part_sec=max_part_sec,
    )
    job_id = job["id"]
    job_dir = STAGING_DIR / batch_id / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    sim_path = job_dir / "sim.py"
    sim_path.write_text(demo_code.strip(), encoding="utf-8")

    settings = db.get_settings()
    db.update_job(job_id, status="CODING", attempt=1)
    res = run_simulation_harness(
        sim_path=sim_path,
        output_dir=job_dir,
        max_part_sec=max_part_sec,
        min_part_sec=10,
        max_total_sec=90,
        width=1080,
        height=1920,
        fps=30,
        cta_pool=settings.get("cta_pool"),
        log_cb=lambda m: _log(job_id, "DEMO", m),
    )
    if not res.ok or not res.parts:
        db.update_job(job_id, status="FAILED", error_message=res.error)
        return db.get_job(job_id) or {}

    parts = db.replace_video_parts(job_id, res.parts)
    qa_report = review_job_outputs(
        job_dir=job_dir,
        title=job["title"],
        brief=job["brief"],
        image_paths=[],
        parts=parts,
        winner=res.winner,
        qa_sheet_path=res.qa_sheet_path,
        sim_code_path=sim_path,
        settings=settings,
        log_cb=lambda m: _log(job_id, "QA", m),
    )
    db.update_job(
        job_id,
        status="PENDING_APPROVAL" if qa_report["passed"] else "QA_FAILED",
        seed=res.seed,
        winner=res.winner,
        total_duration=res.total_duration,
        num_parts=len(parts),
        sim_code_path=str(sim_path),
        qa_sheet_path=res.qa_sheet_path,
        qa_score=qa_report["total_score"],
        qa_passed=1 if qa_report["passed"] else 0,
        qa_report=qa_report,
    )
    _refresh_batch_status(batch_id)
    return db.get_job(job_id) or {}
