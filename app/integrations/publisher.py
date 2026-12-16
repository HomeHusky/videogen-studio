from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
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
VN_TZ = timezone(timedelta(hours=7))
DEFAULT_GOLDEN_SLOTS = ["11:30", "18:00", "21:00"]


def parse_golden_slots(raw: Any) -> list[tuple[int, int]]:
    items: list[str] = []
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    elif isinstance(raw, str):
        items = [s.strip() for s in re.split(r"[,\s;]+", raw) if s.strip()]
    parsed: list[tuple[int, int]] = []
    for item in items:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", item)
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59 and (hh, mm) not in parsed:
            parsed.append((hh, mm))
    if not parsed:
        return [(11, 30), (18, 0), (21, 0)]
    return sorted(parsed)


def format_golden_slots(raw: Any) -> list[str]:
    return [f"{h:02d}:{m:02d}" for h, m in parse_golden_slots(raw)]


def slot_bucket_vn(iso_utc: str) -> str:
    try:
        dt = datetime.fromisoformat(str(iso_utc).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def next_golden_slot(
    account: dict[str, Any] | None,
    occupied_buckets: set[str],
    after_utc: datetime | None = None,
) -> str:
    creds = (account.get("credentials") or {}) if account else {}
    slots = parse_golden_slots(creds.get("golden_slots"))
    base_utc = after_utc or (datetime.now(timezone.utc) + timedelta(minutes=2))
    if base_utc.tzinfo is None:
        base_utc = base_utc.replace(tzinfo=timezone.utc)
    base_vn = base_utc.astimezone(VN_TZ)
    start_day = base_vn.date()
    for day_offset in range(0, 366):
        day = start_day + timedelta(days=day_offset)
        for hh, mm in slots:
            cand_vn = datetime(day.year, day.month, day.day, hh, mm, tzinfo=VN_TZ)
            if cand_vn < base_vn:
                continue
            key = cand_vn.strftime("%Y-%m-%d %H:%M")
            if key not in occupied_buckets:
                occupied_buckets.add(key)
                return cand_vn.astimezone(timezone.utc).isoformat()
    fallback = base_utc + timedelta(hours=3)
    return fallback.isoformat()


def normalize_hashtags(raw: str) -> str:
    tokens = [t.strip() for t in re.split(r"[\s,]+", raw or "") if t.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for t in tokens:
        tag = t if t.startswith("#") else "#" + t
        tag = re.sub(r"[^#\w]", "", tag, flags=re.UNICODE)
        if len(tag) > 1 and tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag)
    return " ".join(out)


def apply_hashtags_to_caption(caption: str, raw_tags: str, mode: str = "replace") -> str:
    tags = normalize_hashtags(raw_tags)
    lines = (caption or "").splitlines()
    body_lines: list[str] = []
    existing_tags: list[str] = []
    for ln in lines:
        stripped = ln.strip()
        if stripped and all(w.startswith("#") for w in stripped.split()):
            existing_tags.extend(stripped.split())
        else:
            body_lines.append(ln)
    body = "\n".join(body_lines).strip()
    if mode == "append":
        merged = normalize_hashtags(" ".join(existing_tags) + " " + tags)
    else:
        merged = tags
    if body and merged:
        return f"{body}\n{merged}"
    return body or merged


def build_channel_metadata(
    job_title: str,
    winner: str | None,
    part_index: int,
    total_parts: int,
    cta_text: str | None,
    language: str = "en",
    video_type: str = "silent_game",
    account: dict[str, Any] | None = None,
    creative: dict[str, Any] | None = None,
) -> tuple[str, str]:
    title, caption = build_english_metadata(
        job_title=job_title,
        winner=winner,
        part_index=part_index,
        total_parts=total_parts,
        cta_text=cta_text,
        language=language,
        video_type=video_type,
        creative=creative,
    )
    creds = (account.get("credentials") or {}) if account else {}
    tmpl = str(creds.get("default_caption_template") or "").strip()
    default_tags = str(creds.get("default_hashtags") or "").strip()
    if tmpl:
        caption = (
            tmpl.replace("{title}", (job_title or "").strip())
            .replace("{part}", str(part_index))
            .replace("{total}", str(total_parts))
            .replace("{winner}", (winner or "").strip())
        ).strip()
    if default_tags:
        caption = apply_hashtags_to_caption(caption, default_tags, mode="replace")
    return title, caption


def has_auto_publish_creds(task: dict[str, Any], settings: dict[str, Any]) -> bool:
    platform = task.get("platform") or ""
    acc = db.get_social_account(task["account_id"]) if task.get("account_id") else None
    creds = (acc.get("credentials") or {}) if acc else {}
    webhook_url = (creds.get("webhook_url") or settings.get("publish_webhook_url") or "").strip()
    profile_id = (creds.get("profile_id") or "").strip()
    if platform == "webhook":
        return bool(webhook_url)
    if webhook_url and profile_id:
        return True
    if platform == "youtube_shorts":
        yt_tok = creds.get("youtube_token_path") or settings.get("youtube_token_path") or ""
        return bool((yt_tok and Path(yt_tok).exists()) or webhook_url)
    if platform == "tiktok":
        tt_tok = (creds.get("access_token") or settings.get("tiktok_access_token") or "").strip()
        return bool(tt_tok or webhook_url)
    if platform == "instagram_reels":
        meta_tok = (creds.get("access_token") or settings.get("meta_access_token") or "").strip()
        ig_uid = (creds.get("ig_user_id") or settings.get("meta_ig_user_id") or "").strip()
        return bool((meta_tok and ig_uid) or webhook_url)
    return False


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
    creative: dict[str, Any] | None = None,
) -> tuple[str, str]:
    is_vi = str(language or "en").lower().startswith("vi")
    is_vo = str(video_type or "silent_game").lower() == "voiceover"
    creative_fmt = str((creative or {}).get("format") or "").strip().lower()
    is_non_versus_creative = bool(creative_fmt) and creative_fmt != "fictional_versus"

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
            comment_prompt = str((creative or {}).get("comment_prompt") or "").strip()
            body_line = comment_prompt if comment_prompt else "Xem đến cuối nhé!"
            caption = (
                f"{base_vi}\n"
                f"{body_line}\n"
                f"#shorts #reels #tiktok #vietnam #xuhuong"
            )
        return title[:95], caption

    base = _ascii_clean(job_title)
    if is_non_versus_creative:
        title = f"{base} #Shorts" if total_parts <= 1 else f"{base} (Part {part_index}/{total_parts}) #Shorts"
        comment_prompt = str((creative or {}).get("comment_prompt") or "").strip()
        hook_line = str((creative or {}).get("open_loop") or (creative or {}).get("audience_promise") or base).strip()
        parts_lines = [hook_line]
        if comment_prompt:
            parts_lines.append(comment_prompt)
        parts_lines.append("#shorts #reels #creative #viral")
        return title[:95], "\n".join(parts_lines)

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
