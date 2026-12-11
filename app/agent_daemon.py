from __future__ import annotations

import argparse
import os
import re
import socket
import time
from typing import Any

import httpx
from dotenv import load_dotenv

from app.config import BASE_DIR

load_dotenv(BASE_DIR / ".env")


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip().lower()).strip("-")
    return s or "agent"


def _spawn_antigravity_worker(
    agent_id: str,
    remote_url: str,
    cmd: dict[str, Any],
    model: str = "pro",
) -> dict[str, Any]:
    """
    Spawn a native Antigravity conversation (0 API key!) via local ConversationService
    to process the dispatched command (manual "Run Now" button OR Web App schedule).
    """
    ls_addr = (os.getenv("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.getenv("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    proj = (os.getenv("ANTIGRAVITY_PROJECT_ID") or "").strip()

    if not ls_addr or not csrf:
        return {
            "ok": False,
            "error": "ANTIGRAVITY_LS_ADDRESS / CSRF token missing. Run agent_daemon inside Antigravity.",
        }

    job_id = cmd.get("job_id")
    batch_id = cmd.get("batch_id")
    note = cmd.get("note")
    trigger = cmd.get("trigger_source", "manual_button")

    if job_id:
        pull_cmd = f"uv run python -m app.remote_worker pull --job-id {job_id}"
        title = f"VideoGen [{trigger}]: {job_id}"
    else:
        b_arg = f" --batch-id {batch_id}" if batch_id else ""
        pull_cmd = f"uv run python -m app.remote_worker claim --worker-id {agent_id}{b_arg}"
        title = f"VideoGen [{trigger}]: {agent_id}"

    prompt = (
        f"You were triggered by VideoGen Studio Web App ({remote_url}) via '{trigger}' on agent '{agent_id}'.\n"
        f"Strictly follow workspace skill d:\\video_gen\\.agents\\skills\\run-video-batch\\SKILL.md in Remote Render Cloud mode.\n"
        f"1. Fetch target job(s): `{pull_cmd}` (for run_batch, loop `claim` until `claimed: false` so you process all queued jobs cleanly without touching PENDING_APPROVAL jobs).\n"
        f"2. For each job: inspect reference images via read_file, write bespoke high-craft sim.py (0% Vietnamese, decisive winner, 9:16 safe-zone, pentatonic audio), "
        f"run `uv run python -m app.remote_worker render <job_id> --fps 30`, audit qa_sheet.jpg visually via read_file (self-repair if < 80 or defects), "
        f"upload full 1080p MP4s + qa_sheet.jpg to Google Drive via `gdrive` plugin under VideoGen_Pipeline, "
        f"and sync back to Render via `uv run python -m app.remote_worker push <job_id> --qa-file ... --gdrive-folder-url ... --gdrive-parts-file ...` "
        f"(which automatically uploads lightweight mobile previews and sends Messenger notification).\n"
    )
    if note:
        prompt += f"User revision note: {note}\n"

    body: dict[str, Any] = {
        "title": title,
        "model": model,
        "tags": ["video-gen-agent", agent_id],
        "prompt": [{"text": prompt}],
    }
    if proj:
        body["projectId"] = proj

    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    with httpx.Client(timeout=20.0, trust_env=False) as c:
        r = c.post(f"http://{ls_addr}/product.v1.ConversationService/CreateConversation", headers=headers, json=body)
        r.raise_for_status()
        conv = (r.json().get("conversation") or {})
        return {"ok": True, "conversation_id": conv.get("id", "")}


def _is_antigravity_conversation_running(conv_id: str) -> bool:
    ls_addr = (os.getenv("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.getenv("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not ls_addr or not csrf or not conv_id:
        return False
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    try:
        with httpx.Client(timeout=10.0, trust_env=False) as c:
            r = c.post(
                f"http://{ls_addr}/product.v1.ConversationService/GetConversation",
                headers=headers,
                json={"conversationId": conv_id},
            )
            if r.status_code != 200:
                return False
            state = (r.json().get("state") or {}).get("runState", "")
            return state == "RUN_STATE_RUNNING"
    except Exception:
        return False


def run_daemon(
    remote_url: str,
    token: str,
    agent_id: str,
    name: str,
    model: str,
    poll_interval: float,
) -> None:
    hostname = socket.gethostname()
    base_url = remote_url.rstrip("/")
    is_local = "127.0.0.1" in base_url or "localhost" in base_url
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    active_conv_id: str | None = None
    active_cmd_id: str | None = None
    active_job_id: str | None = None

    print(f"[AgentDaemon] Connected '{name}' (id={agent_id}) -> {base_url} (poll={poll_interval}s)", flush=True)

    with httpx.Client(base_url=base_url, headers=headers, timeout=25.0, trust_env=not is_local) as client:
        while True:
            try:
                # Check whether previously spawned Antigravity worker finished
                if active_conv_id and not _is_antigravity_conversation_running(active_conv_id):
                    if active_cmd_id:
                        try:
                            client.post(
                                f"/api/agents/commands/{active_cmd_id}/complete",
                                json={
                                    "status": "DONE",
                                    "conversation_id": active_conv_id,
                                    "result_msg": "Antigravity worker finished.",
                                },
                            )
                        except Exception:
                            pass
                    print(f"[AgentDaemon] Worker {active_conv_id} completed -> AVAILABLE", flush=True)
                    active_conv_id = None
                    active_cmd_id = None
                    active_job_id = None

                cur_state = "BUSY" if active_conv_id else "AVAILABLE"
                r = client.post(
                    "/api/agents/poll",
                    json={
                        "agent_id": agent_id,
                        "name": name,
                        "kind": "antigravity_native",
                        "hostname": hostname,
                        "capabilities": ["antigravity_code", "ffmpeg_9x16", "gdrive"],
                        "state": cur_state,
                        "current_job_id": active_job_id,
                    },
                )
                r.raise_for_status()
                data = r.json()
                cmd = data.get("command")

                if cmd and not active_conv_id:
                    print(
                        f"[AgentDaemon] Received command {cmd['id']} ({cmd['command']} via {cmd['trigger_source']})",
                        flush=True,
                    )
                    spawn = _spawn_antigravity_worker(agent_id, base_url, cmd, model=model)
                    if spawn.get("ok"):
                        active_conv_id = spawn.get("conversation_id")
                        active_cmd_id = cmd["id"]
                        active_job_id = cmd.get("job_id")
                        print(f"[AgentDaemon] Spawned Antigravity worker conversation={active_conv_id}", flush=True)
                    else:
                        err = spawn.get("error", "Spawn failed")
                        print(f"[AgentDaemon] Spawn error: {err}", flush=True)
                        client.post(
                            f"/api/agents/commands/{cmd['id']}/complete",
                            json={"status": "FAILED", "result_msg": err},
                        )
            except Exception as exc:
                print(f"[AgentDaemon] Poll warning: {exc}", flush=True)

            time.sleep(poll_interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="VideoGen Studio Local Antigravity Agent Daemon")
    parser.add_argument("--url", default=os.getenv("REMOTE_APP_URL", "https://videogen-studio.onrender.com"))
    parser.add_argument("--token", default=os.getenv("WORKER_API_TOKEN", ""))
    parser.add_argument("--name", default=f"Antigravity-{socket.gethostname()}")
    parser.add_argument("--id", dest="agent_id", default=None)
    parser.add_argument("--model", default=os.getenv("ANTIGRAVITY_MODEL", "pro"))
    parser.add_argument("--interval", type=float, default=8.0)
    args = parser.parse_args()

    aid = args.agent_id or f"agy_{_slugify(args.name)}"
    run_daemon(
        remote_url=args.url,
        token=args.token,
        agent_id=aid,
        name=args.name,
        model=args.model,
        poll_interval=max(3.0, args.interval),
    )


if __name__ == "__main__":
    main()
