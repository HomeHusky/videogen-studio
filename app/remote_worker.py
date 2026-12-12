from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from app.config import BASE_DIR, DATA_DIR
from app.video_sdk.harness import run_simulation_harness
from app.video_sdk.web_harness import run_web_simulation_harness

load_dotenv(BASE_DIR / ".env")

REMOTE_WORK_DIR = DATA_DIR / "remote_work"
REMOTE_WORK_DIR.mkdir(parents=True, exist_ok=True)


def _get_base_url(cli_url: str | None) -> str:
    url = (cli_url or os.getenv("REMOTE_APP_URL") or "http://127.0.0.1:8000").strip().rstrip("/")
    return url


def _build_client(base_url: str, token: str | None, username: str | None, password: str | None) -> httpx.Client:
    tok = (token or os.getenv("WORKER_API_TOKEN") or "").strip()
    user = (username or os.getenv("REMOTE_USERNAME") or os.getenv("APP_USERNAME") or "").strip()
    pwd = (password or os.getenv("REMOTE_PASSWORD") or os.getenv("APP_PASSWORD") or "").strip()

    is_local = "127.0.0.1" in base_url or "localhost" in base_url
    headers: dict[str, str] = {}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
        return httpx.Client(base_url=base_url, headers=headers, timeout=60.0, trust_env=not is_local)

    client = httpx.Client(base_url=base_url, timeout=60.0, trust_env=not is_local)
    if user and pwd:
        r = client.post("/api/auth/login", json={"username": user, "password": pwd})
        if r.status_code == 200:
            data = r.json()
            if data.get("token"):
                client.headers["Authorization"] = f"Bearer {data['token']}"
    return client


