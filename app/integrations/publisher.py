from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from app import db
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
    language: str = "en",
    video_type: str = "silent_game",
) -> tuple[str, str]:
    is_vi = str(language or "en").lower().startswith("vi")
    is_vo = str(video_type or "silent_game").lower() == "voiceover"

    if is_vi:
        base_vi = re.sub(r"\s+", " ", (job_title or "Video ngắn")).strip() or "Video ngắn"
        if total_parts > 1:
            title = f"{base_vi} (Phần {part_index}/{total_parts}) #Shorts"
            if part_index < total_parts:
                cta = cta_text or f"Xem Phần {part_index + 1} ở bio nhé!"
                caption = (
                    f"{base_vi} — {cta}\n\n"
                    f"Phần {part_index}/{total_parts} — Follow kênh & xem tiếp trong bio!\n"
                    f"#shorts #reels #tiktok #vietnam #xuhuong"
                )
            else:
                caption = (
                    f"{base_vi} — PHẦN CUỐI ({part_index}/{total_parts})!\n"
                    f"Bạn thấy sao? Bình luận ý kiến bên dưới nhé!\n"
                    f"#shorts #reels #tiktok #vietnam #xuhuong"
                )
        else:
            title = f"{base_vi} #Shorts"
            caption = (
                f"{base_vi}\n"
                f"Xem đến cuối và bình luận cảm nhận của bạn nhé!\n"
                f"#shorts #reels #tiktok #vietnam #xuhuong"
            )
        return title[:95], caption

    base = _ascii_clean(job_title)
    if is_vo:
        if total_parts > 1:
            title = f"{base} (Part {part_index}/{total_parts}) #Shorts"
            if part_index < total_parts:
                cta = cta_text or f"Part {part_index + 1} in bio!"
                caption = (
                    f"{base} — {cta}\n\n"
                    f"Part {part_index} of {total_parts} — follow & check bio for the next part!\n"
                    f"#shorts #storytime #facts #voiceover #reels"
                )
            else:
                caption = (
                    f"FINAL PART ({part_index}/{total_parts}) — {base}\n"
                    f"What do you think? Drop a comment below!\n"
                    f"#shorts #storytime #facts #voiceover #reels"
                )
        else:
            title = f"{base} #Shorts"
            caption = (
                f"{base} — Watch until the end!\n"
                f"#shorts #storytime #facts #voiceover #reels"
            )
        return title[:95], caption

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


def _publish_youtube_shorts(mp4_path: Path, title: str, caption: str, token_path_str: str) -> str:
    token_path = Path(token_path_str or "")
    if not token_path.exists():
        raise RuntimeError(
            f"YouTube OAuth token missing ({token_path}). Configure YouTube OAuth or Webhook/Postiz in Settings."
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
            "categoryId": "20",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(mp4_path), mimetype="video/mp4", chunksize=-1, resumable=True)
    resp = yt.videos().insert(part="snippet,status", body=body, media_body=media).execute()
    return f"https://youtube.com/shorts/{resp.get('id', '')}"


def _publish_tiktok_inbox(mp4_path: Path, access_token: str) -> str:
    token = (access_token or "").strip()
    if not token:
        raise RuntimeError("TikTok access token chưa được cấu hình cho kênh này.")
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

        r2 = client.put(
            upload_url,
            content=mp4_path.read_bytes(),
            headers={
                "Content-Type": "video/mp4",
                "Content-Range": f"bytes 0-{file_size - 1}/{file_size}",
            },
        )
        r2.raise_for_status()
    return f"tiktok://inbox/{publish_id}"


