"""Local Scout reports progress. Only a verified Drive cut becomes a review job."""
from datetime import date
import json
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, Field, HttpUrl, StrictBool

from app import db, muse_qa
from app.integrations import muse_drive

router = APIRouter(prefix="/api/scout")


class Controls(BaseModel):
    enabled: StrictBool = True
    topic: str = Field(default="", max_length=350)


class Idea(BaseModel):
    topic: str = Field(min_length=1, max_length=200)
    angle: str = Field(max_length=500)
    rationale: str = Field(max_length=1000)
    sourceUrls: list[HttpUrl] = Field(min_length=1, max_length=10)


class Delivery(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    script: str = Field(min_length=1, max_length=4000)
    caption: str = Field(min_length=1, max_length=6000)
    voice: str = Field(max_length=100)
    duration: float = Field(gt=0, le=360)
    file_id: str = Field(pattern=r"^[A-Za-z0-9_-]{10,200}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Report(BaseModel):
    stage: Literal["RESEARCH", "PENDING_LLM", "PLANNING", "MUSE", "RENDERING", "QA", "DRIVE", "FAILED", "READY"]
    muse_job: str | None = Field(default=None, pattern=r"^job_[a-zA-Z0-9_]+$")
    muse_file: str | None = None
    reused: bool = False
    stories: int = Field(default=0, ge=0)
    guides: int = Field(default=0, ge=0)
    ideas: list[Idea] = Field(default_factory=list, max_length=3)
    notes: str = Field(default="", max_length=18000)
    error: str = Field(default="", max_length=500)
    delivery: Delivery | None = None


@router.get("")
def dashboard():
    with db.get_conn() as conn:
        row = conn.fetchone("SELECT value FROM app_settings WHERE key='scout_controls'")
        runs = conn.fetchall("""SELECT r.*,j.status FROM scout_runs r LEFT JOIN jobs j ON r.job_id=j.id
                                 ORDER BY r.day DESC LIMIT 14""")
        for run in runs:
            run.update(json.loads(run.pop("payload")))
            if run.get("muse_job"):
                source = conn.fetchone("SELECT status,error_message,attempt,brief FROM jobs WHERE id=?", (run["muse_job"],))
                run["muse_status"] = source["status"] if source else "DELETED"
                if source and manual_allowed(source):
                    run["manual_filename"] = muse_drive.filename(run["muse_job"], source["attempt"])
                    run["manual_prompt"] = source["brief"]
    return {"controls": json.loads(row["value"]) if row else Controls().model_dump(), "runs": runs}


def manual_allowed(job):
    return (job["status"] == "FAILED" and
            "scheduled_video_not_available" in (job["error_message"] or "").lower())


@router.put("/master/{jid}/{fid}")
def manual_master(jid: str, fid: str, background: BackgroundTasks):
    job = db.get_job(jid)
    if (not job or job["source_mode"] != "muse_hook" or not manual_allowed(job)
            or job["parts"] or not job["title"].startswith("Scout · Muse · ")):
        raise HTTPException(409, "Job không chờ video Muse thủ công.")
    with muse_drive._source(fid, jid, job["attempt"]):
        pass
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        changed = conn.execute("""UPDATE jobs SET status='PENDING_APPROVAL',error_message=NULL,
            muse_retry_after=NULL,qa_passed=0,qa_report_json=?,num_parts=1,updated_at=?
            WHERE id=? AND status='FAILED' AND attempt=? AND updated_at=?""",
            (json.dumps({"technical_status":"RUNNING"}), now, jid, job["attempt"], job["updated_at"]))
        if not changed.rowcount:
            raise HTTPException(409, "Job đã thay đổi.")
        conn.execute("""INSERT INTO video_parts(id,job_id,part_index,total_parts,file_path,
            duration,is_final,gdrive_file_id,gdrive_web_link,created_at)
            VALUES (?,?,1,1,'',?,1,?,?,?)""",
            (db.new_id("part"), jid, job["max_part_sec"], fid,
             f"https://drive.google.com/file/d/{fid}/view", now))
    background.add_task(muse_qa.check_job, jid, fid)
    return {"ok": True}


@router.put("/controls")
def configure(settings: Controls):
    with db.get_conn() as conn:
        conn.execute("""INSERT INTO app_settings(key,value) VALUES('scout_controls',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (settings.model_dump_json(),))
    return settings


@router.put("/runs/{day}")
def sync(day: date, report: Report, variant: str = Query("daily", pattern="^[a-z][a-z0-9-]{0,30}$")):
    suffix = "" if variant == "daily" else "_" + variant
    key = day.isoformat() + suffix
    cut = report.delivery
    if report.muse_job:
        source = db.get_job(report.muse_job)
        if not source or source["source_mode"] != "muse_hook":
            raise HTTPException(409, "Nguồn không phải video Muse.")
        if cut and (not source["qa_passed"] or not report.muse_file or not any(
                p["gdrive_file_id"] == report.muse_file for p in source["parts"])):
            raise HTTPException(409, "Nguồn Muse đã thay đổi hoặc chưa đạt QA.")
    elif (suffix and cut) or report.stage == "MUSE":
        raise HTTPException(422, "Thiếu nguồn Muse")
    if (report.stage == "READY") != bool(cut) or (cut and len(report.ideas) != 3):
        raise HTTPException(422, "Cần ba ý tưởng và video đã kiểm tra để bàn giao.")
    if cut:
        with muse_drive._source(cut.file_id, "", 1, digest=cut.digest):
            pass
    now = db.utc_now()
    jid = f"job_scout_{day:%Y%m%d}{suffix}" if cut else None
    payload = report.model_dump_json(exclude={"stage"})
    with db.get_conn(immediate=True) as conn:
        changed = conn.execute("""INSERT INTO scout_runs(day,stage,payload,updated_at,job_id)
            VALUES(?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET stage=excluded.stage,
            payload=excluded.payload,updated_at=excluded.updated_at,job_id=excluded.job_id
            WHERE scout_runs.job_id IS NULL""", (key, report.stage, payload, now, jid))
        if not changed.rowcount:
            previous = conn.fetchone("SELECT payload FROM scout_runs WHERE day=?", (key,))
            if cut and json.loads(previous["payload"])["delivery"]["digest"] == cut.digest:
                return {"job_id": jid, "duplicate": True}
            raise HTTPException(409, "Ngày này đã bàn giao video.")
        if cut:
            conn.execute("""INSERT INTO batches(id,name,status,created_at)
                VALUES('batch_scout','Scout · Video mỗi sáng','COMPLETED',?) ON CONFLICT(id) DO NOTHING""", (now,))
            conn.execute("""INSERT INTO jobs(id,batch_id,title,brief,status,source_mode,source_provider,
                video_type,language,voice_script,total_duration,num_parts,qa_passed,created_at,updated_at)
                VALUES(?,'batch_scout',?,?,'PENDING_APPROVAL','scout','scout','voiceover','vi',?,?,1,1,?,?)""",
                (jid, cut.title, cut.caption, cut.script, cut.duration, now, now))
            conn.execute("""INSERT INTO video_parts(id,job_id,part_index,total_parts,file_path,duration,
                is_final,gdrive_file_id,gdrive_web_link,created_at) VALUES(?,?,1,1,?,?,1,?,?,?)""",
                (db.new_id("part"), jid, "sha256:" + cut.digest, cut.duration, cut.file_id,
                 f"https://drive.google.com/file/d/{cut.file_id}/view", now))
    return {"job_id": jid}


def decide(job_id, status):
    with db.get_conn(immediate=True) as conn:
        changed = conn.execute("""UPDATE jobs SET status=?,updated_at=? WHERE id=? AND
            source_mode='scout' AND status='PENDING_APPROVAL'""", (status, db.utc_now(), job_id))
        if not changed.rowcount:
            raise HTTPException(409, "Video không còn chờ duyệt.")
    return {"ok": True, "manual": True, "scheduled_tasks": 0, "tasks": []}
