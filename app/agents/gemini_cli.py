from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.config import BASE_DIR, DATA_DIR


def _gemini_home() -> Path:
    return Path.home() / ".gemini"


def _find_gemini_bin() -> str | None:
    return shutil.which("gemini") or shutil.which("gemini.cmd")


def get_gemini_cli_status() -> dict[str, Any]:
    bin_path = _find_gemini_bin()
    home = _gemini_home()
    oauth_creds = home / "oauth_creds.json"
    accounts_file = home / "google_accounts.json"

    email = ""
    if accounts_file.exists():
        try:
            acc = json.loads(accounts_file.read_text(encoding="utf-8"))
            if isinstance(acc, dict):
                email = str(acc.get("active") or acc.get("email") or "")
        except Exception:
            pass

    signed_in = oauth_creds.exists() and oauth_creds.stat().st_size > 20
    return {
        "installed": bin_path is not None,
        "binary": bin_path or "",
        "signed_in": signed_in,
        "email": email,
        "oauth_path": str(oauth_creds),
    }


def launch_google_oauth_login() -> dict[str, Any]:
    """
    Launch official Gemini CLI in a new interactive terminal window so the user
    can choose 'Login with Google' once with their Google Pro account (0 API keys).
    """
    bin_path = _find_gemini_bin()
    if not bin_path:
        raise RuntimeError(
            "Chưa tìm thấy `gemini` CLI. Cài bằng lệnh: npm install -g @google/gemini-cli"
        )

    # Clear API key env vars so Gemini CLI prompts for Google Account OAuth login
    cmd = (
        'start "Gemini Google Account Login" powershell -NoExit -Command '
        '"Remove-Item Env:GEMINI_API_KEY -ErrorAction SilentlyContinue; '
        'Remove-Item Env:GOOGLE_API_KEY -ErrorAction SilentlyContinue; '
        'Write-Host \'Chon Login with Google de xac thuc tai khoan Google Pro (khong can API key)...\' -ForegroundColor Cyan; '
        'gemini"'
    )
    subprocess.Popen(cmd, shell=True)
    return {
        "ok": True,
        "message": "Đã mở cửa sổ Terminal Gemini CLI. Chọn 'Login with Google' để đăng nhập bằng tài khoản Google của bạn, sau đó quay lại bấm 'Test Google OAuth'.",
    }


def run_gemini_cli_prompt(
    prompt_text: str,
    model: str = "gemini-2.5-pro",
    image_paths: list[str] | None = None,
    timeout_sec: int = 180,
) -> str:
    """
    Invoke official Gemini CLI in headless mode using the user's Google Account OAuth
    (no GEMINI_API_KEY required).
    """
    bin_path = _find_gemini_bin()
    if not bin_path:
        raise RuntimeError("Gemini CLI chưa được cài đặt (`npm i -g @google/gemini-cli`).")

    status = get_gemini_cli_status()
    if not status["signed_in"]:
        raise RuntimeError(
            "Chưa đăng nhập tài khoản Google vào Gemini CLI. Vào tab Settings → bấm 'Đăng nhập Google Account (OAuth)' (không cần API key)."
        )

    # Build clean @file references for multimodal images so Gemini CLI reads them
    file_refs: list[str] = []
    include_dirs: set[str] = {str(DATA_DIR)}
    for p in image_paths or []:
        fp = Path(p).resolve()
        if fp.exists():
            include_dirs.add(str(fp.parent))
            try:
                rel = fp.relative_to(BASE_DIR.resolve()).as_posix()
                file_refs.append(f"@{rel}")
            except Exception:
                file_refs.append(f"@{fp.as_posix()}")

    full_input = prompt_text
    if file_refs:
        full_input = (
            "Attach & visually analyze these reference/QA images before answering:\n"
            + "\n".join(file_refs)
            + "\n\n"
            + prompt_text
        )

    cmd = [
        bin_path,
        "-p",
        "Follow the instructions provided on stdin strictly and return ONLY the requested output.",
        "-m",
        model,
        "--skip-trust",
        "-o",
        "json",
    ]
    for d in sorted(include_dirs):
        cmd += ["--include-directories", d]

    env = dict(os.environ)
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_API_KEY", None)

    proc = subprocess.run(
        cmd,
        input=full_input,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(BASE_DIR),
        env=env,
        timeout=timeout_sec,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Gemini CLI error ({proc.returncode}): {err[-700:]}")

    out = (proc.stdout or "").strip()
    # Parse JSON output format when present
    try:
        # Handle any leading log lines before JSON object
        idx = out.find("{")
        if idx != -1:
            parsed = json.loads(out[idx:])
            if isinstance(parsed, dict) and "response" in parsed:
                return str(parsed["response"] or "").strip()
    except Exception:
        pass
    return out


def test_gemini_cli_auth(model: str = "gemini-2.5-flash") -> dict[str, Any]:
    reply = run_gemini_cli_prompt(
        "Reply with exactly two words: OAUTH READY",
        model=model,
        timeout_sec=45,
    )
    st = get_gemini_cli_status()
    return {
        "ok": True,
        "email": st.get("email") or "Google Account",
        "reply": reply[:120],
    }
