from __future__ import annotations

from typing import Any

import httpx

from app.config import PUBLIC_APP_URL


def send_messenger_message(
    page_access_token: str,
    recipient_psid: str,
    text: str,
    buttons: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """
    Send a notification via official Meta Graph Send API v21.0 (Facebook Page -> User Messenger).
    Supports Button Template (up to 3 web_url buttons) for 1-tap phone review.
    """
    token = (page_access_token or "").strip()
    psid = (recipient_psid or "").strip()
    if not token or not psid:
        return {"ok": False, "error": "Thiếu Page Access Token hoặc Recipient PSID."}

    if buttons:
        payload_msg: dict[str, Any] = {
            "attachment": {
                "type": "template",
                "payload": {
                    "template_type": "button",
                    "text": text[:620],
                    "buttons": buttons[:3],
                },
            }
        }
    else:
        payload_msg = {"text": text[:1900]}

    body = {
        "messaging_type": "RESPONSE",
        "recipient": {"id": psid},
        "message": payload_msg,
    }
    url = "https://graph.facebook.com/v21.0/me/messages"
    with httpx.Client(timeout=20.0) as client:
        r = client.post(url, params={"access_token": token}, json=body)
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": r.text[:400]}
        return {"ok": True, "data": r.json()}


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> dict[str, Any]:
    tok = (bot_token or "").strip()
    cid = (chat_id or "").strip()
    if not tok or not cid:
        return {"ok": False, "error": "Thiếu Telegram Bot Token hoặc Chat ID."}
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    with httpx.Client(timeout=20.0) as client:
        r = client.post(url, json={"chat_id": cid, "text": text[:4000], "disable_web_page_preview": False})
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": r.text[:400]}
        return {"ok": True, "data": r.json()}


def notify_job_ready(job: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """
    Notify the user on Facebook Messenger (and optional Telegram fallback)
    whenever a rendered job finishes QA and enters PENDING_APPROVAL.
    """
    results: dict[str, Any] = {}
    qa_score = job.get("qa_score")
    winner = job.get("winner") or "—"
    num_parts = job.get("num_parts") or len(job.get("parts") or [])
    dur = job.get("total_duration") or 0
    qa_sum = ((job.get("qa_report") or {}).get("summary_vi") or "").strip()
    review_url = f"{PUBLIC_APP_URL}/"
    drive_url = job.get("gdrive_folder_url") or ""

    text = (
        f"Video mới chờ duyệt: {job.get('title')}\n"
        f"• QA: {qa_score}/100 | {num_parts} part ({dur}s) | Thắng: {winner}\n"
    )
    if qa_sum:
        text += f"• QA tóm tắt: {qa_sum[:260]}\n"

    buttons = [{"type": "web_url", "url": review_url, "title": "Mở duyệt ngay"}]
    if drive_url:
        buttons.append({"type": "web_url", "url": drive_url, "title": "Mở Google Drive"})

    if settings.get("messenger_enabled"):
        results["messenger"] = send_messenger_message(
            page_access_token=settings.get("messenger_page_access_token", ""),
            recipient_psid=settings.get("messenger_recipient_psid", ""),
            text=text,
            buttons=buttons,
        )

    if settings.get("telegram_enabled"):
        tg_text = text + f"\nDuyệt: {review_url}" + (f"\nDrive: {drive_url}" if drive_url else "")
        results["telegram"] = send_telegram_message(
            bot_token=settings.get("telegram_bot_token", ""),
            chat_id=settings.get("telegram_chat_id", ""),
            text=tg_text,
        )
    return results


def send_test_notification(channel: str, settings: dict[str, Any]) -> dict[str, Any]:
    review_url = f"{PUBLIC_APP_URL}/"
    msg = (
        "VideoGen Studio: Kết nối thông báo thành công!\n"
        "Mỗi khi video mới render + chấm QA xong, hệ thống sẽ gửi thẻ duyệt ngay tại đây."
    )
    if channel == "messenger":
        return send_messenger_message(
            page_access_token=settings.get("messenger_page_access_token", ""),
            recipient_psid=settings.get("messenger_recipient_psid", ""),
            text=msg,
            buttons=[{"type": "web_url", "url": review_url, "title": "Mở VideoGen Studio"}],
        )
    if channel == "telegram":
        return send_telegram_message(
            bot_token=settings.get("telegram_bot_token", ""),
            chat_id=settings.get("telegram_chat_id", ""),
            text=msg + f"\n{review_url}",
        )
    return {"ok": False, "error": f"Unknown channel: {channel}"}
