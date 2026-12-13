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


def inspect_video(path, seconds):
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
    checks = {
        "Thời lượng": abs(duration - seconds) <= 0.15,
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
                report, image = inspect_video(path, job["max_part_sec"])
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
            conn.execute("""UPDATE jobs SET qa_report_json=?,qa_passed=?,qa_sheet_path=COALESCE(?,qa_sheet_path),
                total_duration=?,num_parts=1,updated_at=? WHERE id=?""",
                (json.dumps(qa, ensure_ascii=False), int(passed), ref,
                 report.get("duration", job["max_part_sec"]), db.utc_now(), job_id))