def _publish_instagram_reels(gdrive_file_id: str | None, caption: str, access_token: str, ig_user_id: str) -> str:
    token = (access_token or "").strip()
    ig_user = (ig_user_id or "").strip()
    if not token or not ig_user:
        raise RuntimeError("Meta/Instagram credentials chưa đủ (access_token + ig_user_id).")
    if not gdrive_file_id:
        raise RuntimeError("Instagram Graph API cần video URL công khai hoặc dùng Publish Webhook.")
    video_url = f"https://drive.google.com/uc?export=download&id={gdrive_file_id}"
    with httpx.Client(timeout=60.0) as client:
        r1 = client.post(
            f"https://graph.facebook.com/v21.0/{ig_user}/media",
            params={"media_type": "REELS", "video_url": video_url, "caption": caption, "access_token": token},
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
    account_name: str | None,
    profile_id: str | None,
    mp4_path: Path | None,
    title: str,
    caption: str,
    gdrive_web_link: str | None,
    webhook_url: str,
) -> str:
    url = (webhook_url or "").strip()
    if not url:
        raise RuntimeError("PUBLISH_WEBHOOK_URL chưa được cấu hình.")
    payload = {
        "platform": platform,
        "account_name": account_name or "",
        "profile_id": profile_id or "",
        "title": title,
        "caption": caption,
        "local_file_path": str(mp4_path) if mp4_path else "",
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
    """
    Publish a scheduled part using per-channel `social_accounts` credentials when present,
    falling back to global settings. Supports unlimited TikTok, YouTube Shorts, IG Reels, and Webhook/Postiz accounts.
    """
    platform = task["platform"]
    mp4_path = Path(task["file_path"]) if task.get("file_path") else None
    has_local = bool(mp4_path and mp4_path.exists())

    acc = db.get_social_account(task["account_id"]) if task.get("account_id") else None
    creds = (acc.get("credentials") or {}) if acc else {}
    acc_name = (acc.get("name") if acc else None) or task.get("account_name") or ""

    webhook_url = (creds.get("webhook_url") or settings.get("publish_webhook_url") or "").strip()
    profile_id = (creds.get("profile_id") or "").strip()

    if platform == "webhook" or (webhook_url and profile_id):
        return _publish_via_webhook(
            platform, acc_name, profile_id, mp4_path if has_local else None,
            task["title"], task["caption"], task.get("gdrive_web_link"), webhook_url,
        )

    if platform == "youtube_shorts":
        yt_tok = creds.get("youtube_token_path") or settings.get("youtube_token_path") or ""
        if (not yt_tok or not Path(yt_tok).exists()) and webhook_url:
            return _publish_via_webhook(
                platform, acc_name, profile_id, mp4_path if has_local else None,
                task["title"], task["caption"], task.get("gdrive_web_link"), webhook_url,
            )
        if not has_local or mp4_path is None:
            raise FileNotFoundError("Cần file .mp4 cục bộ hoặc cấu hình Publish Webhook để đăng YouTube từ Render.")
        return _publish_youtube_shorts(mp4_path, task["title"], task["caption"], yt_tok)

    if platform == "tiktok":
        tt_tok = (creds.get("access_token") or settings.get("tiktok_access_token") or "").strip()
        if not tt_tok and webhook_url:
            return _publish_via_webhook(
                platform, acc_name, profile_id, mp4_path if has_local else None,
                task["title"], task["caption"], task.get("gdrive_web_link"), webhook_url,
            )
        if not has_local or mp4_path is None:
            raise FileNotFoundError("Cần file .mp4 cục bộ hoặc cấu hình Publish Webhook để đăng TikTok từ Render.")
        return _publish_tiktok_inbox(mp4_path, tt_tok)

    if platform == "instagram_reels":
        meta_tok = (creds.get("access_token") or settings.get("meta_access_token") or "").strip()
        ig_uid = (creds.get("ig_user_id") or settings.get("meta_ig_user_id") or "").strip()
        if (not meta_tok or not ig_uid) and webhook_url:
            return _publish_via_webhook(
                platform, acc_name, profile_id, mp4_path if has_local else None,
                task["title"], task["caption"], task.get("gdrive_web_link"), webhook_url,
            )
        return _publish_instagram_reels(task.get("gdrive_file_id"), task["caption"], meta_tok, ig_uid)

    raise RuntimeError(f"Unsupported platform: {platform}")
