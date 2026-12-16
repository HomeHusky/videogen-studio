from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Support Render persistent disk via DATA_DIR / DB_PATH env overrides
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
INBOX_DIR = DATA_DIR / "inbox"
RAW_IMPORTS_DIR = DATA_DIR / "raw_imports"
STAGING_DIR = DATA_DIR / "staging"
REJECTED_DIR = DATA_DIR / "rejected"
PUBLISHED_DIR = DATA_DIR / "published"
CREDENTIALS_DIR = Path(os.getenv("CREDENTIALS_DIR", str(BASE_DIR / "credentials")))
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "pipeline.db")))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

# Auth config (on Render set APP_AUTH_ENABLED=true, APP_USERNAME, APP_PASSWORD, WORKER_API_TOKEN)
APP_AUTH_ENABLED = os.getenv("APP_AUTH_ENABLED", "false").lower() == "true"
APP_USERNAME = os.getenv("APP_USERNAME", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "videogen123")
APP_SECRET_KEY = os.getenv("APP_SECRET_KEY", "videogen-local-dev-secret-change-on-render")
WORKER_API_TOKEN = os.getenv("WORKER_API_TOKEN", "")
PUBLIC_APP_URL = os.getenv("PUBLIC_APP_URL", os.getenv("REMOTE_APP_URL", "https://videogen-studio.onrender.com")).strip().rstrip("/")

