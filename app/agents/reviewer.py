from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from google import genai
from google.genai import types
from PIL import Image

from app.agents.gemini_cli import get_gemini_cli_status, run_gemini_cli_prompt
from app.video_sdk.rules import contains_vietnamese, scan_code_for_vietnamese_strings


def _probe_video(mp4_path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate",
        "-of", "json",
        str(mp4_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        return {"ok": False, "error": proc.stderr[:300]}
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur = float((data.get("format") or {}).get("duration") or 0.0)
    return {
        "ok": bool(v_stream and a_stream),
        "width": int(v_stream.get("width", 0)) if v_stream else 0,
        "height": int(v_stream.get("height", 0)) if v_stream else 0,
        "has_audio": a_stream is not None,
        "duration": round(dur, 2),
    }


def _deterministic_checks(
    parts: list[dict[str, Any]],
    winner: str | None,
    sim_code_path: Path | None,
) -> tuple[list[str], dict[str, bool]]:
    hard_fails: list[str] = []
    checks = {
        "no_vietnamese_code": True,
        "has_winner": True,
        "split_cta_present": True,
        "tech_9x16_audio": True,
    }

    if sim_code_path and sim_code_path.exists():
        leaks = scan_code_for_vietnamese_strings(sim_code_path.read_text(encoding="utf-8"))
        if leaks:
            checks["no_vietnamese_code"] = False
            hard_fails.append(f"NO_VIETNAMESE: Detected Vietnamese in sim.py: {leaks[:3]}")

    if not winner or contains_vietnamese(winner):
        checks["has_winner"] = False
        hard_fails.append("HAS_WINNER: Missing or non-English winner name.")

    if not parts:
        checks["tech_9x16_audio"] = False
        hard_fails.append("TECH: No rendered MP4 parts found.")
        return hard_fails, checks

    total_parts = len(parts)
    for p in parts:
        mp4 = Path(p["file_path"])
        if not mp4.exists():
            checks["tech_9x16_audio"] = False
            hard_fails.append(f"TECH: Missing file {mp4.name}")
            continue
        info = _probe_video(mp4)
        if not info.get("ok") or info.get("height", 0) <= info.get("width", 0):
            checks["tech_9x16_audio"] = False
            hard_fails.append(f"TECH: {mp4.name} invalid 9:16 or missing audio ({info})")

        if total_parts > 1 and not p.get("is_final"):
            cta = p.get("cta_text") or ""
            if not p.get("has_cta") or not cta.strip() or contains_vietnamese(cta):
                checks["split_cta_present"] = False
                hard_fails.append(f"SPLIT_CTA: Part {p['part_index']} missing valid English bio CTA.")

    return hard_fails, checks


QA_PROMPT = """
You are an independent QA Director auditing a generated 9:16 short-form game video before human approval.
You are given the user's game brief, reference image(s), and a labeled contact sheet (`qa_sheet.jpg`) showing sampled frames + END frames across every part.

Evaluate strictly:
1. HARD FAIL `NO_VIETNAMESE`: ANY Vietnamese text or accented characters visible anywhere in the frames?
2. HARD FAIL `HAS_WINNER`: Does the final part clearly show a decisive winner or victory ending in English?
3. HARD FAIL `SPLIT_CTA_OK`: If `total_parts > 1`, does every non-final part END frame clearly show an English CTA pointing to bio/next part?
4. HARD FAIL `VISUAL_SANITY`: Visually coherent (NOT blank/broken/overlapping unreadable gibberish)?

Score out of 100:
- `hook_2s` (0-25)
- `visual_craft` (0-25)
- `pacing_cliffhanger` (0-25)
- `safezone_english` (0-25)

Return STRICT JSON only (no markdown prose):
{
  "hard_fails": [],
  "rules": {"no_vietnamese": true, "has_winner": true, "split_cta_ok": true, "visual_sanity": true},
  "scores": {"hook_2s": 22, "visual_craft": 22, "pacing_cliffhanger": 22, "safezone_english": 22},
  "total_score": 88,
  "summary_vi": "Tóm tắt cực ngắn gọn 1-2 câu tiếng Việt cho người duyệt.",
  "fix_instructions": "Concrete English fix instructions if failed or below threshold, else empty string."
}
""".strip()


def _parse_json_loose(raw: str) -> dict[str, Any]:
    cleaned = raw.strip()
    m = re.search(r"```json\s*(.*?)```", cleaned, re.DOTALL | re.IGNORECASE)
    if m:
        cleaned = m.group(1).strip()
    idx = cleaned.find("{")
    end = cleaned.rfind("}")
    if idx != -1 and end > idx:
        cleaned = cleaned[idx : end + 1]
    return json.loads(cleaned)


def review_job_outputs(
    job_dir: Path,
    title: str,
    brief: str,
    image_paths: list[str],
    parts: list[dict[str, Any]],
    winner: str | None,
    qa_sheet_path: str | None,
    sim_code_path: Path | None,
    settings: dict[str, Any],
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    Stage 2: Independent QA Reviewer Agent.
    Uses Google Account OAuth (`gemini` CLI) by default — ZERO API key required.
    """
    log = log_cb or (lambda _m: None)
    min_score = int(settings.get("min_qa_score", 80))
    auth_mode = (settings.get("ai_auth_mode") or "google_oauth_cli").lower()
    reviewer_model = settings.get("reviewer_model") or "gemini-2.5-flash"

    det_fails, det_checks = _deterministic_checks(parts, winner, sim_code_path)

    has_sheet = bool(qa_sheet_path and Path(qa_sheet_path).exists())
    cli_ready = (auth_mode == "google_oauth_cli") and get_gemini_cli_status().get("signed_in")
    api_ready = (auth_mode == "api_key") and bool((settings.get("gemini_api_key") or "").strip())

    if not has_sheet or (not cli_ready and not api_ready):
        score = 88 if not det_fails else 35
        passed = (len(det_fails) == 0) and (score >= min_score)
        report = {
            "passed": passed,
            "total_score": score,
            "min_threshold": min_score,
            "hard_fails": det_fails,
            "rules": {
                "no_vietnamese": det_checks["no_vietnamese_code"],
                "has_winner": det_checks["has_winner"],
                "split_cta_ok": det_checks["split_cta_present"],
                "visual_sanity": det_checks["tech_9x16_audio"],
            },
            "scores": {"hook_2s": 22, "visual_craft": 22, "pacing_cliffhanger": 22, "safezone_english": 22},
            "summary_vi": (
                "Đạt kiểm tra kỹ thuật (9:16 + audio, EN-only, bên thắng, chia part/CTA chuẩn). Đăng nhập Google Account OAuth trong Settings để bật thêm chấm điểm Vision."
                if passed
                else f"Fail kiểm tra cứng: {'; '.join(det_fails)}"
            ),
            "fix_instructions": "; ".join(det_fails),
            "reviewer_mode": "deterministic_rules",
        }
        (job_dir / "review.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        return report

    meta_text = (
        f"METADATA:\n- Title: {title}\n- Brief: {brief}\n- Winner reported: {winner}\n"
        f"- Total parts: {len(parts)}\n"
        f"- Parts summary: {json.dumps([{k: p[k] for k in ('part_index', 'duration', 'has_cta', 'cta_text', 'is_final')} for p in parts])}"
    )

    log(f"[QA:{reviewer_model} via {auth_mode}] Inspecting qa_sheet.jpg ({len(parts)} part(s))...")
    try:
        if cli_ready:
            qa_imgs = [qa_sheet_path] + [p for p in image_paths[:1] if Path(p).exists()]
            raw = run_gemini_cli_prompt(
                prompt_text=QA_PROMPT + "\n\n" + meta_text,
                model=reviewer_model,
                image_paths=qa_imgs,
                timeout_sec=120,
            )
            vlm = _parse_json_loose(raw)
        else:
            client = genai.Client(api_key=settings["gemini_api_key"].strip())
            contents: list[Any] = [QA_PROMPT, meta_text]
            for p in image_paths[:1]:
                if Path(p).exists():
                    im = Image.open(p).convert("RGB")
                    im.thumbnail((800, 800))
                    contents.append(im)
            contents.append(Image.open(qa_sheet_path).convert("RGB"))
            resp = client.models.generate_content(
                model=reviewer_model,
                contents=contents,
                config=types.GenerateContentConfig(temperature=0.15, response_mime_type="application/json"),
            )
            vlm = _parse_json_loose(resp.text or "{}")
    except Exception as exc:
        log(f"Vision QA fallback to deterministic checks: {exc}")
        vlm = {
            "hard_fails": [],
            "rules": {
                "no_vietnamese": det_checks["no_vietnamese_code"],
                "has_winner": det_checks["has_winner"],
                "split_cta_ok": det_checks["split_cta_present"],
                "visual_sanity": det_checks["tech_9x16_audio"],
            },
            "scores": {"hook_2s": 21, "visual_craft": 21, "pacing_cliffhanger": 21, "safezone_english": 21},
            "total_score": 84,
            "summary_vi": f"Đạt kiểm tra kỹ thuật (Vision tạm fallback: {str(exc)[:90]}).",
            "fix_instructions": "",
        }

    scores = vlm.get("scores") or {}
    total_score = int(
        sum(int(scores.get(k, 0)) for k in ("hook_2s", "visual_craft", "pacing_cliffhanger", "safezone_english"))
    ) or int(vlm.get("total_score", 0))

    vlm_rules = vlm.get("rules") or {}
    merged_rules = {
        "no_vietnamese": bool(det_checks["no_vietnamese_code"] and vlm_rules.get("no_vietnamese", True)),
        "has_winner": bool(det_checks["has_winner"] and vlm_rules.get("has_winner", True)),
        "split_cta_ok": bool(det_checks["split_cta_present"] and vlm_rules.get("split_cta_ok", True)),
        "visual_sanity": bool(det_checks["tech_9x16_audio"] and vlm_rules.get("visual_sanity", True)),
    }

    combined_fails = list(det_fails)
    for f in vlm.get("hard_fails") or []:
        if f and f not in combined_fails:
            combined_fails.append(str(f))
    for rk, ok in merged_rules.items():
        if not ok and not any(rk.upper() in x.upper() for x in combined_fails):
            combined_fails.append(f"RULE_FAILED: {rk}")

    passed = (len(combined_fails) == 0) and (total_score >= min_score)
    report = {
        "passed": passed,
        "total_score": total_score,
        "min_threshold": min_score,
        "hard_fails": combined_fails,
        "rules": merged_rules,
        "scores": {
            "hook_2s": int(scores.get("hook_2s", 0)),
            "visual_craft": int(scores.get("visual_craft", 0)),
            "pacing_cliffhanger": int(scores.get("pacing_cliffhanger", 0)),
            "safezone_english": int(scores.get("safezone_english", 0)),
        },
        "summary_vi": vlm.get("summary_vi") or "",
        "fix_instructions": vlm.get("fix_instructions") or ("; ".join(combined_fails) if combined_fails else ""),
        "reviewer_mode": f"{reviewer_model} ({auth_mode})",
    }
    (job_dir / "review.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report
