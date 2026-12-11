from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import httpx


def fetch_video_from_external_source(
    source: dict[str, Any],
    title: str,
    prompt_en: str,
    image_paths: list[str],
    output_mp4: Path,
    log_cb: Callable[[str], None] | None = None,
) -> Path:
    """
    Pluggable external video generator adapter (Muse AI API / Custom Video Gen Webhook).
    Sends the English prompt + metadata to `source['endpoint_url']`, expects either:
      - Direct binary `video/mp4` response, OR
      - JSON containing `{"video_url": "https://..."}` (or `url` / `download_url`),
    downloads the raw `.mp4` to `output_mp4`, and returns it so our Harness runs
    9:16 normalization, auto-split, EN Bio CTA, QA, and Google Drive upload identically!
    """
    log = log_cb or (lambda _m: None)
    endpoint = (source.get("endpoint_url") or "").strip()
    if not endpoint:
        raise RuntimeError(f"Video source '{source.get('name')}' chưa cấu hình endpoint_url.")

    headers: dict[str, str] = {"Accept": "application/json, video/mp4"}
    token = (source.get("auth_token") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    payload: dict[str, Any] = {
        "title": title,
        "prompt": prompt_en,
        "model": source.get("model_name") or "",
        "aspect_ratio": "9:16",
        "source_kind": source.get("kind") or "muse_api",
    }
    extra = source.get("extra") or {}
    if isinstance(extra, dict):
        payload.update(extra)

    log(f"[Source:{source.get('name')}] Requesting video generation from {endpoint}...")
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()

        if "video/" in ctype or "application/octet-stream" in ctype:
            output_mp4.write_bytes(resp.content)
            return output_mp4

        data = resp.json()
        video_url = (
            data.get("video_url")
            or data.get("download_url")
            or data.get("url")
            or ((data.get("data") or {}).get("video_url") if isinstance(data.get("data"), dict) else None)
        )
        if not video_url:
            raise RuntimeError(f"External video source did not return video_url: {str(data)[:300]}")

        log(f"[Source:{source.get('name')}] Downloading generated MP4...")
        dl = client.get(str(video_url))
        dl.raise_for_status()
        output_mp4.write_bytes(dl.content)
        return output_mp4
