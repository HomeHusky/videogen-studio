from __future__ import annotations

import os
from typing import Any

import httpx


def get_antigravity_bridge_status() -> dict[str, Any]:
    ls_addr = (os.getenv("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.getenv("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    proj = (os.getenv("ANTIGRAVITY_PROJECT_ID") or "").strip()
    connected = bool(ls_addr and csrf)
    return {
        "connected": connected,
        "project_id": proj,
        "mode": "antigravity_native",
    }


def dispatch_to_antigravity(
    batch_id: str | None = None,
    job_id: str | None = None,
    note: str | None = None,
    model: str = "pro",
) -> dict[str, Any]:
    """
    Dispatch a batch or single job directly to a native Antigravity worker conversation
    via local ConversationService/CreateConversation (0 API key — uses the signed-in
    Antigravity Google Pro account + connected gdrive plugin).
    """
    ls_addr = (os.getenv("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.getenv("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    proj = (os.getenv("ANTIGRAVITY_PROJECT_ID") or "").strip()

    if not ls_addr or not csrf:
        return {
            "ok": False,
            "dispatched": False,
            "error": (
                "Server không chạy bên trong phiên Antigravity. "
                "Hãy mở Antigravity và chạy prompt: "
                f"'Chạy skill run-video-batch cho {'job ' + job_id if job_id else 'batch ' + (batch_id or 'mới nhất')}'."
            ),
        }

    target_arg = f"--job-id {job_id}" if job_id else (f"--batch-id {batch_id}" if batch_id else "")
    title = f"VideoGen Worker: {job_id or batch_id or 'Batch'}"
    prompt_text = (
        f"Read and strictly follow the workspace skill at d:\\video_gen\\.agents\\skills\\run-video-batch\\SKILL.md.\n"
        f"Target filter: `uv run python -m app.worker_cli list-queued {target_arg}`.\n"
    )
    if note:
        prompt_text += f"Additional user revision note for this run: {note}\n"
    prompt_text += (
        "Process all matching queued jobs end-to-end: inspect reference images, write bespoke sim.py, "
        "run render-job harness, audit qa_sheet.jpg, record QA, upload passed videos to Google Drive via `gdrive` plugin, "
        "and leave jobs in PENDING_APPROVAL for review in http://127.0.0.1:8000."
    )

    body: dict[str, Any] = {
        "title": title,
        "model": model,
        "tags": ["video-gen-worker"],
        "prompt": [{"text": prompt_text}],
    }
    if proj:
        body["projectId"] = proj

    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    url = f"http://{ls_addr}/product.v1.ConversationService/CreateConversation"

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(url, headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()
            conv = data.get("conversation") or {}
            conv_id = conv.get("id", "")
            return {
                "ok": True,
                "dispatched": True,
                "conversation_id": conv_id,
                "title": title,
            }
    except Exception as exc:
        return {
            "ok": False,
            "dispatched": False,
            "error": f"Không gọi được Antigravity ConversationService: {exc}",
        }
