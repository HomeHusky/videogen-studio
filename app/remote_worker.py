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
from app.integrations.tts import (
    build_kenburns_video_from_images,
    dub_video_with_voiceover,
    synthesize_speech,
)
from app.integrations.video_sources import fetch_video_from_external_source
from app.video_sdk.harness import run_simulation_harness
from app.video_sdk.video_post import process_raw_video_dropin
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
                "video_type": j.get("video_type", "silent_game"),
                "language": j.get("language", "en"),
                "voice_script": j.get("voice_script") or "",
                "voice_config": j.get("voice_config") or {},
                "max_part_sec": j["max_part_sec"],
                "source_provider": j.get("source_provider", "src_antigravity"),
                "source_config": j.get("source_config"),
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


def cmd_render_external(args: argparse.Namespace) -> None:
    """
    Render a claimed job via an external video generation API (Google Veo 3, Muse AI,
    Kling, Runway, or Custom Webhook) OR process an already-downloaded raw `.mp4`,
    then run the unified 9:16 normalization, auto-split, EN Bio CTA, Winner card,
    and QA contact sheet pipeline so `push` works identically to Code 3D renders.
    """
    work_dir = REMOTE_WORK_DIR / args.job_id
    meta_path = work_dir / "job_meta.json"
    if not meta_path.exists():
        raise SystemExit(f"Missing {meta_path}. Run `claim` or `pull` first.")
    meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    settings = meta.get("settings") or {}
    img_paths = [p for p in (meta.get("image_paths") or []) if Path(p).exists()]

    raw_mp4 = Path(args.raw_mp4) if getattr(args, "raw_mp4", None) else (work_dir / "external_raw.mp4")
    src_cfg = dict(meta.get("source_config") or {})
    provider_kind = (
        getattr(args, "provider", None)
        or src_cfg.get("kind")
        or os.getenv("RENDER_BACKEND")
        or "veo_api"
    ).strip().lower()
    if provider_kind in ("veo", "veo3", "veo_api"):
        provider_kind = "veo_api"
    elif provider_kind in ("muse", "muse_ai", "muse_api"):
        provider_kind = "muse_api"
    elif provider_kind in ("kling", "kling_api"):
        provider_kind = "kling_api"
    elif provider_kind in ("webhook", "external_api", "custom_webhook"):
        provider_kind = "custom_webhook"

    src_cfg["kind"] = provider_kind
    if getattr(args, "endpoint_url", None):
        src_cfg["endpoint_url"] = args.endpoint_url
    if getattr(args, "model", None):
        src_cfg["model_name"] = args.model
    if not src_cfg.get("name"):
        src_cfg["name"] = provider_kind

    prompt_en = (getattr(args, "prompt", None) or "").strip()
    if not prompt_en and getattr(args, "prompt_file", None):
        prompt_en = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    if not prompt_en:
        prompt_en = (
            f"Vertical 9:16 high-craft cinematic game video: {meta.get('title', 'Game Arena')}. "
            f"Concept: {meta.get('brief', '')}. English-only HUD, crisp lighting, decisive winner ending."
        )

    if not getattr(args, "raw_mp4", None):
        fetch_video_from_external_source(
            source=src_cfg,
            title=str(meta.get("title") or args.job_id),
            prompt_en=prompt_en,
            image_paths=img_paths,
            output_mp4=raw_mp4,
            log_cb=lambda m: print(m, file=sys.stderr),
        )
    elif not raw_mp4.exists():
        raise SystemExit(f"Missing raw_mp4 at {raw_mp4}")

    winner_name = (getattr(args, "winner", None) or "").strip() or None
    res = process_raw_video_dropin(
        raw_video_path=raw_mp4,
        output_dir=work_dir,
        max_part_sec=int(meta.get("max_part_sec", 45)),
        winner_name=winner_name,
        width=1080,
        height=1920,
        fps=int(args.fps or 30),
        cta_pool=settings.get("cta_pool"),
        log_cb=lambda m: print(m, file=sys.stderr),
    )
    if not res.ok or not res.parts:
        print(json.dumps({"ok": False, "error": res.error}, indent=2, ensure_ascii=False))
        sys.exit(1)

    out = {
        "ok": True,
        "engine": f"external:{provider_kind}",
        "job_id": args.job_id,
        "winner": res.winner,
        "seed": res.seed,
        "total_duration": res.total_duration,
        "qa_sheet_path": res.qa_sheet_path,
        "parts": res.parts,
    }
    (work_dir / "render_result.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(out, indent=2, ensure_ascii=False))


def cmd_voice_dub(args: argparse.Namespace) -> None:
    """
    Synthesize voiceover (ElevenLabs API or Local TTS: Edge / HTTP / Offline),
    mix onto a base video (or auto-build 9:16 Ken Burns video from ref images),
    burn UTF-8 Safe-Zone subtitles, auto-split with VI/EN CTA & outro, and write render_result.json.
    """
    work_dir = REMOTE_WORK_DIR / args.job_id
    meta_path = work_dir / "job_meta.json"
    if not meta_path.exists():
        raise SystemExit(f"Missing {meta_path}. Run `claim` or `pull` first.")
    meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    settings = meta.get("settings") or {}
    vc = dict(meta.get("voice_config") or {})

    lang = "vi" if str(args.language or meta.get("language") or "vi").lower().startswith("vi") else "en"
    script = ""
    if args.script_file and Path(args.script_file).exists():
        script = Path(args.script_file).read_text(encoding="utf-8-sig").strip()
    elif args.script:
        script = args.script.strip()
    else:
        script = (meta.get("voice_script") or meta.get("brief") or "").strip()
    if not script:
        raise SystemExit("Missing voiceover script (voice_script).")

    tts_provider = str(args.tts_provider or vc.get("tts_provider") or settings.get("local_tts_mode") or "edge_tts")
    voice_id = str(args.voice_id or vc.get("voice_id") or "")
    speed = float(vc.get("speed") or 1.0)
    stability = float(vc.get("stability") if vc.get("stability") is not None else 0.5)
    similarity = float(vc.get("similarity_boost") if vc.get("similarity_boost") is not None else 0.75)
    model_id = str(vc.get("model_id") or settings.get("elevenlabs_model_id") or "eleven_multilingual_v2")
    burn_subs = bool(vc.get("burn_subtitles", True)) if not args.no_subtitles else False
    bgm_vol = float(vc.get("bgm_volume") if vc.get("bgm_volume") is not None else 0.16)

    tts_res = synthesize_speech(
        text=script,
        output_dir=work_dir,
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

    base_video: Path | None = None
    if args.base_video and Path(args.base_video).exists():
        base_video = Path(args.base_video)
    else:
        rr_prev = work_dir / "render_result.json"
        if rr_prev.exists():
            try:
                prev_data = json.loads(rr_prev.read_text(encoding="utf-8-sig"))
                prev_parts = prev_data.get("parts") or []
                if prev_parts and Path(prev_parts[0].get("file_path") or "").exists():
                    base_video = Path(prev_parts[0]["file_path"])
            except Exception:
                pass
    if base_video is None:
        imgs = [p for p in (meta.get("image_paths") or []) if Path(p).exists()]
        if not imgs:
            raise SystemExit("No --base-video and no reference images found to build Ken Burns visuals.")
        base_video = build_kenburns_video_from_images(
            image_paths=imgs,
            target_duration=tts_res.duration,
            out_mp4=work_dir / "kenburns_base.mp4",
            width=1080,
            height=1920,
            fps=int(args.fps or 30),
            log_cb=lambda m: print(m, file=sys.stderr),
        )

    dubbed_mp4 = work_dir / "dubbed_master.mp4"
    dub_video_with_voiceover(
        base_video_path=base_video,
        voice_audio_path=tts_res.audio_path,
        out_mp4=dubbed_mp4,
        srt_path=tts_res.srt_path,
        burn_subtitles=burn_subs,
        bgm_volume=bgm_vol,
        width=1080,
        height=1920,
        fps=int(args.fps or 30),
        log_cb=lambda m: print(m, file=sys.stderr),
    )

    cta_pool = settings.get("cta_pool_vi") if lang == "vi" else settings.get("cta_pool")
    outro_title = (args.winner or vc.get("outro_text") or "").strip() or None
    res = process_raw_video_dropin(
        raw_video_path=dubbed_mp4,
        output_dir=work_dir,
        max_part_sec=int(meta.get("max_part_sec", 45)),
        winner_name=outro_title,
        width=1080,
        height=1920,
        fps=int(args.fps or 30),
        cta_pool=cta_pool,
        language=lang,
        log_cb=lambda m: print(m, file=sys.stderr),
    )
    if not res.ok or not res.parts:
        print(json.dumps({"ok": False, "error": res.error}, indent=2, ensure_ascii=False))
        sys.exit(1)

    out = {
        "ok": True,
        "engine": f"voiceover:{tts_res.provider}",
        "job_id": args.job_id,
        "language": lang,
        "tts_provider": tts_res.provider,
        "voice_id": tts_res.voice_id,
        "voice_duration": tts_res.duration,
        "winner": outro_title or ("Giọng Việt" if lang == "vi" else "EN Voice"),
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
    One-shot Cloud Automation check: registers/heartbeats this scheduled Cloud Engine
    (Antigravity / Codex / Claude Code / Custom Cron) on Web App and claims 1 pending trigger.
    """
    base_url = _get_base_url(args.url)
    with _build_client(base_url, args.token, args.username, args.password) as client:
        r = client.post(
            "/api/worker/cloud-dispatch/claim",
            json={
                "worker_id": args.worker_id,
                "name": getattr(args, "name", None) or args.worker_id,
                "provider": getattr(args, "provider", None) or os.getenv("WORKER_PROVIDER", "antigravity_cloud"),
                "render_backend": getattr(args, "render_backend", None) or os.getenv("RENDER_BACKEND", "auto"),
            },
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


def _normalize_memory_status(entry: dict[str, Any]) -> str:
    raw_status = str(entry.get("status") or "").strip().upper()
    if raw_status in ("APPLIED", "PASS", "PASSED", "OK", "FOLLOWED", "TRUE"):
        return "APPLIED"
    if raw_status in ("NOT_APPLICABLE", "N/A", "NA", "SKIP", "SKIPPED", "UNRELATED"):
        return "NOT_APPLICABLE"
    if raw_status in ("VIOLATED", "FAIL", "FAILED", "FALSE", "NOT_FOLLOWED"):
        return "VIOLATED"
    if "followed" in entry:
        return "APPLIED" if bool(entry.get("followed")) else "VIOLATED"
    return "MISSING"


def evaluate_memory_audit(
    active_rules: list[dict[str, Any]],
    qa_report: dict[str, Any],
) -> dict[str, Any]:
    """
    Deterministically audit qa_report['memory_checks'] against EVERY active Memory rule
    downloaded with the job. Prevents a Cloud Agent from skipping or violating active rules.
    """
    raw_checks = qa_report.get("memory_checks")
    if not isinstance(raw_checks, list):
        existing_audit = qa_report.get("memory_audit")
        if isinstance(existing_audit, dict) and isinstance(existing_audit.get("items"), list):
            raw_checks = existing_audit["items"]
        else:
            raw_checks = []

    by_id: dict[str, dict[str, Any]] = {}
    for item in raw_checks:
        if isinstance(item, dict):
            rid = str(item.get("id") or item.get("rule_id") or "").strip()
            if rid:
                by_id[rid] = item

    items: list[dict[str, Any]] = []
    missing_ids: list[str] = []
    violated_ids: list[str] = []
    missing_reason_ids: list[str] = []
    applied_count = 0
    na_count = 0

    for rule in active_rules:
        rid = str(rule.get("id") or "").strip()
        if not rid:
            continue
        chk = by_id.get(rid)
        if not chk:
            status = "MISSING"
            note = ""
            missing_ids.append(rid)
        else:
            status = _normalize_memory_status(chk)
            note = str(chk.get("note") or chk.get("reason") or "").strip()
            if status == "APPLIED":
                applied_count += 1
            elif status == "NOT_APPLICABLE":
                if len(note) < 4:
                    status = "MISSING_REASON"
                    missing_reason_ids.append(rid)
                else:
                    na_count += 1
            elif status == "VIOLATED":
                violated_ids.append(rid)
            else:
                status = "MISSING"
                missing_ids.append(rid)

        items.append({
            "id": rid,
            "topic": str(rule.get("topic") or "GENERAL").upper(),
            "rule_text": str(rule.get("rule_text") or ""),
            "status": status,
            "note": note,
        })

    total_active = len(items)
    checked_count = total_active - len(missing_ids)
    all_passed = (
        len(missing_ids) == 0
        and len(violated_ids) == 0
        and len(missing_reason_ids) == 0
    )
    return {
        "total_active": total_active,
        "checked": checked_count,
        "applied": applied_count,
        "not_applicable": na_count,
        "violated": len(violated_ids),
        "missing": len(missing_ids),
        "missing_reason": len(missing_reason_ids),
        "missing_ids": missing_ids,
        "violated_ids": violated_ids,
        "missing_reason_ids": missing_reason_ids,
        "all_passed": all_passed,
        "items": items,
    }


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
    rules = qa_report.setdefault("rules", {})
    hard_fails: list[str] = list(qa_report.get("hard_fails") or [])
    meta_path = work_dir / "job_meta.json"
    min_req = 30
    video_type = "silent_game"
    active_memory_rules: list[dict[str, Any]] = []
    if meta_path.exists():
        try:
            meta_obj = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            video_type = str(meta_obj.get("video_type") or "silent_game")
            min_req = 6 if video_type == "voiceover" else int((meta_obj.get("settings") or {}).get("min_part_seconds", 30))
            active_memory_rules = list((meta_obj.get("memory") or {}).get("rules") or [])
        except Exception:
            min_req = 30
            active_memory_rules = []

    mem_audit = evaluate_memory_audit(active_memory_rules, qa_report)
    qa_report["memory_audit"] = mem_audit
    rules["memory_ok"] = mem_audit["all_passed"]

    memory_gate_failed = bool(mem_audit["total_active"] > 0 and not mem_audit["all_passed"])
    if memory_gate_failed:
        if mem_audit["missing_ids"]:
            hard_fails.append(
                f"MEMORY_MISSING: Thiếu đối chiếu {len(mem_audit['missing_ids'])} quy tắc Memory đang bật ({', '.join(mem_audit['missing_ids'])})"
            )
        if mem_audit["violated_ids"]:
            hard_fails.append(
                f"MEMORY_VIOLATED: Vi phạm {len(mem_audit['violated_ids'])} quy tắc Memory đang bật ({', '.join(mem_audit['violated_ids'])})"
            )
        if mem_audit["missing_reason_ids"]:
            hard_fails.append(
                f"MEMORY_NA_NO_REASON: Ghi NOT_APPLICABLE nhưng thiếu lý do ({', '.join(mem_audit['missing_reason_ids'])})"
            )
        qa_report["hard_fails"] = hard_fails

        if not getattr(args, "allow_memory_fail", False):
            failed_items = [
                it for it in mem_audit["items"]
                if it["status"] in ("MISSING", "VIOLATED", "MISSING_REASON")
            ]
            print(json.dumps({
                "ok": False,
                "blocked": True,
                "reason": "HARD_MEMORY_GATE_FAILED",
                "message": (
                    "Blocked push: every active Memory rule in job_meta.json must be audited in review.json "
                    "under `memory_checks` with status APPLIED (or NOT_APPLICABLE with a clear note). "
                    "Fix violated rules & re-render, or complete missing memory_checks before pushing."
                ),
                "memory_audit": {
                    "total_active": mem_audit["total_active"],
                    "applied": mem_audit["applied"],
                    "not_applicable": mem_audit["not_applicable"],
                    "violated": mem_audit["violated"],
                    "missing": mem_audit["missing"],
                    "missing_reason": mem_audit["missing_reason"],
                },
                "failed_rules": failed_items,
            }, indent=2, ensure_ascii=False))
            sys.exit(2)

    # Hard Reference Fidelity + Minimum Duration + Non-Vacuous QA + Active Memory Gate!
    # Prevents vacuously true passes (empty parts, missing winner, empty scores dict, skipped memory rules)
    ref_ok = True
    if not parts_payload:
        ref_ok = False
    if video_type != "voiceover" and not (rr.get("winner") or "").strip():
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
    if memory_gate_failed:
        ref_ok = False
    qa_passed = bool(
        ref_ok
        and qa_score >= 80
        and not hard_fails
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
    p_cc.add_argument("--provider", default=os.getenv("WORKER_PROVIDER", "antigravity_cloud"))
    p_cc.add_argument("--render-backend", default=os.getenv("RENDER_BACKEND", "auto"))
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

    p_ext = sub.add_parser("render-external", help="Generate video via external API (Veo 3 / Muse AI / Kling / Webhook) and run post-processing harness")
    p_ext.add_argument("job_id")
    p_ext.add_argument("--provider", default=None, help="veo_api | muse_api | kling_api | custom_webhook")
    p_ext.add_argument("--endpoint-url", default=None)
    p_ext.add_argument("--model", default=None)
    p_ext.add_argument("--prompt", default=None, help="English prompt for external video generator")
    p_ext.add_argument("--prompt-file", default=None, help="Path to file containing English prompt")
    p_ext.add_argument("--winner", default=None, help="Optional winner name for final overlay card")
    p_ext.add_argument("--raw-mp4", default=None, help="Use an already-downloaded raw MP4 instead of calling API")
    p_ext.add_argument("--fps", type=int, default=30)
    p_ext.set_defaults(func=cmd_render_external)

    p_vd = sub.add_parser("voice-dub", help="Synthesize VI/EN voiceover (ElevenLabs or Local TTS), dub video, burn subtitles & post-process")
    p_vd.add_argument("job_id")
    p_vd.add_argument("--base-video", default=None, help="Optional base MP4 path (defaults to prior render or Ken Burns from ref images)")
    p_vd.add_argument("--language", default=None, help="vi | en")
    p_vd.add_argument("--tts-provider", default=None, help="elevenlabs | edge_tts | local_http | local_offline")
    p_vd.add_argument("--voice-id", default=None)
    p_vd.add_argument("--script", default=None)
    p_vd.add_argument("--script-file", default=None)
    p_vd.add_argument("--winner", default=None, help="Optional outro title card text")
    p_vd.add_argument("--no-subtitles", action="store_true")
    p_vd.add_argument("--fps", type=int, default=30)
    p_vd.set_defaults(func=cmd_voice_dub)

    p_push = sub.add_parser("push")
    p_push.add_argument("job_id")
    p_push.add_argument("--qa-file", required=True)
    p_push.add_argument("--gdrive-folder-url", default="")
    p_push.add_argument("--gdrive-parts-json", default="[]")
    p_push.add_argument("--gdrive-parts-file", default=None)
    p_push.add_argument("--allow-memory-fail", action="store_true", help="Allow pushing QA_FAILED even if Memory gate failed")
    p_push.set_defaults(func=cmd_push)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