for _d in (DATA_DIR, INBOX_DIR, RAW_IMPORTS_DIR, STAGING_DIR, REJECTED_DIR, PUBLISHED_DIR, CREDENTIALS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

DEFAULT_CTA_POOL = [
    "Part {next_part} in bio!",
    "Check bio for the winner!",
    "Watch Part {next_part} in bio to see who wins!",
    "Who wins? Full result in bio!",
]

DEFAULT_CTA_POOL_VI = [
    "Xem Phần {next_part} ở bio nhé!",
    "Kết cục ra sao? Xem Phần {next_part} trong bio!",
    "Theo dõi kênh để xem ngay Phần {next_part}!",
    "Đừng bỏ lỡ Phần {next_part} ở trang cá nhân!",
]

DEFAULT_SETTINGS: dict[str, Any] = {
    "ai_auth_mode": os.getenv("AI_AUTH_MODE", "antigravity_native"),  # antigravity_native | api_key
    "antigravity_model": os.getenv("ANTIGRAVITY_MODEL", "pro"),  # pro | flash
    "gemini_api_key": os.getenv("GEMINI_API_KEY", ""),
    "gemini_api_keys": os.getenv("GEMINI_API_KEYS", ""),
    "gemini_text_model": os.getenv("GEMINI_TEXT_MODEL", "gemini-3-flash-preview"),
    "openrouter_api_keys": os.getenv("OPENROUTER_API_KEYS", ""),
    "openrouter_model": os.getenv("OPENROUTER_MODEL", "openrouter/free"),
    "groq_api_key": os.getenv("GROQ_API_KEY", ""),
    "groq_model": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"),
    "coder_model": os.getenv("CODER_MODEL", "gemini-2.5-pro"),
    "reviewer_model": os.getenv("REVIEWER_MODEL", "gemini-2.5-flash"),
    "watch_raw_imports": True,
    "max_part_seconds": int(os.getenv("MAX_PART_SECONDS", "45")),
    "min_part_seconds": int(os.getenv("MIN_PART_SECONDS", "30")),
    "max_total_seconds": 240,
    "min_qa_score": int(os.getenv("MIN_QA_SCORE", "80")),
    "max_repair_rounds": int(os.getenv("MAX_REPAIR_ROUNDS", "2")),
    "video_width": 1080,
    "video_height": 1920,
    "video_fps": 60,
    "auto_run_enabled": False,
    "auto_run_time": "06:00",
    "cloud_auto_pick_queued": os.getenv("CLOUD_AUTO_PICK_QUEUED", "true").lower() == "true",
    "cta_pool": DEFAULT_CTA_POOL,
    "cta_pool_vi": DEFAULT_CTA_POOL_VI,
    "watermark_enabled": os.getenv("WATERMARK_ENABLED", "true").lower() == "true",
    "watermark_text": os.getenv("WATERMARK_TEXT", "@husveo"),
    "watermark_position": os.getenv("WATERMARK_POSITION", "top_left"),  # top_left | top_right | bottom_left
    "watermark_opacity": float(os.getenv("WATERMARK_OPACITY", "0.62")),
    # Voiceover TTS: ElevenLabs API + Local TTS (Edge Neural / Local HTTP Server / Offline)
    "elevenlabs_api_key": os.getenv("ELEVENLABS_API_KEY", ""),
    "elevenlabs_model_id": os.getenv("ELEVENLABS_MODEL_ID", "eleven_multilingual_v2"),
    "elevenlabs_voice_vi": os.getenv("ELEVENLABS_VOICE_VI", "21m00Tcm4TlvDq8ikWAM"),
    "elevenlabs_voice_en": os.getenv("ELEVENLABS_VOICE_EN", "pNInz6obpgDQGcFmaJgB"),
    "local_tts_mode": os.getenv("LOCAL_TTS_MODE", "edge_tts"),  # edge_tts | local_http | local_offline
    "local_tts_url": os.getenv("LOCAL_TTS_URL", "http://127.0.0.1:8880/v1/audio/speech"),
    "local_tts_api_key": os.getenv("LOCAL_TTS_API_KEY", ""),
    "local_tts_voice_vi": os.getenv("LOCAL_TTS_VOICE_VI", "vi-VN-HoaiMyNeural"),
    "local_tts_voice_en": os.getenv("LOCAL_TTS_VOICE_EN", "en-US-AndrewNeural"),
    "review_video_sync_enabled": True,
    "gdrive_enabled": os.getenv("GDRIVE_ENABLED", "false").lower() == "true",
    "gdrive_folder_id": os.getenv("GDRIVE_FOLDER_ID", ""),
    "gdrive_auth_mode": os.getenv("GDRIVE_AUTH_MODE", "oauth"),  # oauth | service_account
    "gdrive_credentials_path": os.getenv(
        "GDRIVE_CREDENTIALS_PATH", str(CREDENTIALS_DIR / "gdrive_client_secret.json")
    ),
    "gdrive_token_path": os.getenv(
        "GDRIVE_TOKEN_PATH", str(CREDENTIALS_DIR / "gdrive_token.json")
    ),
    "youtube_client_secret_path": os.getenv(
        "YOUTUBE_CLIENT_SECRET_PATH", str(CREDENTIALS_DIR / "youtube_client_secret.json")
    ),
    "youtube_token_path": os.getenv(
        "YOUTUBE_TOKEN_PATH", str(CREDENTIALS_DIR / "youtube_token.json")
    ),
    "tiktok_access_token": os.getenv("TIKTOK_ACCESS_TOKEN", ""),
    "meta_access_token": os.getenv("META_ACCESS_TOKEN", ""),
    "meta_ig_user_id": os.getenv("META_IG_USER_ID", ""),
    "publish_webhook_url": os.getenv("PUBLISH_WEBHOOK_URL", ""),
    "part_publish_interval_hours": int(os.getenv("PART_PUBLISH_INTERVAL_HOURS", "4")),
    "default_platforms": ["youtube_shorts", "tiktok", "instagram_reels"],
    # Notifications: Facebook Messenger (Meta Graph Send API) + optional Telegram fallback
    "messenger_enabled": os.getenv("MESSENGER_ENABLED", "false").lower() == "true",
    "messenger_page_access_token": os.getenv("MESSENGER_PAGE_ACCESS_TOKEN", ""),
    "messenger_recipient_psid": os.getenv("MESSENGER_RECIPIENT_PSID", ""),
    "messenger_verify_token": os.getenv("MESSENGER_VERIFY_TOKEN", "videogen_messenger_verify"),
    "telegram_enabled": os.getenv("TELEGRAM_ENABLED", "false").lower() == "true",
    "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", ""),
    "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", ""),
    # Personal AI coding accounts & 9Router quota tracker (Settings UI only)
    "nine_router_url": os.getenv("NINE_ROUTER_URL", ""),
    "nine_router_password": os.getenv("NINE_ROUTER_PASSWORD", ""),
    "ai_renewal_alert_days": int(os.getenv("AI_RENEWAL_ALERT_DAYS", "3")),
}


def serialize_setting(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False)


def deserialize_setting(raw: str, default: Any) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return default
