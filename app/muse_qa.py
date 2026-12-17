"""Independent checks against the uploaded Muse file, not the requested metadata."""
import base64
import json
import logging
import subprocess
from fractions import Fraction
from threading import Lock

from fastapi import HTTPException

from app import db
from app.integrations import muse_drive

# Keep only one decoder active on the small Render instance.
_decoder = Lock()


def inspect_video(
    path,
    seconds,
    *,
    duration_mode: str = "exact",
    duration_min: float | None = None,
    duration_max: float | None = None,
):
    result = subprocess.run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate",
        "-of", "json", str(path),
    ], capture_output=True, check=True, timeout=20)
    info = json.loads(result.stdout)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), {})
    duration = float(info["format"]["duration"])
    fps = float(Fraction(video["avg_frame_rate"]))
    size = f"{video['width']}×{video['height']}"
    if (duration_mode or "exact").lower() == "range":
        dmin = float(duration_min) if duration_min is not None else 3.0
        dmax = float(duration_max) if duration_max is not None else float(seconds)
        duration_ok = (dmin - 0.15) <= duration <= (dmax + 0.15)
    else:
        duration_ok = abs(duration - seconds) <= 0.15
    checks = {
        "Thời lượng": duration_ok,
        "720×1280": size == "720×1280",
        "24 fps": abs(fps - 24) <= 0.05,
        "H.264": video["codec_name"] == "h264",
        "AAC": audio.get("codec_name") == "aac",
    }
    if not 0 < duration <= 65 or video["width"] * video["height"] > 4096 * 2160:
        raise ValueError("Unexpected video dimensions or length")
    sheet = path.with_suffix(".jpg")
    subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-xerror", "-threads", "1",
        "-protocol_whitelist", "file", "-f", "mov", "-i", str(path),
        "-filter_threads", "1", "-vf", f"fps=8/{duration},scale=180:320,tile=4x2",
        "-frames:v", "1", "-q:v", "3", "-y", str(sheet),
    ], capture_output=True, check=True, timeout=90)
    summary = f"{duration:.2f}s · {size} · {fps:.2f} fps · {video['codec_name']} / {audio.get('codec_name', '—')}"
    return {"technical_status": "PASS" if all(checks.values()) else "FAIL",
            "checks": checks, "summary_vi": summary, "duration": duration}, sheet.read_bytes()


def check_job(job_id, fid):
    with _decoder:
        job = db.get_job(job_id)
        if not job or job["status"] != "PENDING_APPROVAL" or not any(
            p["gdrive_file_id"] == fid for p in job["parts"]
        ):
            return
        image = None
        try:
            with muse_drive.local_video(fid, job_id, job["attempt"]) as path:
                report, image = inspect_video(
                    path,
                    job["max_part_sec"],
                    duration_mode=job.get("duration_mode") or "exact",
                    duration_min=job.get("duration_min_seconds"),
                    duration_max=job.get("duration_max_seconds"),
                )
        except (HTTPException, OSError, ValueError, KeyError, ZeroDivisionError, StopIteration, subprocess.SubprocessError) as exc:
            logging.warning("Muse QA %s: %s", job_id, type(exc).__name__)
            report = {"technical_status": "ERROR", "summary_vi": "Chưa kiểm tra được MP4. Kiểm tra quyền Drive rồi chạy lại QA."}
        with db.get_conn(immediate=True) as conn:
            suffix = " FOR UPDATE" if conn.is_pg else ""
            current = conn.fetchone("""SELECT qa_report_json FROM jobs WHERE id=? AND status='PENDING_APPROVAL'
                AND EXISTS(SELECT 1 FROM video_parts WHERE job_id=? AND gdrive_file_id=?)""" + suffix,
                (job_id, job_id, fid))
            if not current:
                return
            qa = json.loads(current["qa_report_json"] or "{}")
            qa.pop("checks", None)
            qa.update(report)
            passed = report["technical_status"] == "PASS"
            ref = None
            if image:
                blob = f"qa_{job['parts'][0]['id']}"
                conn.execute("""INSERT INTO media_blobs(id,job_id,kind,filename,mime_type,data_b64,created_at)
                    VALUES(?,?,'qa_sheet','qa_sheet.jpg','image/jpeg',?,?)
                    ON CONFLICT(id) DO UPDATE SET data_b64=excluded.data_b64""",
                    (blob, job_id, base64.b64encode(image).decode(), db.utc_now()))
                ref = f"db://{blob}.jpg"
            measured_dur = report.get("duration")
            if measured_dur is None:
                measured_dur = job.get("total_duration") if job.get("total_duration") is not None else job["max_part_sec"]
            conn.execute("""UPDATE jobs SET qa_report_json=?,qa_passed=?,qa_sheet_path=COALESCE(?,qa_sheet_path),
                total_duration=?,num_parts=1,updated_at=? WHERE id=?""",
                (json.dumps(qa, ensure_ascii=False), int(passed), ref,
                 measured_dur, db.utc_now(), job_id))
            if report.get("duration") is not None:
                conn.execute(
                    "UPDATE video_parts SET duration=? WHERE job_id=? AND gdrive_file_id=?",
                    (float(report["duration"]), job_id, fid),
                )
    if passed:
        from app.eclipse_batch import release_voice
        release_voice(job_id)
        from app.editor import release
        release(job, fid)
