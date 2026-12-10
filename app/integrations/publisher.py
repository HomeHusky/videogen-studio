from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from app.video_sdk.rules import VIETNAMESE_CHAR_RE

YOUTUBE_UPLOAD_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def _ascii_clean(text: str, fallback: str = "Satisfying Physics Battle") -> str:
    clean = re.sub(VIETNAMESE_CHAR_RE, "", text or "").strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean if len(clean) >= 3 else fallback


def build_english_metadata(
    job_title: str,
    winner: str | None,
    part_index: int,
    total_parts: int,
    cta_text: str | None,
) -> tuple[str, str]:
    base = _ascii_clean(job_title)
    if total_parts > 1:
        title = f"{base} (Part {part_index}/{total_parts}) #Shorts"
        if part_index < total_parts:
            cta = cta_text or f"Part {part_index + 1} in bio!"
            caption = (
                f"Who do you think wins this round? {cta}\n\n"
                f"Part {part_index} of {total_parts} — follow & check bio for the next part!\n"
                f"#shorts #satisfying #simulation #physics #battle"
            )
        else:
            caption = (
                f"FINAL PART ({part_index}/{total_parts}) — Did your pick win?!\n"
                f"Comment who you rooted for!\n"
                f"#shorts #satisfying #simulation #physics #battle"
            )
    else:
        title = f"{base} — Who Wins? #Shorts"
        caption = (
            f"Wait until the final second! Comment who you picked!\n"
            f"#shorts #satisfying #simulation #physics #battle"
        )
    return title[:95], caption


def _publish_youtube_shorts(
    mp4_path: Path, title: str, caption: str, settings: dict[str, Any]
) -> str:
    token_path = Path(settings.get("youtube_token_path") or "")
    if not token_path.exists():
        raise RuntimeError(
            f"YouTube OAuth token missing ({token_path}). Configure YouTube OAuth or Webhook in Settings."
        )
    creds = Credentials.from_authorized_user_file(str(token_path), YOUTUBE_UPLOAD_SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_path.write_text(creds.to_json(), encoding="utf-8")

    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {
        "snippet": {
            "title": title,
            "description": caption,
            "tags": ["shorts", "satisfying", "simulation", "physics"],
            "categoryId": "20",  # Gaming
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(mp4_path), mimetype="video/mp4", chunksize=-1, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = req.execute()
    vid = resp.get("id", "")
    return f"https://youtube.com/shorts/{vid}"


def _publish_tiktok_inbox(
    mp4_path: Path, title: str, caption: str, settings: dict[str, Any]
) -> str:
    token = (settings.get("tiktok_access_token") or "").strip()
    if not token:
        raise RuntimeError(
            "TikTok access token chưa được cấu hình. Nhập TIKTOK_ACCESS_TOKEN hoặc dùng Publish Webhook (Postiz/n8n) trong Settings."
        )
    file_size = mp4_path.stat().st_size
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=UTF-8",
    }
    init_payload = {
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": file_size,
            "chunk_size": file_size,
            "total_chunk_count": 1,
        }
    }
    with httpx.Client(timeout=120.0) as client:
        r1 = client.post(
            "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/",
            headers=headers,
            json=init_payload,
        )
        r1.raise_for_status()
        data = r1.json().get("data") or {}
        upload_url = data.get("upload_url")
        publish_id = data.get("publish_id", "")
        if not upload_url:
            raise RuntimeError(f"TikTok init did not return upload_url: {r1.text[:300]}")

        video_bytes = mp4_path.read_bytes()
        r2 = client.put(
            upload_url,
            content=video_bytes,
            headers={
                "Content-Type": "video/mp4",
                "Content-Range": f"bytes 0-{file_size - 1}/{file_size}",
            },
        )
        r2.raise_for_status()
    return f"tiktok://inbox/{publish_id}"


def _publish_instagram_reels(
    gdrive_file_id: str | None, caption: str, settings: dict[str, Any]
) -> str:
    token = (settings.get("meta_access_token") or "").strip()
    ig_user = (settings.get("meta_ig_user_id") or "").strip()
    if not token or not ig_user:
        raise RuntimeError(
            "Meta/Instagram credentials chưa đủ (META_ACCESS_TOKEN + META_IG_USER_ID)."
        )
    if not gdrive_file_id:
        raise RuntimeError(
            "Instagram Graph API cần public video_url (hãy bật Google Drive upload hoặc dùng Publish Webhook)."
        )
    video_url = f"https://drive.google.com/uc?export=download&id={gdrive_file_id}"
    with httpx.Client(timeout=60.0) as client:
        r1 = client.post(
            f"https://graph.facebook.com/v21.0/{ig_user}/media",
            params={
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "access_token": token,
            },
        )
        r1.raise_for_status()
        creation_id = r1.json().get("id")
        r2 = client.post(
            f"https://graph.facebook.com/v21.0/{ig_user}/media_publish",
            params={"creation_id": creation_id, "access_token": token},
        )
        r2.raise_for_status()
        media_id = r2.json().get("id", creation_id)
    return f"https://www.instagram.com/reel/{media_id}/"


def _publish_via_webhook(
    platform: str,
    mp4_path: Path,
    title: str,
    caption: str,
    gdrive_web_link: str | None,
    settings: dict[str, Any],
) -> str:
    url = (settings.get("publish_webhook_url") or "").strip()
    if not url:
        raise RuntimeError("PUBLISH_WEBHOOK_URL chưa được cấu hình.")
    payload = {
        "platform": platform,
        "title": title,
        "caption": caption,
        "local_file_path": str(mp4_path),
        "gdrive_web_link": gdrive_web_link,
    }
    with httpx.Client(timeout=45.0) as client:
        r = client.post(url, json=payload)
        r.raise_for_status()
        try:
            body = r.json()
            return str(body.get("url") or body.get("id") or f"webhook://{platform}/ok")
        except Exception:
            return f"webhook://{platform}/ok"


def publish_task_now(task: dict[str, Any], settings: dict[str, Any]) -> str:
    platform = task["platform"]
    mp4_path = Path(task["file_path"])
    if not mp4_path.exists():
        raise FileNotFoundError(f"Video file missing: {mp4_path}")

    # Prefer unified webhook if explicitly configured and platform-specific token is absent
    webhook_url = (settings.get("publish_webhook_url") or "").strip()

    if platform == "youtube_shorts":
        token_path = Path(settings.get("youtube_token_path") or "")
        if not token_path.exists() and webhook_url:
            return _publish_via_webhook(
                platform, mp4_path, task["title"], task["caption"], task.get("gdrive_web_link"), settings
            )
        return _publish_youtube_shorts(mp4_path, task["title"], task["caption"], settings)

    if platform == "tiktok":
        if not (settings.get("tiktok_access_token") or "").strip() and webhook_url:
            return _publish_via_webhook(
                platform, mp4_path, task["title"], task["caption"], task.get("gdrive_web_link"), settings
            )
        return _publish_tiktok_inbox(mp4_path, task["title"], task["caption"], settings)

    if platform == "instagram_reels":
        if not (settings.get("meta_access_token") or "").strip() and webhook_url:
            return _publish_via_webhook(
                platform, mp4_path, task["title"], task["caption"], task.get("gdrive_web_link"), settings
            )
        return _publish_instagram_reels(task.get("gdrive_file_id"), task["caption"], settings)

    if platform == "webhook":
        return _publish_via_webhook(
            platform, mp4_path, task["title"], task["caption"], task.get("gdrive_web_link"), settings
        )

    raise RuntimeError(f"Unsupported platform: {platform}")
