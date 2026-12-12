from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from app.config import BASE_DIR, DATA_DIR

load_dotenv(BASE_DIR / ".env")

AGENT_LOGS_DIR = DATA_DIR / "agent_logs"
AGENT_LOGS_DIR.mkdir(parents=True, exist_ok=True)
REMOTE_WORK_DIR = DATA_DIR / "remote_work"


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip().lower()).strip("-")
    return s or "agent"


def _find_agy_binary(explicit: str | None = None) -> str | None:
    if explicit and Path(explicit).exists():
        return str(Path(explicit))
    found = shutil.which("agy")
    if found:
        return found
    local_app = os.getenv("LOCALAPPDATA") or ""
    if local_app:
        cand = Path(local_app) / "agy" / "bin" / "agy.exe"
        if cand.exists():
            return str(cand)
    home_cand = Path.home() / ".local" / "bin" / "agy"
    if home_cand.exists():
        return str(home_cand)
    return None


def _resolve_backend(requested: str, agy_bin: str | None) -> tuple[str, str | None]:
    has_desktop = bool(
        (os.getenv("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        and (os.getenv("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    )
    resolved_agy = _find_agy_binary(agy_bin)

    if requested == "desktop":
        return "desktop", None
    if requested == "cli":
        return "cli", resolved_agy
    # auto
    if has_desktop:
        return "desktop", None
    if resolved_agy:
        return "cli", resolved_agy
    return "desktop", None


def _build_worker_prompt(
    agent_id: str,
    remote_url: str,
    cmd: dict[str, Any],
) -> tuple[str, str]:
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

    skill_path = BASE_DIR / ".agents" / "skills" / "run-video-batch" / "SKILL.md"
    prompt = (
        f"You were triggered by VideoGen Studio Web App ({remote_url}) via '{trigger}' on agent '{agent_id}'.\n"
        f"Strictly follow workspace skill {skill_path} in Remote Render Cloud mode.\n"
        f"1. Fetch target job(s): `{pull_cmd}` (for run_batch, loop `claim` until `claimed: false` so you process all queued jobs cleanly without touching PENDING_APPROVAL jobs).\n"
        f"2. For each job: inspect reference images via read_file, write bespoke high-craft sim.py (0% Vietnamese, decisive winner, 9:16 safe-zone, pentatonic audio), "
        f"run `uv run python -m app.remote_worker render <job_id> --fps 30`, audit qa_sheet.jpg visually via read_file (self-repair if < 80 or defects), "
        f"upload full 1080p MP4s + qa_sheet.jpg to Google Drive via `gdrive` plugin under VideoGen_Pipeline, "
        f"and sync back to Render via `uv run python -m app.remote_worker push <job_id> --qa-file ... --gdrive-folder-url ... --gdrive-parts-file ...` "
        f"(which automatically uploads lightweight mobile previews and sends Messenger notification).\n"
    )
    if note:
        prompt += f"User revision note: {note}\n"
    return title, prompt


def _spawn_desktop_worker(
    agent_id: str,
    remote_url: str,
    cmd: dict[str, Any],
    model: str = "pro",
) -> dict[str, Any]:
    """Spawn a native Antigravity Desktop conversation via local ConversationService."""
    ls_addr = (os.getenv("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.getenv("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    proj = (os.getenv("ANTIGRAVITY_PROJECT_ID") or "").strip()

    if not ls_addr or not csrf:
        return {
            "ok": False,
            "error": (
                "ANTIGRAVITY_LS_ADDRESS / CSRF token missing. "
                "Run inside Antigravity Desktop OR install `agy` CLI and pass `--backend cli`."
            ),
        }

    title, prompt = _build_worker_prompt(agent_id, remote_url, cmd)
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
        r = c.post(
            f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
            headers=headers,
            json=body,
        )
        r.raise_for_status()
        conv = r.json().get("conversation") or {}
        return {"ok": True, "backend": "desktop", "conversation_id": conv.get("id", "")}


def _spawn_cli_worker(
    agent_id: str,
    remote_url: str,
    cmd: dict[str, Any],
    agy_bin: str | None,
    cli_model: str = "",
    cli_timeout: str = "30m",
) -> dict[str, Any]:
    """
    Spawn a headless Antigravity CLI (`agy -p ...`) subprocess using this OS user's
    cached Antigravity Google account (0 API key, zero Electron RAM overhead).
    """
    exe = _find_agy_binary(agy_bin)
    if not exe:
        return {
            "ok": False,
            "error": (
                "Không tìm thấy `agy` CLI. Cài đặt trong PowerShell: "
                "`irm https://antigravity.google/cli/install.ps1 | iex` rồi chạy `agy` 1 lần để đăng nhập."
            ),
        }

    _, prompt = _build_worker_prompt(agent_id, remote_url, cmd)
    cmd_id = str(cmd.get("id") or int(time.time()))
    out_path = AGENT_LOGS_DIR / f"{agent_id}_{cmd_id}.stdout.json"
    err_path = AGENT_LOGS_DIR / f"{agent_id}_{cmd_id}.stderr.log"

    argv = [
        exe,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--dangerously-skip-permissions",
        "--print-timeout",
        cli_timeout,
    ]
    if cli_model:
        argv.extend(["--model", cli_model])

    out_fh = open(out_path, "wb")
    err_fh = open(err_path, "wb")
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(BASE_DIR),
            stdout=out_fh,
            stderr=err_fh,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        out_fh.close()
        err_fh.close()
        return {"ok": False, "error": f"Failed to launch agy CLI: {exc}"}

    return {
        "ok": True,
        "backend": "cli",
        "proc": proc,
        "out_fh": out_fh,
        "err_fh": err_fh,
        "out_path": out_path,
        "err_path": err_path,
    }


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


def _collect_cli_result(active: dict[str, Any]) -> tuple[str, str, str]:
    """Parse completed `agy -p --output-format json` run into (status, conversation_id, message)."""
    for key in ("out_fh", "err_fh"):
        fh = active.get(key)
        if fh:
            try:
                fh.close()
            except Exception:
                pass

    rc = active["proc"].returncode
    out_path: Path = active["out_path"]
    err_path: Path = active["err_path"]
    conv_id = ""
    raw_out = out_path.read_text(encoding="utf-8", errors="ignore").strip() if out_path.exists() else ""
    raw_err = err_path.read_text(encoding="utf-8", errors="ignore").strip() if err_path.exists() else ""

    if raw_out:
        try:
            payload = json.loads(raw_out)
            conv_id = str(payload.get("conversation_id") or "")
            st = str(payload.get("status") or "").upper()
            if st == "SUCCESS" and rc == 0:
                dur = payload.get("duration_seconds")
                return "DONE", conv_id, f"agy CLI completed in {dur}s." if dur else "agy CLI completed."
            err_msg = payload.get("error") or raw_err[-400:] or f"agy status={st or rc}"
            return "FAILED", conv_id, str(err_msg)[:500]
        except Exception:
            pass

    if rc == 0:
        return "DONE", conv_id, "agy CLI completed."
    tail = (raw_err or raw_out)[-400:] or f"agy exited with code {rc}"
    return "FAILED", conv_id, tail


def _fetch_agy_quota(agy_bin: str | None) -> dict[str, Any] | None:
    """Query `agy usage --json` (0 tokens) for live 5-hour & weekly quota remaining."""
    exe = _find_agy_binary(agy_bin)
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=12,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        groups = ((data.get("command") or {}).get("data") or {}).get("groups") or []
        out: dict[str, Any] = {}
        for g in groups:
            gname = (g.get("name") or "").lower()
            prefix = "gemini" if "gemini" in gname else "claude"
            for b in g.get("buckets") or []:
                win = b.get("window") or ""
                frac = b.get("remaining_fraction")
                if frac is None:
                    continue
                pct = max(0, min(100, int(round(float(frac) * 100))))
                if win == "5h":
                    out[f"{prefix}_5h"] = pct
                    if b.get("reset_time"):
                        out[f"{prefix}_5h_reset"] = b["reset_time"]
                elif win == "weekly":
                    out[f"{prefix}_weekly"] = pct
                    if b.get("reset_time"):
                        out[f"{prefix}_weekly_reset"] = b["reset_time"]
        if not out:
            return None
        g5 = out.get("gemini_5h")
        gw = out.get("gemini_weekly")
        out["exhausted"] = bool((g5 is not None and g5 <= 0) or (gw is not None and gw <= 0))
        return out
    except Exception:
        return None


def _sync_missing_previews(client: httpx.Client) -> None:
    """
    Self-heal Render Free ephemeral disk wipes: if any PENDING_APPROVAL job on Render
    is missing its streamed preview MP4 (HTTP 404), re-upload from local data/remote_work/.
    """
    if not REMOTE_WORK_DIR.exists():
        return
    try:
        r = client.get("/api/jobs")
        if r.status_code != 200:
            return
        pending = [j for j in (r.json().get("jobs") or []) if j.get("status") in ("PENDING_APPROVAL", "APPROVED", "PUBLISHED")]
        if not pending:
            return

        # Build local lookup by exact job_id AND by normalized title
        local_by_id: dict[str, Path] = {}
        local_by_title: dict[str, Path] = {}
        for d in REMOTE_WORK_DIR.iterdir():
            if not d.is_dir():
                continue
            local_by_id[d.name] = d
            meta_p = d / "job_meta.json"
            if meta_p.exists():
                try:
                    t = (json.loads(meta_p.read_text(encoding="utf-8")).get("title") or "").strip().lower()
                    if t:
                        local_by_title[t] = d
                except Exception:
                    pass

        for j in pending:
            jid = j["id"]
            work_dir = local_by_id.get(jid) or local_by_title.get((j.get("title") or "").strip().lower())
            for part in j.get("parts") or []:
                vurl = part.get("video_url") or ""
                pidx = int(part.get("part_index") or 1)
                needs_upload = not vurl
                if vurl.startswith("/api/parts/"):
                    try:
                        chk = client.get(vurl, headers={"Range": "bytes=0-0"})
                        needs_upload = chk.status_code not in (200, 206)
                    except Exception:
                        needs_upload = False
                if not needs_upload:
                    continue

                cand: Path | None = None
                if work_dir:
                    c_prev = work_dir / f"preview_part_{pidx}.mp4"
                    if not c_prev.exists():
                        raw_mp4 = work_dir / f"part_{pidx}.mp4"
                        if raw_mp4.exists():
                            try:
                                client.post(
                                    f"/api/worker/jobs/{jid}/parts/{pidx}/sync-progress",
                                    json={"pct": 15, "stage": "PC đang nén bản preview mobile..."},
                                )
                            except Exception:
                                pass
                            from app.remote_worker import _make_mobile_preview
                            c_prev = _make_mobile_preview(raw_mp4, c_prev)
                    if c_prev.exists():
                        cand = c_prev

                # Auto-restore from Google Drive if missing locally on PC & gdrive_file_id exists!
                if cand is None and part.get("gdrive_file_id"):
                    fid = str(part["gdrive_file_id"]).strip()
                    dl_dir = REMOTE_WORK_DIR / jid
                    dl_dir.mkdir(parents=True, exist_ok=True)
                    raw_dl = dl_dir / f"part_{pidx}.mp4"
                    gdrive_bin = shutil.which("gdrive")
                    if gdrive_bin:
                        try:
                            client.post(
                                f"/api/worker/jobs/{jid}/parts/{pidx}/sync-progress",
                                json={"pct": 10, "stage": "Đang tải từ Google Drive để khôi phục..."},
                            )
                        except Exception:
                            pass
                        proc = subprocess.run(
                            [gdrive_bin, "readonly", "download", fid, str(raw_dl)],
                            capture_output=True,
                            text=True,
                            timeout=90,
                        )
                        if proc.returncode == 0 and raw_dl.exists() and raw_dl.stat().st_size > 2048:
                            from app.remote_worker import _make_mobile_preview
                            cand = _make_mobile_preview(raw_dl, dl_dir / f"preview_part_{pidx}.mp4")

                if cand and cand.exists():
                    try:
                        client.post(
                            f"/api/worker/jobs/{jid}/parts/{pidx}/sync-progress",
                            json={"pct": 25, "stage": "PC đang đẩy preview lên server..."},
                        )
                    except Exception:
                        pass
                    with open(cand, "rb") as fp:
                        up = client.post(
                            f"/api/worker/jobs/{jid}/parts/{pidx}/video",
                            files={"file": (cand.name, fp, "video/mp4")},
                            timeout=90.0,
                        )
                    if up.status_code == 200:
                        print(f"[AgentDaemon] Auto-restored preview for {jid} part {pidx}", flush=True)
            if work_dir:
                qa_jpg = work_dir / "qa_sheet.jpg"
                if qa_jpg.exists() and not j.get("qa_sheet_url"):
                    with open(qa_jpg, "rb") as fp:
                        client.post(
                            f"/api/worker/jobs/{jid}/qa-sheet",
                            files={"file": ("qa_sheet.jpg", fp, "image/jpeg")},
                        )
    except Exception:
        pass


def run_daemon(
    remote_url: str,
    token: str,
    agent_id: str,
    name: str,
    model: str,
    poll_interval: float,
    backend_pref: str = "auto",
    agy_bin: str | None = None,
    cli_model: str = "",
    cli_timeout: str = "30m",
) -> None:
    os_user = getpass.getuser()
    hostname = f"{socket.gethostname()} ({os_user})"
    base_url = remote_url.rstrip("/")
    is_local = "127.0.0.1" in base_url or "localhost" in base_url
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    backend, resolved_agy = _resolve_backend(backend_pref, agy_bin)
    kind = "antigravity_cli" if backend == "cli" else "antigravity_native"

    active_desktop_conv: str | None = None
    active_cli: dict[str, Any] | None = None
    active_cmd_id: str | None = None
    active_job_id: str | None = None
    last_preview_sync = 0.0
    last_quota_check = 0.0
    cached_quota: dict[str, Any] | None = None

    print(
        f"[AgentDaemon] Connected '{name}' (id={agent_id}, backend={backend}"
        + (f", bin={resolved_agy}" if backend == "cli" else "")
        + f") -> {base_url} (poll={poll_interval}s)",
        flush=True,
    )

    with httpx.Client(base_url=base_url, headers=headers, timeout=25.0, trust_env=not is_local) as client:
        while True:
            try:
                now_ts = time.time()
                if now_ts - last_quota_check > 60.0:
                    q = _fetch_agy_quota(resolved_agy)
                    if q is not None:
                        cached_quota = q
                    last_quota_check = now_ts
                if not (active_desktop_conv or active_cli) and (now_ts - last_preview_sync > 12.0):
                    _sync_missing_previews(client)
                    last_preview_sync = now_ts
                # 1. Check whether active Desktop worker finished
                if active_desktop_conv and not _is_antigravity_conversation_running(active_desktop_conv):
                    if active_cmd_id:
                        try:
                            client.post(
                                f"/api/agents/commands/{active_cmd_id}/complete",
                                json={
                                    "status": "DONE",
                                    "conversation_id": active_desktop_conv,
                                    "result_msg": "Antigravity Desktop worker finished.",
                                },
                            )
                        except Exception:
                            pass
                    print(f"[AgentDaemon] Desktop worker {active_desktop_conv} completed -> AVAILABLE", flush=True)
                    active_desktop_conv = None
                    active_cmd_id = None
                    active_job_id = None

                # 2. Check whether active CLI headless worker finished
                if active_cli and active_cli["proc"].poll() is not None:
                    status, conv_id, msg = _collect_cli_result(active_cli)
                    if active_cmd_id:
                        try:
                            client.post(
                                f"/api/agents/commands/{active_cmd_id}/complete",
                                json={
                                    "status": status,
                                    "conversation_id": conv_id,
                                    "result_msg": msg,
                                },
                            )
                        except Exception:
                            pass
                    print(f"[AgentDaemon] CLI worker finished ({status}): {msg}", flush=True)
                    active_cli = None
                    active_cmd_id = None
                    active_job_id = None
                    last_quota_check = 0.0  # Refresh quota immediately after run

                is_busy = bool(active_desktop_conv or active_cli)
                cur_state = "BUSY" if is_busy else "AVAILABLE"
                r = client.post(
                    "/api/agents/poll",
                    json={
                        "agent_id": agent_id,
                        "name": name,
                        "kind": kind,
                        "hostname": hostname,
                        "capabilities": ["antigravity_code", "ffmpeg_9x16", "gdrive", f"backend:{backend}"],
                        "state": cur_state,
                        "current_job_id": active_job_id,
                        "quota": cached_quota,
                    },
                )
                r.raise_for_status()
                data = r.json()
                cmd = data.get("command")

                if cmd and not is_busy:
                    print(
                        f"[AgentDaemon] Received command {cmd['id']} ({cmd['command']} via {cmd['trigger_source']})",
                        flush=True,
                    )
                    if backend == "cli":
                        spawn = _spawn_cli_worker(
                            agent_id,
                            base_url,
                            cmd,
                            agy_bin=resolved_agy,
                            cli_model=cli_model,
                            cli_timeout=cli_timeout,
                        )
                    else:
                        spawn = _spawn_desktop_worker(agent_id, base_url, cmd, model=model)

                    if spawn.get("ok"):
                        active_cmd_id = cmd["id"]
                        active_job_id = cmd.get("job_id")
                        if spawn.get("backend") == "cli":
                            active_cli = spawn
                            print(
                                f"[AgentDaemon] Spawned agy CLI worker pid={spawn['proc'].pid} "
                                f"(log={spawn['err_path'].name})",
                                flush=True,
                            )
                        else:
                            active_desktop_conv = spawn.get("conversation_id")
                            print(
                                f"[AgentDaemon] Spawned Desktop worker conversation={active_desktop_conv}",
                                flush=True,
                            )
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
    parser.add_argument("--name", default=f"Antigravity-{getpass.getuser()}")
    parser.add_argument("--id", dest="agent_id", default=None)
    parser.add_argument("--backend", choices=["auto", "desktop", "cli"], default=os.getenv("AGENT_BACKEND", "auto"))
    parser.add_argument("--agy-bin", default=os.getenv("AGY_BIN", ""), help="Explicit path to agy executable")
    parser.add_argument("--model", default=os.getenv("ANTIGRAVITY_MODEL", "pro"), help="Desktop model preset")
    parser.add_argument("--cli-model", default=os.getenv("AGY_CLI_MODEL", ""), help="Optional explicit `agy --model` ID")
    parser.add_argument("--cli-timeout", default=os.getenv("AGY_CLI_TIMEOUT", "30m"))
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
        backend_pref=args.backend,
        agy_bin=args.agy_bin or None,
        cli_model=args.cli_model,
        cli_timeout=args.cli_timeout,
    )


if __name__ == "__main__":
    main()
