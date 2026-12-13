"""Multi-provider AI key pool with round-robin rotation and per-key cooldown failover."""
from __future__ import annotations

import hashlib
import re
import time
from threading import Lock
from typing import Any

import httpx

_lock = Lock()
_rr_cursor: dict[str, int] = {"gemini": 0, "openrouter": 0}
_cooldown_until: dict[str, float] = {}


def parse_key_pool(raw: str | None) -> list[tuple[str, str]]:
    """
    Parse comma/newline-separated keys. Supports optional `label:key` entries
    (e.g. `vitrannhat:AQ.Ab8RN6...`) as well as bare keys (`sk-or-v1-...`).
    Returns deduplicated list of (label, secret_key).
    """
    if not raw:
        return []
    tokens = [t.strip() for t in re.split(r"[\r\n,]+", str(raw)) if t.strip()]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for idx, tok in enumerate(tokens, 1):
        label = f"#{idx}"
        key = tok
        if ":" in tok:
            left, right = tok.split(":", 1)
            left_s, right_s = left.strip(), right.strip()
            if left_s and right_s and " " not in left_s and left_s.lower() not in ("http", "https"):
                label, key = left_s, right_s
        if len(key) < 8 or key in seen:
            continue
        seen.add(key)
        out.append((label, key))
    return out


def _fingerprint(provider: str, key: str) -> str:
    return f"{provider}:{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def _set_cooldown(provider: str, key: str, seconds: float) -> None:
    fp = _fingerprint(provider, key)
    with _lock:
        _cooldown_until[fp] = time.monotonic() + seconds


def _ordered_candidates(provider: str, entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if not entries:
        return []
    now = time.monotonic()
    with _lock:
        start = _rr_cursor.get(provider, 0) % len(entries)
        _rr_cursor[provider] = (start + 1) % len(entries)
        rotated = entries[start:] + entries[:start]
        ready = [e for e in rotated if _cooldown_until.get(_fingerprint(provider, e[1]), 0.0) <= now]
        cooling = sorted(
            [e for e in rotated if _cooldown_until.get(_fingerprint(provider, e[1]), 0.0) > now],
            key=lambda e: _cooldown_until.get(_fingerprint(provider, e[1]), 0.0),
        )
    # Try ready keys first; if every key is cooling, try only the soonest-expiring one.
    return ready if ready else cooling[:1]


def _call_gemini(
    client: httpx.Client,
    key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = True,
) -> tuple[int, str, str]:
    gen_cfg: dict[str, Any] = {"temperature": 0.5}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = client.post(
        url,
        params={"key": key},
        json={
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        },
    )
    if resp.status_code != 200:
        return resp.status_code, "", resp.text[:240]
    data = resp.json()
    parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts") or []
    text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
    if not text:
        text = "".join(str(p.get("text") or "") for p in parts).strip()
    return 200, text, ""


def _call_openai_compat(
    client: httpx.Client,
    url: str,
    key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = True,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.5,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    resp = client.post(url, headers=headers, json=body)
    if resp.status_code == 400 and json_mode and "response_format" in resp.text:
        body.pop("response_format", None)
        resp = client.post(url, headers=headers, json=body)
    if resp.status_code != 200:
        return resp.status_code, "", resp.text[:240]
    data = resp.json()
    text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    used_model = str(data.get("model") or model)
    return 200, text, used_model


def complete_with_pool(
    settings: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = True,
) -> tuple[str, str, str]:
    """
    Execute a text completion rotating across configured Gemini keys, OpenRouter keys, and Groq.
    Returns (content_text, provider_label, model_name). Raises RuntimeError if all providers fail.
    """
    gemini_raw = (settings.get("gemini_api_keys") or "").strip() or (settings.get("gemini_api_key") or "").strip()
    gemini_entries = parse_key_pool(gemini_raw)
    gemini_model = (settings.get("gemini_text_model") or "gemini-3-flash-preview").strip() or "gemini-3-flash-preview"

    openrouter_entries = parse_key_pool(settings.get("openrouter_api_keys") or "")
    openrouter_model = (settings.get("openrouter_model") or "openrouter/free").strip() or "openrouter/free"

    groq_entries = parse_key_pool(settings.get("groq_api_key") or "")
    groq_model = (settings.get("groq_model") or "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"

    if not gemini_entries and not openrouter_entries and not groq_entries:
        raise ValueError("Chưa cấu hình API Key AI (Gemini / OpenRouter / Groq). Vào Cài đặt → AI Tối ưu kịch bản để nhập key.")

    errors: list[str] = []
    with httpx.Client(timeout=40.0) as client:
        # 1. Gemini Key Pool (round-robin + automatic failover)
        for label, key in _ordered_candidates("gemini", gemini_entries):
            try:
                status, text, err = _call_gemini(client, key, gemini_model, system_prompt, user_prompt, json_mode=json_mode)
                if status == 200 and text:
                    return text, f"Gemini ({label})", gemini_model
                if status == 429:
                    _set_cooldown("gemini", key, 300)
                elif status in (401, 403):
                    _set_cooldown("gemini", key, 1800)
                else:
                    _set_cooldown("gemini", key, 60)
                errors.append(f"Gemini[{label}]: HTTP {status}")
            except Exception as exc:
                _set_cooldown("gemini", key, 60)
                errors.append(f"Gemini[{label}]: {type(exc).__name__}")

        # 2. OpenRouter Key Pool (round-robin + automatic failover)
        for label, key in _ordered_candidates("openrouter", openrouter_entries):
            try:
                status, text, info = _call_openai_compat(
                    client,
                    "https://openrouter.ai/api/v1/chat/completions",
                    key,
                    openrouter_model,
                    system_prompt,
                    user_prompt,
                    json_mode=json_mode,
                    extra_headers={"HTTP-Referer": "https://videogen-studio.onrender.com", "X-Title": "VideoGen Studio"},
                )
                if status == 200 and text:
                    return text, f"OpenRouter ({label})", info or openrouter_model
                if status == 429:
                    _set_cooldown("openrouter", key, 300)
                elif status in (401, 402, 403):
                    _set_cooldown("openrouter", key, 1800)
                else:
                    _set_cooldown("openrouter", key, 60)
                errors.append(f"OpenRouter[{label}]: HTTP {status}")
            except Exception as exc:
                _set_cooldown("openrouter", key, 60)
                errors.append(f"OpenRouter[{label}]: {type(exc).__name__}")

        # 3. Groq fallback (if configured)
        for label, key in _ordered_candidates("groq", groq_entries):
            try:
                status, text, info = _call_openai_compat(
                    client,
                    "https://api.groq.com/openai/v1/chat/completions",
                    key,
                    groq_model,
                    system_prompt,
                    user_prompt,
                    json_mode=json_mode,
                )
                if status == 200 and text:
                    return text, f"Groq ({label})", info or groq_model
                if status == 429:
                    _set_cooldown("groq", key, 300)
                elif status in (401, 403):
                    _set_cooldown("groq", key, 1800)
                else:
                    _set_cooldown("groq", key, 60)
                errors.append(f"Groq[{label}]: HTTP {status}")
            except Exception as exc:
                _set_cooldown("groq", key, 60)
                errors.append(f"Groq[{label}]: {type(exc).__name__}")

    raise RuntimeError("Tất cả key AI đều lỗi/bận: " + "; ".join(errors[:6]))
