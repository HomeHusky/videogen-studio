from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app import db
from app.agents.reviewer import _deterministic_checks
from app.config import STAGING_DIR
from app.video_sdk.harness import run_simulation_harness


def _refresh_batch_status(batch_id: str) -> None:
    jobs = db.list_jobs(batch_id=batch_id)
    if not jobs:
        return
    active = {"QUEUED", "CODING", "RENDERING", "QA_REVIEW", "REPAIRING", "UPLOADING_GDRIVE"}
    if any(j["status"] in active for j in jobs):
        db.update_batch_status(batch_id, "RUNNING")
    else:
        db.update_batch_status(batch_id, "READY_FOR_REVIEW", finished_at=db.utc_now())


def cmd_list_queued(args: argparse.Namespace) -> None:
    db.init_db()
    settings = db.get_settings()
    if args.job_id:
        j = db.get_job(args.job_id)
        jobs = [j] if j else []
    else:
        all_jobs = db.list_jobs(batch_id=args.batch_id)
        jobs = [
            j for j in all_jobs
            if j.get("source_mode", "auto_code") == "auto_code"
            and j["status"] in ("QUEUED", "FAILED", "QA_FAILED", "REPAIRING")
        ]

    out = []
    for j in jobs:
        batch = db.get_batch(j["batch_id"])
        job_dir = STAGING_DIR / j["batch_id"] / j["id"]
        job_dir.mkdir(parents=True, exist_ok=True)
        out.append({
            "job_id": j["id"],
            "batch_id": j["batch_id"],
            "batch_name": batch["name"] if batch else j["batch_id"],
            "title": j["title"],
            "brief": j["brief"],
            "image_paths": j["image_paths"],
            "max_part_sec": j["max_part_sec"],
            "status": j["status"],
            "attempt": j["attempt"],
            "user_note": j.get("user_note"),
            "sim_code_path": j.get("sim_code_path") or str(job_dir / "sim.py"),
            "staging_dir": str(job_dir),
        })

    print(json.dumps({
        "count": len(out),
        "settings": {
            "min_qa_score": settings.get("min_qa_score", 80),
            "max_repair_rounds": settings.get("max_repair_rounds", 2),
            "gdrive_enabled": settings.get("gdrive_enabled", False),
            "gdrive_folder_id": settings.get("gdrive_folder_id", ""),
        },
        "jobs": out,
    }, indent=2, ensure_ascii=False))


def cmd_set_status(args: argparse.Namespace) -> None:
    db.init_db()
    j = db.get_job(args.job_id)
    if not j:
        raise SystemExit(f"Job not found: {args.job_id}")
    patch: dict[str, Any] = {"status": args.status}
    if args.status == "FAILED" and args.msg:
        patch["error_message"] = args.msg
    elif args.status in ("CODING", "RENDERING", "QA_REVIEW", "PENDING_APPROVAL"):
        patch["error_message"] = None
    db.update_job(args.job_id, **patch)
    if args.msg:
        db.append_job_log(args.job_id, args.stage or args.status, args.msg)
    _refresh_batch_status(j["batch_id"])
    print(json.dumps({"ok": True, "job_id": args.job_id, "status": args.status}))


def cmd_render_job(args: argparse.Namespace) -> None:
    db.init_db()
    j = db.get_job(args.job_id)
    if not j:
        raise SystemExit(f"Job not found: {args.job_id}")
    settings = db.get_settings()
    job_dir = STAGING_DIR / j["batch_id"] / j["id"]
    sim_path = Path(args.sim_path) if args.sim_path else (job_dir / "sim.py")
    if not sim_path.exists():
        raise SystemExit(f"sim.py not found at {sim_path}")

    attempt = int(j.get("attempt") or 0) + 1
    db.update_job(j["id"], status="RENDERING", attempt=attempt, sim_code_path=str(sim_path), error_message=None)
    db.append_job_log(j["id"], "HARNESS", f"Running deterministic harness (attempt #{attempt})...")

    res = run_simulation_harness(
        sim_path=sim_path,
        output_dir=job_dir,
        max_part_sec=int(j["max_part_sec"]),
        min_part_sec=int(settings.get("min_part_seconds", 30)),
        max_total_sec=int(settings.get("max_total_seconds", 135)),
        width=int(settings.get("video_width", 1080)),
        height=int(settings.get("video_height", 1920)),
        fps=int(args.fps or settings.get("video_fps", 30)),
        cta_pool=settings.get("cta_pool"),
        log_cb=lambda m: db.append_job_log(j["id"], "HARNESS", m),
    )

    if not res.ok or not res.parts:
        db.update_job(j["id"], status="FAILED", error_message=res.error or "Render failed")
        db.append_job_log(j["id"], "ERROR", (res.error or "Render failed")[:400])
        _refresh_batch_status(j["batch_id"])
        print(json.dumps({"ok": False, "error": res.error}, indent=2, ensure_ascii=False))
        sys.exit(1)

    parts = db.replace_video_parts(j["id"], res.parts)
    db.update_job(
        j["id"],
        status="QA_REVIEW",
        seed=res.seed,
        winner=res.winner,
        total_duration=res.total_duration,
        num_parts=len(parts),
        qa_sheet_path=res.qa_sheet_path,
    )
    print(json.dumps({
        "ok": True,
        "job_id": j["id"],
        "winner": res.winner,
        "seed": res.seed,
        "total_duration": res.total_duration,
        "qa_sheet_path": res.qa_sheet_path,
        "parts": parts,
    }, indent=2, ensure_ascii=False))