def cmd_pull(args: argparse.Namespace) -> None:
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        params: dict[str, str] = {}
        if args.batch_id:
            params["batch_id"] = args.batch_id
        if args.job_id:
            params["job_id"] = args.job_id
        r = client.get("/api/worker/queued", params=params)
        r.raise_for_status()
        payload = r.json()

        local_jobs = []
        for j in payload.get("jobs") or []:
            jid = j["job_id"]
            work_dir = REMOTE_WORK_DIR / jid
            work_dir.mkdir(parents=True, exist_ok=True)

            local_imgs: list[str] = []
            for idx, img_url in enumerate(j.get("image_urls") or [], start=1):
                ir = client.get(img_url)
                if ir.status_code == 200:
                    ext = Path(img_url.split("?")[0]).suffix or ".png"
                    dest = work_dir / f"ref_{idx}{ext}"
                    dest.write_bytes(ir.content)
                    local_imgs.append(str(dest))

            meta = {
                "job_id": jid,
                "batch_id": j["batch_id"],
                "batch_name": j["batch_name"],
                "title": j["title"],
                "brief": j["brief"],
                "max_part_sec": j["max_part_sec"],
                "status": j["status"],
                "attempt": j.get("attempt", 0),
                "user_note": j.get("user_note"),
                "feedback_history": j.get("feedback_history") or [],
                "memory": payload.get("memory") or {},
                "image_paths": local_imgs,
                "work_dir": str(work_dir),
                "sim_code_path": str(work_dir / "sim.py"),
                "settings": payload.get("settings") or {},
            }
            (work_dir / "job_meta.json").write_text(
                json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            local_jobs.append(meta)

        print(json.dumps({
            "remote_url": base_url,
            "count": len(local_jobs),
            "settings": payload.get("settings") or {},
            "jobs": local_jobs,
        }, indent=2, ensure_ascii=False))


def cmd_claim(args: argparse.Namespace) -> None:
    """
    Atomically claim 1 job from the Render control plane so multiple render agents/PCs
    can work in parallel without ever picking the same job.
    """
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        body: dict[str, Any] = {
            "worker_id": args.worker_id,
            "lease_seconds": int(args.lease_seconds),
        }
        if args.batch_id:
            body["batch_id"] = args.batch_id
        if args.providers:
            body["providers"] = [p.strip() for p in args.providers.split(",") if p.strip()]
        r = client.post("/api/worker/claim", json=body)
        r.raise_for_status()
        data = r.json()
        if not data.get("claimed") or not data.get("job"):
            print(json.dumps({"claimed": False, "job": None}, indent=2))
            return

        j = data["job"]
        jid = j["job_id"]
        work_dir = REMOTE_WORK_DIR / jid
        work_dir.mkdir(parents=True, exist_ok=True)

        local_imgs: list[str] = []
        for idx, img_url in enumerate(j.get("image_urls") or [], start=1):
            ir = client.get(img_url)
            if ir.status_code == 200:
                ext = Path(img_url.split("?")[0]).suffix or ".png"
                dest = work_dir / f"ref_{idx}{ext}"
                dest.write_bytes(ir.content)
                local_imgs.append(str(dest))

        meta = {
            **j,
            "image_paths": local_imgs,
            "work_dir": str(work_dir),
            "sim_code_path": str(work_dir / "sim.py"),
            "settings": data.get("settings") or {},
            "memory": data.get("memory") or {},
        }
        (work_dir / "job_meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"claimed": True, "remote_url": base_url, "job": meta}, indent=2, ensure_ascii=False))


def cmd_heartbeat(args: argparse.Namespace) -> None:
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        r = client.post(
            f"/api/worker/jobs/{args.job_id}/heartbeat",
            json={"worker_id": args.worker_id, "lease_seconds": int(args.lease_seconds)},
        )
        r.raise_for_status()
        print(json.dumps(r.json()))


def cmd_status(args: argparse.Namespace) -> None:
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        r = client.post(
            f"/api/worker/jobs/{args.job_id}/status",
            json={"status": args.status, "stage": args.stage, "msg": args.msg},
        )
        r.raise_for_status()
        print(json.dumps(r.json(), ensure_ascii=False))


def cmd_render(args: argparse.Namespace) -> None:
    work_dir = REMOTE_WORK_DIR / args.job_id
    meta_path = work_dir / "job_meta.json"
    if not meta_path.exists():
        raise SystemExit(f"Missing {meta_path}. Run `pull` first.")
    meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    settings = meta.get("settings") or {}
    img_paths = meta.get("image_paths") or []
    ref_img = Path(img_paths[0]) if img_paths and Path(img_paths[0]).exists() else None

    scene_html = Path(args.scene_html) if getattr(args, "scene_html", None) else (work_dir / "scene.html")
    sim_path = Path(args.sim_path) if args.sim_path else (work_dir / "sim.py")

    # Auto-choose WebGL/Three.js engine if scene.html is present (and explicitly requested or newer than sim.py)
    use_web = False
    if getattr(args, "scene_html", None):
        use_web = True
    elif scene_html.exists() and (not sim_path.exists() or scene_html.stat().st_mtime >= sim_path.stat().st_mtime):
        use_web = True

    min_sec = int(settings.get("min_part_seconds", 30))
    wm_kwargs = {
        "watermark_enabled": bool(settings.get("watermark_enabled", True)),
        "watermark_text": str(settings.get("watermark_text") or "@husveo"),
        "watermark_position": str(settings.get("watermark_position") or "top_left"),
        "watermark_opacity": float(settings.get("watermark_opacity", 0.62)),
    }
    if use_web:
        if not scene_html.exists():
            raise SystemExit(f"Missing scene.html at {scene_html}")
        res = run_web_simulation_harness(
            scene_html_path=scene_html,
            output_dir=work_dir,
            max_part_sec=int(meta.get("max_part_sec", 45)),
            min_part_sec=min_sec,
            max_total_sec=240,
            width=1080,
            height=1920,
            fps=int(args.fps or 30),
            cta_pool=settings.get("cta_pool"),
            ref_image_path=ref_img,
            **wm_kwargs,
        )
    else:
        if not sim_path.exists():
            raise SystemExit(f"Missing sim.py or scene.html in {work_dir}")
        res = run_simulation_harness(
            sim_path=sim_path,
            output_dir=work_dir,
            max_part_sec=int(meta.get("max_part_sec", 45)),
            min_part_sec=min_sec,
            max_total_sec=240,
            width=1080,
            height=1920,
            fps=int(args.fps or 30),
            cta_pool=settings.get("cta_pool"),
            ref_image_path=ref_img,
            **wm_kwargs,
        )
    if not res.ok or not res.parts:
        print(json.dumps({"ok": False, "error": res.error}, indent=2, ensure_ascii=False))
        sys.exit(1)

    out = {
        "ok": True,
        "engine": "webgl_threejs" if use_web else "python_sdk",
        "job_id": args.job_id,
        "winner": res.winner,
        "seed": res.seed,
        "total_duration": res.total_duration,
        "qa_sheet_path": res.qa_sheet_path,
        "parts": res.parts,
    }
    (work_dir / "render_result.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(out, indent=2, ensure_ascii=False))


def _make_mobile_preview(src_mp4: Path, out_mp4: Path) -> Path:
    """Transcode a crisp 540x960 faststart mobile preview (~1MB) for instant first-party HTML5 playback."""
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(src_mp4),
        "-vf", "scale=540:960:force_original_aspect_ratio=decrease",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-maxrate", "750k", "-bufsize", "1500k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "80k",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_mp4.exists():
        return src_mp4
    return out_mp4


def cmd_cloud_check(args: argparse.Namespace) -> None:
    """
    One-shot Cloud Automation check: registers/heartbeats this Cloud account on Web App
    and claims 1 pending cloud_dispatch trigger if present.
    """
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        r = client.post(
            "/api/worker/cloud-dispatch/claim",
            json={"worker_id": args.worker_id, "name": getattr(args, "name", None) or args.worker_id},
        )
        r.raise_for_status()
        print(json.dumps(r.json(), indent=2, ensure_ascii=False))


def cmd_cloud_done(args: argparse.Namespace) -> None:
    """Auto-clear the one-shot Cloud Dispatch trigger after finishing."""
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        r = client.post(
            f"/api/worker/cloud-dispatch/{args.command_id}/complete",
            json={"status": args.status, "result_msg": args.msg, "worker_id": getattr(args, "worker_id", None)},
        )
        r.raise_for_status()
        print(json.dumps(r.json(), indent=2, ensure_ascii=False))


def cmd_push(args: argparse.Namespace) -> None:
    base_url = _get_base_url(args.url)
    work_dir = REMOTE_WORK_DIR / args.job_id
    rr_path = work_dir / "render_result.json"
    if not rr_path.exists():
        raise SystemExit(f"Missing {rr_path}. Run `render` first.")
    rr = json.loads(rr_path.read_text(encoding="utf-8-sig"))

    qa_report: dict[str, Any] = {}
    if args.qa_file and Path(args.qa_file).exists():
        qa_report = json.loads(Path(args.qa_file).read_text(encoding="utf-8-sig"))

    gd_parts_map: dict[int, dict[str, str]] = {}
    gd_raw = None
    if getattr(args, "gdrive_parts_file", None) and Path(args.gdrive_parts_file).exists():
        gd_raw = Path(args.gdrive_parts_file).read_text(encoding="utf-8-sig")
    elif args.gdrive_parts_json:
        gd_raw = args.gdrive_parts_json
    if gd_raw:
        for item in json.loads(gd_raw):
            gd_parts_map[int(item["part_index"])] = item

    parts_payload = []
    for p in rr.get("parts") or []:
        gd = gd_parts_map.get(int(p["part_index"])) or {}
        parts_payload.append({
            "part_index": p["part_index"],
            "total_parts": p["total_parts"],
            "file_path": "",
            "duration": p["duration"],
            "has_cta": p.get("has_cta", False),
            "cta_text": p.get("cta_text"),
            "is_final": p.get("is_final", False),
            "gdrive_file_id": gd.get("file_id"),
            "gdrive_web_link": gd.get("web_link"),
        })

    qa_score = int(qa_report.get("total_score", 85))
    scores = qa_report.get("scores") or {}
    rules = qa_report.get("rules") or {}
    meta_path = work_dir / "job_meta.json"
    min_req = 30
    if meta_path.exists():
        try:
            min_req = int((json.loads(meta_path.read_text(encoding="utf-8-sig")).get("settings") or {}).get("min_part_seconds", 30))
        except Exception:
            min_req = 30
    # Hard Reference Fidelity + Minimum Duration + Non-Vacuous QA Gate!
    # Prevents vacuously true passes (empty parts, missing winner, empty scores dict)
    ref_ok = True
    if not parts_payload or not (rr.get("winner") or "").strip():
        ref_ok = False
    if not scores:
        ref_ok = False
    if float(rr.get("total_duration", 0.0)) < float(min_req) - 0.5:
        ref_ok = False
    if rules.get("matches_reference") is False:
        ref_ok = False
    if "ref_fidelity" in scores and int(scores["ref_fidelity"]) < 18:
        ref_ok = False
    if "visual_craft" in scores and int(scores["visual_craft"]) < 18:
        ref_ok = False
    qa_passed = bool(
        ref_ok
        and qa_score >= 80
        and not qa_report.get("hard_fails")
        and qa_report.get("passed", True)
    )

    with _build_client(base_url, args.token, args.username, args.password) as client:
        qa_sheet = rr.get("qa_sheet_path")
        if qa_sheet and Path(qa_sheet).exists():
            with Path(qa_sheet).open("rb") as f:
                client.post(
                    f"/api/worker/jobs/{args.job_id}/qa-sheet",
                    files={"file": ("qa_sheet.jpg", f, "image/jpeg")},
                )

        r = client.post(
            f"/api/worker/jobs/{args.job_id}/complete",
            json={
                "winner": rr.get("winner"),
                "seed": rr.get("seed"),
                "total_duration": rr.get("total_duration", 0.0),
                "qa_score": qa_score,
                "qa_passed": qa_passed,
                "qa_report": qa_report,
                "gdrive_folder_url": args.gdrive_folder_url or None,
                "parts": parts_payload,
            },
        )
        r.raise_for_status()

        # Upload lightweight 540x960 faststart mobile previews so iOS/Android play natively without 3rd-party cookies!
        for p in rr.get("parts") or []:
            src = Path(p.get("file_path") or "")
            if src.exists():
                try:
                    client.post(
                        f"/api/worker/jobs/{args.job_id}/parts/{p['part_index']}/sync-progress",
                        json={"pct": 15, "stage": "Đang nén bản preview mobile..."},
                    )
                except Exception:
                    pass
                prev = _make_mobile_preview(src, work_dir / f"preview_part_{p['part_index']}.mp4")
                with prev.open("rb") as vf:
                    client.post(
                        f"/api/worker/jobs/{args.job_id}/parts/{p['part_index']}/video",
                        files={"file": (f"part_{p['part_index']}.mp4", vf, "video/mp4")},
                        timeout=90.0,
                    )
        print(json.dumps(r.json(), indent=2, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync local Antigravity /schedule Worker with Render Web App")
    parser.add_argument("--url", default=None, help="Remote Web App URL (default: REMOTE_APP_URL env)")
    parser.add_argument("--token", default=None, help="Bearer WORKER_API_TOKEN")
    parser.add_argument("--username", default=None, help="Web App login username")
    parser.add_argument("--password", default=None, help="Web App login password")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cc = sub.add_parser("cloud-check", help="Register Cloud agent & claim one-shot Cloud Dispatch trigger")
    p_cc.add_argument("--worker-id", default=os.getenv("WORKER_ID", "cloud-agy-1"))
    p_cc.add_argument("--name", default=os.getenv("WORKER_NAME", ""))
    p_cc.set_defaults(func=cmd_cloud_check)

    p_cd = sub.add_parser("cloud-done", help="Mark one-shot Cloud Dispatch trigger DONE (auto-clear)")
    p_cd.add_argument("command_id")
    p_cd.add_argument("--worker-id", default=os.getenv("WORKER_ID", "cloud-agy-1"))
    p_cd.add_argument("--status", default="DONE")
    p_cd.add_argument("--msg", default="Cloud one-shot dispatch finished.")
    p_cd.set_defaults(func=cmd_cloud_done)

    p_pull = sub.add_parser("pull")
    p_pull.add_argument("--batch-id", default=None)
    p_pull.add_argument("--job-id", default=None)
    p_pull.set_defaults(func=cmd_pull)

    p_claim = sub.add_parser("claim")
    p_claim.add_argument("--worker-id", required=True)
    p_claim.add_argument("--providers", default=None)
    p_claim.add_argument("--batch-id", default=None)
    p_claim.add_argument("--lease-seconds", type=int, default=600)
    p_claim.set_defaults(func=cmd_claim)

    p_hb = sub.add_parser("heartbeat")
    p_hb.add_argument("job_id")
    p_hb.add_argument("--worker-id", required=True)
    p_hb.add_argument("--lease-seconds", type=int, default=600)
    p_hb.set_defaults(func=cmd_heartbeat)

    p_st = sub.add_parser("status")
    p_st.add_argument("job_id")
    p_st.add_argument("status")
    p_st.add_argument("--stage", default=None)
    p_st.add_argument("--msg", default="")
    p_st.set_defaults(func=cmd_status)

    p_ren = sub.add_parser("render")
    p_ren.add_argument("job_id")
    p_ren.add_argument("--sim-path", default=None)
    p_ren.add_argument("--scene-html", default=None)
    p_ren.add_argument("--fps", type=int, default=30)
    p_ren.set_defaults(func=cmd_render)

    p_push = sub.add_parser("push")
    p_push.add_argument("job_id")
    p_push.add_argument("--qa-file", required=True)
    p_push.add_argument("--gdrive-folder-url", default="")
    p_push.add_argument("--gdrive-parts-json", default="[]")
    p_push.add_argument("--gdrive-parts-file", default=None)
    p_push.set_defaults(func=cmd_push)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
