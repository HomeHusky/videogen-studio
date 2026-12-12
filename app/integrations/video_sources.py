from __future__ import annotations

import base64
import mimetypes
import os
import time
from pathlib import Path
from typing import Any, Callable

import httpx


def _encode_image_b64(img_path: str) -> tuple[str, str] | None:
    p = Path(img_path)
    if not p.exists() or not p.is_file():
        return None
    mime = mimetypes.guess_type(str(p))[0] or "image/png"
    return mime, base64.b64encode(p.read_bytes()).decode("ascii")


def _fetch_video_from_veo_api(
    source: dict[str, Any],
    title: str,
    prompt_en: str,
    image_paths: list[str],
    output_mp4: Path,
    log: Callable[[str], None],
) -> Path:
    """
    Generate vertical 9:16 video via Google Veo (Gemini Developer API `predictLongRunning`).
    Uses `source['auth_token']` or falls back to `GEMINI_API_KEY` environment variable.
    """
    api_key = (source.get("auth_token") or os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError(
            "Thiếu GEMINI_API_KEY (hoặc Token trong Nguồn render Veo). "
            "Lấy miễn phí/trả phí tại https://aistudio.google.com/apikey rồi dán vào Env hoặc Cài đặt."
        )

    model = (source.get("model_name") or os.getenv("VEO_MODEL") or "veo-3.0-generate-preview").strip()
    base = (source.get("endpoint_url") or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    if base.endswith(":predictLongRunning"):
        predict_url = base
        api_root = base.split("/models/")[0] if "/models/" in base else "https://generativelanguage.googleapis.com/v1beta"
    else:
        api_root = base
        predict_url = f"{api_root}/models/{model}:predictLongRunning"

    instance: dict[str, Any] = {"prompt": prompt_en}
    if image_paths:
        enc = _encode_image_b64(image_paths[0])
        if enc:
            mime, b64 = enc
            instance["image"] = {"bytesBase64Encoded": b64, "mimeType": mime}

    payload: dict[str, Any] = {
        "instances": [instance],
        "parameters": {
            "aspectRatio": "9:16",
            "personGeneration": "allow_adult",
        },
    }
    extra = source.get("extra") or {}
    if isinstance(extra, dict) and extra:
        payload["parameters"].update(extra)

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    log(f"[Veo:{model}] Submitting long-running video generation for '{title}'...")
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.post(predict_url, headers=headers, json=payload)
        resp.raise_for_status()
        op = resp.json()
        op_name = op.get("name")
        if not op_name:
            raise RuntimeError(f"Veo API did not return operation name: {str(op)[:300]}")

        poll_url = op_name if str(op_name).startswith("http") else f"{api_root}/{str(op_name).lstrip('/')}"
        deadline = time.monotonic() + 480.0
        result_op = op
        while not result_op.get("done"):
            if time.monotonic() > deadline:
                raise RuntimeError(f"Veo generation timed out after 8 minutes (op={op_name})")
            time.sleep(8.0)
            pr = client.get(poll_url, headers={"x-goog-api-key": api_key})
            pr.raise_for_status()
            result_op = pr.json()
            log(f"[Veo:{model}] Rendering video on Google Cloud...")

        if result_op.get("error"):
            raise RuntimeError(f"Veo API error: {str(result_op['error'])[:400]}")

        response_obj = result_op.get("response") or {}
        gvr = response_obj.get("generateVideoResponse") or {}
        samples = (
            gvr.get("generatedSamples")
            or response_obj.get("generatedSamples")
            or response_obj.get("videos")
            or []
        )
        video_uri = None
        for s in samples:
            if isinstance(s, dict):
                vid = s.get("video") if isinstance(s.get("video"), dict) else s
                video_uri = vid.get("uri") or vid.get("downloadUri") or vid.get("url")
                if video_uri:
                    break
                b64_vid = vid.get("bytesBase64Encoded")
                if b64_vid:
                    output_mp4.write_bytes(base64.b64decode(b64_vid))
                    log(f"[Veo:{model}] Saved generated MP4 ({output_mp4.stat().st_size // 1024} KB).")
                    return output_mp4

        if not video_uri:
            raise RuntimeError(f"Veo completed without video URI: {str(result_op)[:400]}")

        log(f"[Veo:{model}] Downloading generated MP4...")
        dl = client.get(str(video_uri), headers={"x-goog-api-key": api_key})
        dl.raise_for_status()
        output_mp4.write_bytes(dl.content)
        log(f"[Veo:{model}] Downloaded MP4 ({output_mp4.stat().st_size // 1024} KB).")
        return output_mp4


def fetch_video_from_external_source(
    source: dict[str, Any],
    title: str,
    prompt_en: str,
    image_paths: list[str],
    output_mp4: Path,
    log_cb: Callable[[str], None] | None = None,
) -> Path:
    """
    Pluggable external video generator adapter supporting:
      - `veo_api`: Google Veo 3 via Gemini Developer API (`predictLongRunning` + polling)
      - `muse_api` / `kling_api` / `custom_webhook`: REST/Webhook video APIs returning:
          * Direct binary `video/mp4`, OR
          * JSON with `video_url` / `download_url` / `url`, OR
          * Async job JSON with `status_url` / `poll_url` that resolves to `video_url`.
    Downloads raw `.mp4` to `output_mp4` so the post-processing pipeline handles
    9:16 normalization, auto-split, EN Bio CTA, QA sheet, and Google Drive upload identically!
    """
    log = log_cb or (lambda _m: None)
    kind = str(source.get("kind") or "muse_api").strip().lower()
    if kind == "veo_api":
        return _fetch_video_from_veo_api(source, title, prompt_en, image_paths, output_mp4, log)

    endpoint = (source.get("endpoint_url") or os.getenv("EXTERNAL_VIDEO_API_URL") or "").strip()
    if not endpoint:
        raise RuntimeError(
            f"Video source '{source.get('name') or kind}' chưa cấu hình endpoint_url "
            "(hoặc biến môi trường EXTERNAL_VIDEO_API_URL)."
        )

    headers: dict[str, str] = {"Accept": "application/json, video/mp4"}
    token = (source.get("auth_token") or os.getenv("EXTERNAL_VIDEO_API_KEY") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    ref_images_b64: list[dict[str, str]] = []
    for img_p in (image_paths or [])[:2]:
        enc = _encode_image_b64(img_p)
        if enc:
            mime, b64 = enc
            ref_images_b64.append({"mime_type": mime, "data_uri": f"data:{mime};base64,{b64}"})

    payload: dict[str, Any] = {
        "title": title,
        "prompt": prompt_en,
        "model": source.get("model_name") or "",
        "aspect_ratio": "9:16",
        "source_kind": kind,
    }
    if ref_images_b64:
        payload["reference_images"] = ref_images_b64
        payload["image_url"] = ref_images_b64[0]["data_uri"]
    extra = source.get("extra") or {}
    if isinstance(extra, dict):
        payload.update(extra)

    log(f"[Source:{source.get('name') or kind}] Requesting video generation from {endpoint}...")
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()

        if "video/" in ctype or "application/octet-stream" in ctype:
            output_mp4.write_bytes(resp.content)
            return output_mp4

        data = resp.json()

        def _extract_url(obj: Any) -> str | None:
            if not isinstance(obj, dict):
                return None
            return (
                obj.get("video_url")
                or obj.get("download_url")
                or obj.get("url")
                or ((obj.get("data") or {}).get("video_url") if isinstance(obj.get("data"), dict) else None)
                or ((obj.get("output") or {}).get("video_url") if isinstance(obj.get("output"), dict) else None)
            )

        video_url = _extract_url(data)
        poll_url = (
            data.get("status_url")
            or data.get("poll_url")
            or ((data.get("data") or {}).get("status_url") if isinstance(data.get("data"), dict) else None)
        )
        if not video_url and poll_url:
            deadline = time.monotonic() + 480.0
            while not video_url:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"External video source timed out polling {poll_url}")
                time.sleep(6.0)
                pr = client.get(str(poll_url), headers=headers)
                pr.raise_for_status()
                pdata = pr.json()
                st = str(pdata.get("status") or "").lower()
                if st in ("failed", "error", "canceled"):
                    raise RuntimeError(f"External video job failed: {str(pdata)[:300]}")
                video_url = _extract_url(pdata)

        if not video_url:
            raise RuntimeError(f"External video source did not return video_url: {str(data)[:300]}")

        log(f"[Source:{source.get('name') or kind}] Downloading generated MP4...")
        dl = client.get(str(video_url))
        dl.raise_for_status()
        output_mp4.write_bytes(dl.content)
        return output_mp4