def cmd_record_qa(args: argparse.Namespace) -> None:
    db.init_db()
    j = db.get_job(args.job_id)
    if not j:
        raise SystemExit(f"Job not found: {args.job_id}")
    settings = db.get_settings()
    min_score = int(settings.get("min_qa_score", 80))

    raw = json.loads(Path(args.report_file).read_text(encoding="utf-8-sig"))
    sim_path = Path(j["sim_code_path"]) if j.get("sim_code_path") else None
    det_fails, det_checks = _deterministic_checks(j["parts"], j.get("winner"), sim_path)

    scores = raw.get("scores") or {}
    total_score = int(
        sum(int(scores.get(k, 0)) for k in ("hook_2s", "visual_craft", "pacing_cliffhanger", "safezone_english"))
    ) or int(raw.get("total_score", 0))

    raw_rules = raw.get("rules") or {}
    merged_rules = {
        "no_vietnamese": bool(det_checks["no_vietnamese_code"] and raw_rules.get("no_vietnamese", True)),
        "has_winner": bool(det_checks["has_winner"] and raw_rules.get("has_winner", True)),
        "split_cta_ok": bool(det_checks["split_cta_present"] and raw_rules.get("split_cta_ok", True)),
        "visual_sanity": bool(det_checks["tech_9x16_audio"] and raw_rules.get("visual_sanity", True)),
    }
    hard_fails = list(det_fails)
    for f in raw.get("hard_fails") or []:
        if f and f not in hard_fails:
            hard_fails.append(str(f))

    passed = (len(hard_fails) == 0) and (total_score >= min_score) and all(merged_rules.values())
    report = {
        "passed": passed,
        "total_score": total_score,
        "min_threshold": min_score,
        "hard_fails": hard_fails,
        "rules": merged_rules,
        "scores": {
            "hook_2s": int(scores.get("hook_2s", 0)),
            "visual_craft": int(scores.get("visual_craft", 0)),
            "pacing_cliffhanger": int(scores.get("pacing_cliffhanger", 0)),
            "safezone_english": int(scores.get("safezone_english", 0)),
        },
        "summary_vi": raw.get("summary_vi") or "",
        "fix_instructions": raw.get("fix_instructions") or "",
        "reviewer_mode": "antigravity_native",
    }

    job_dir = STAGING_DIR / j["batch_id"] / j["id"]
    (job_dir / "review.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    new_status = "PENDING_APPROVAL" if passed else "QA_FAILED"
    db.update_job(
        j["id"],
        status=new_status,
        qa_score=total_score,
        qa_passed=1 if passed else 0,
        qa_report=report,
        error_message=None if passed else ("; ".join(hard_fails) or f"QA score {total_score}/{min_score}"),
    )
    db.append_job_log(j["id"], "QA", f"Antigravity QA: {total_score}/100 | Passed={passed} | {report['summary_vi']}")
    _refresh_batch_status(j["batch_id"])
    print(json.dumps({"ok": True, "passed": passed, "status": new_status, "total_score": total_score}, ensure_ascii=False))


def cmd_record_gdrive(args: argparse.Namespace) -> None:
    db.init_db()
    j = db.get_job(args.job_id)
    if not j:
        raise SystemExit(f"Job not found: {args.job_id}")
    if args.folder_url:
        db.update_job(j["id"], gdrive_folder_url=args.folder_url)
    if args.parts_json:
        parts = json.loads(args.parts_json)
        for p in parts:
            db.update_video_part_gdrive(p["part_id"], p["file_id"], p["web_link"])
    if j["status"] == "UPLOADING_GDRIVE":
        db.update_job(j["id"], status="PENDING_APPROVAL")
    db.append_job_log(j["id"], "GDRIVE", f"Synced to Google Drive: {args.folder_url}")
    _refresh_batch_status(j["batch_id"])
    print(json.dumps({"ok": True, "job_id": j["id"], "folder_url": args.folder_url}))


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity Native Video Batch Worker CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("list-queued")
    p1.add_argument("--batch-id", default=None)
    p1.add_argument("--job-id", default=None)
    p1.set_defaults(func=cmd_list_queued)

    p2 = sub.add_parser("set-status")
    p2.add_argument("job_id")
    p2.add_argument("status")
    p2.add_argument("--stage", default=None)
    p2.add_argument("--msg", default="")
    p2.set_defaults(func=cmd_set_status)

    p3 = sub.add_parser("render-job")
    p3.add_argument("job_id")
    p3.add_argument("--sim-path", default=None)
    p3.add_argument("--fps", type=int, default=30)
    p3.set_defaults(func=cmd_render_job)

    p4 = sub.add_parser("record-qa")
    p4.add_argument("job_id")
    p4.add_argument("--report-file", required=True)
    p4.set_defaults(func=cmd_record_qa)

    p5 = sub.add_parser("record-gdrive")
    p5.add_argument("job_id")
    p5.add_argument("--folder-url", default="")
    p5.add_argument("--parts-json", default="[]")
    p5.set_defaults(func=cmd_record_gdrive)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
