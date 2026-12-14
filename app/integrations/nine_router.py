"""9Router dashboard API client & AI coding account renewal helpers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

VN_TZ = timezone(timedelta(hours=7))

PROVIDER_LABELS: dict[str, str] = {
    "codex": "OpenAI Codex",
    "antigravity": "Antigravity",
    "claude": "Claude Code",
    "claude-code": "Claude Code",
    "cursor": "Cursor",
    "github": "GitHub Copilot",
    "copilot": "GitHub Copilot",
    "gemini-cli": "Gemini CLI",
    "google-ai-plan": "Google AI Plan",
    "kiro": "Kiro",
    "openrouter": "OpenRouter",
    "openai": "OpenAI API",
    "anthropic": "Anthropic API",
    "glm": "GLM Coding",
    "minimax": "MiniMax",
    "kimi": "Kimi",
    "deepseek": "DeepSeek",
    "grok-cli": "Grok CLI",
    "zed": "Zed",
    "other": "Khác",
}

CODEX_WINDOW_LABELS: dict[str, str] = {
    "session": "5h",
    "weekly": "Tuần",
    "review_session": "Review 5h",
    "review_weekly": "Review tuần",
    "spark_session": "Spark 5h",
    "spark_weekly": "Spark tuần",
}

GENERIC_WINDOW_LABELS: dict[str, str] = {
    "session": "5h",
    "five_hour": "5h",
    "5h": "5h",
    "daily": "Ngày",
    "weekly": "Tuần",
    "seven_day": "Tuần",
    "7d": "Tuần",
    "monthly": "Tháng",
    "gemini_session": "Gemini 5h",
    "gemini_weekly": "Gemini tuần",
    "claude_gpt_session": "Claude/GPT 5h",
    "claude_gpt_weekly": "Claude/GPT tuần",
    "gemini_argon_session": "Argon 5h",
    "gemini_argon_weekly": "Argon tuần",
}


def normalize_nine_router_url(raw_url: str) -> str:
    """Normalize a 9Router base URL (strips /dashboard, /v1, /api, trailing slashes)."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL 9Router không hợp lệ (ví dụ: https://my-9router.onrender.com).")
    path = parsed.path.rstrip("/")
    for suffix in ("/dashboard/quota", "/dashboard/usage", "/dashboard/providers", "/dashboard", "/v1", "/api"):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)]
            break
    base = f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")
    return base


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or isinstance(val, bool):
            return default
        return float(val)
    except Exception:
        return default


def _calc_remaining_pct(q: dict[str, Any]) -> int:
    if q.get("unlimited") is True:
        return 100
    if q.get("remainingPercentage") is not None:
        return max(0, min(100, round(_to_float(q["remainingPercentage"]))))
    if q.get("remaining_pct") is not None:
        return max(0, min(100, round(_to_float(q["remaining_pct"]))))
    if q.get("percentage") is not None:
        pct = _to_float(q["percentage"])
        if q.get("percentageIsUsed") is True:
            pct = 100.0 - pct
        return max(0, min(100, round(pct)))
    total = _to_float(q.get("total"), 0.0)
    used = _to_float(q.get("used"), 0.0)
    if total > 0:
        rem = max(0.0, total - max(0.0, used))
        return max(0, min(100, round((rem / total) * 100.0)))
    if q.get("remaining") is not None:
        rem_val = _to_float(q.get("remaining"), 0.0)
        if 0.0 <= rem_val <= 100.0 and used == 0.0:
            return max(0, min(100, round(rem_val)))
    return 0


def _make_quota_row(key: str, label: str, q: dict[str, Any]) -> dict[str, Any]:
    unlimited = bool(q.get("unlimited"))
    rem_pct = _calc_remaining_pct(q)
    used_pct = 0 if unlimited else max(0, min(100, 100 - rem_pct))
    reset_at = q.get("resetAt") or q.get("reset_at") or q.get("resetTime") or None
    return {
        "key": key,
        "name": label,
        "remaining_pct": rem_pct,
        "used_pct": used_pct,
        "used": _to_float(q.get("used"), 0.0),
        "total": _to_float(q.get("total"), 0.0),
        "reset_at": str(reset_at) if reset_at else None,
        "unlimited": unlimited,
    }


def parse_9router_quotas(provider: str, usage_data: dict[str, Any] | None) -> tuple[str, list[dict[str, Any]], str]:
    """
    Normalize 9Router GET /api/usage/<connectionId> response into:
      (plan_name, quotas_list, message)
    """
    if not isinstance(usage_data, dict):
        return "", [], ""

    raw_plan = str(usage_data.get("plan") or "").strip()
    sub_info = usage_data.get("subscriptionInfo")
    if isinstance(sub_info, dict):
        paid_name = str((sub_info.get("paidTier") or {}).get("name") or "").strip()
        cur_name = str((sub_info.get("currentTier") or {}).get("name") or "").strip()
        if paid_name and paid_name.lower() not in ("unknown", "none", "null"):
            raw_plan = paid_name
        elif (not raw_plan or raw_plan.lower() in ("unknown", "none", "null")) and cur_name:
            raw_plan = cur_name
    plan_name = "" if raw_plan.lower() in ("", "unknown", "none", "null") else raw_plan
    msg = str(usage_data.get("error") or usage_data.get("message") or "").strip()

    raw_quotas = usage_data.get("quotas")
    if not raw_quotas:
        return plan_name, [], msg

    prov = (provider or "").strip().lower()
    rows: list[dict[str, Any]] = []

    if isinstance(raw_quotas, list):
        for idx, item in enumerate(raw_quotas):
            if not isinstance(item, dict):
                continue
            k = str(item.get("key") or item.get("modelKey") or item.get("name") or f"q{idx}")
            lbl = str(item.get("displayName") or item.get("name") or GENERIC_WINDOW_LABELS.get(k, k))
            rows.append(_make_quota_row(k, lbl, item))
        return plan_name, rows, msg

    if not isinstance(raw_quotas, dict):
        return plan_name, [], msg

    entries = [(str(k), v) for k, v in raw_quotas.items() if isinstance(v, dict)]
    if not entries:
        return plan_name, [], msg

    if prov == "codex":
        for k, q in entries:
            lbl = str(q.get("displayName") or CODEX_WINDOW_LABELS.get(k, k.replace("_", " ").title()))
            rows.append(_make_quota_row(k, lbl, q))
        return plan_name, rows, msg

    if prov == "antigravity":
        summary_order = [
            "gemini_session",
            "gemini_weekly",
            "claude_gpt_session",
            "claude_gpt_weekly",
            "gemini_argon_session",
            "gemini_argon_weekly",
        ]
        summary_found = [(k, raw_quotas[k]) for k in summary_order if isinstance(raw_quotas.get(k), dict)]
        if summary_found:
            for k, q in summary_found:
                lbl = str(q.get("displayName") or GENERIC_WINDOW_LABELS.get(k, k))
                rows.append(_make_quota_row(k, lbl, q))
            return plan_name, rows, msg

        # Collapse per-model buckets into clean family rows (lowest remaining % wins)
        groups: dict[str, list[tuple[str, dict[str, Any]]]] = {
            "Gemini": [],
            "Claude / GPT": [],
            "Image": [],
            "Khác": [],
        }
        for k, q in entries:
            kl = k.lower()
            if "image" in kl:
                groups["Image"].append((k, q))
            elif kl.startswith("gemini"):
                groups["Gemini"].append((k, q))
            elif kl.startswith(("claude", "gpt")):
                groups["Claude / GPT"].append((k, q))
            else:
                groups["Khác"].append((k, q))
        for group_label, items in groups.items():
            if not items:
                continue
            worst_k, worst_q = min(items, key=lambda kv: _calc_remaining_pct(kv[1]))
            rows.append(_make_quota_row(worst_k, group_label, worst_q))
        return plan_name, rows, msg

    for k, q in entries:
        lbl = str(q.get("displayName") or GENERIC_WINDOW_LABELS.get(k.lower(), k.replace("_", " ").replace("-", " ").title()))
        rows.append(_make_quota_row(k, lbl, q))
    return plan_name, rows, msg


def _connection_label(conn: dict[str, Any]) -> str:
    for field in ("name", "email", "displayName"):
        val = str(conn.get(field) or "").strip()
        if val:
            return val
    prov = str(conn.get("provider") or "account").strip()
    cid = str(conn.get("id") or "")[:6]
    return f"{PROVIDER_LABELS.get(prov.lower(), prov)} ({cid})" if cid else prov


def _fetch_single_usage(
    base_url: str,
    cookies: dict[str, str],
    conn: dict[str, Any],
    force_refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    cid = str(conn.get("id") or "").strip()
    if not cid:
        return conn, None, "Thiếu connection ID"
    url = f"{base_url}/api/usage/{cid}"
    params = {"force": "1"} if force_refresh else None
    try:
        with httpx.Client(cookies=cookies, timeout=20.0, follow_redirects=True) as client:
            resp = client.get(url, params=params)
        if resp.status_code == 401:
            try:
                body = resp.json()
                return conn, body, str(body.get("error") or "Token hết hạn — cần đăng nhập lại trong 9Router")
            except Exception:
                return conn, None, "Token hết hạn — cần đăng nhập lại trong 9Router"
        if resp.status_code >= 400:
            return conn, None, f"9Router usage HTTP {resp.status_code}"
        data = resp.json()
        return conn, data if isinstance(data, dict) else None, ""
    except httpx.TimeoutException:
        return conn, None, "Quá thời gian chờ lấy quota"
    except Exception as exc:
        return conn, None, f"Lỗi lấy quota: {exc}"


def sync_from_nine_router(
    raw_url: str,
    password: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Authenticate against a 9Router dashboard instance, list all provider
    connections, and fetch live quota snapshots for each connection.
    """
    base_url = normalize_nine_router_url(raw_url)
    if not base_url:
        raise ValueError("Chưa nhập URL 9Router.")
    pwd = (password or "").strip()
    if not pwd:
        raise ValueError("Chưa nhập mật khẩu dashboard 9Router.")

    try:
        with httpx.Client(timeout=30.0, follow_redirects=True) as client:
            login_resp = client.post(
                f"{base_url}/api/auth/login",
                json={"password": pwd},
            )
            if login_resp.status_code == 401:
                raise RuntimeError("Sai mật khẩu dashboard 9Router.")
            if login_resp.status_code == 403:
                try:
                    err = login_resp.json().get("error") or ""
                except Exception:
                    err = ""
                raise RuntimeError(
                    err or "9Router từ chối đăng nhập (kiểm tra INITIAL_PASSWORD đã đổi khỏi 123456 chưa)."
                )
            if login_resp.status_code == 429:
                raise RuntimeError("9Router tạm khóa đăng nhập do nhập sai nhiều lần. Vui lòng thử lại sau.")
            if login_resp.status_code >= 400:
                raise RuntimeError(f"Đăng nhập 9Router thất bại (HTTP {login_resp.status_code}).")

            auth_cookies = dict(client.cookies)
            prov_resp = client.get(f"{base_url}/api/providers")
            if prov_resp.status_code == 401:
                raise RuntimeError("Phiên đăng nhập 9Router không hợp lệ (HTTP 401).")
            if prov_resp.status_code >= 400:
                raise RuntimeError(f"Không lấy được danh sách providers từ 9Router (HTTP {prov_resp.status_code}).")
            prov_payload = prov_resp.json()
    except httpx.TimeoutException:
        raise RuntimeError(
            "Kết nối tới 9Router bị timeout (nếu 9Router trên Render vừa ngủ dậy, hãy bấm Đồng bộ lại sau vài giây)."
        )
    except httpx.RequestError as exc:
        raise RuntimeError(f"Không kết nối được tới 9Router ({base_url}): {exc}")

    connections = prov_payload.get("connections") if isinstance(prov_payload, dict) else []
    if not isinstance(connections, list):
        connections = []

    results: list[dict[str, Any]] = []
    errors: list[str] = []

    if connections:
        max_workers = min(4, len(connections))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(_fetch_single_usage, base_url, auth_cookies, conn, force_refresh)
                for conn in connections
                if isinstance(conn, dict)
            ]
            for fut in as_completed(futs):
                conn, usage_data, fetch_err = fut.result()
                provider = str(conn.get("provider") or "other").strip().lower()
                cid = str(conn.get("id") or "").strip()
                if not cid:
                    continue
                is_active = conn.get("isActive", True) is not False
                plan_name, quotas, msg = parse_9router_quotas(provider, usage_data)
                if fetch_err and not msg:
                    msg = fetch_err
                if not plan_name:
                    psd = conn.get("providerSpecificData") or {}
                    if isinstance(psd, dict):
                        p_hint = str(psd.get("plan") or psd.get("tier") or psd.get("subscriptionPlan") or "").strip()
                        if p_hint.lower() not in ("", "unknown", "none"):
                            plan_name = p_hint

                status = "active" if is_active else "inactive"
                if conn.get("lastError") and not quotas and not msg:
                    msg = str(conn.get("lastError"))[:180]
                if fetch_err and ("hết hạn" in fetch_err.lower() or "401" in fetch_err):
                    status = "error"
                    errors.append(f"{_connection_label(conn)}: {fetch_err}")

                results.append(
                    {
                        "external_id": cid,
                        "provider": provider,
                        "label": _connection_label(conn),
                        "email": str(conn.get("email") or "").strip(),
                        "plan_name": plan_name,
                        "status": status,
                        "quotas": quotas,
                        "usage_message": msg,
                    }
                )

    return {
        "base_url": base_url,
        "total_connections": len(connections),
        "items": results,
        "errors": errors,
    }


def compute_renewal_meta(
    renewal_date: str | None,
    alert_days: int = 3,
    today: date | None = None,
) -> dict[str, Any]:
    raw = (renewal_date or "").strip()
    if not raw:
        return {
            "days_left": None,
            "renewal_state": "unset",
            "renewal_label": "Chưa đặt ngày",
            "renewal_date_display": "—",
        }
    try:
        target = date.fromisoformat(raw)
    except ValueError:
        return {
            "days_left": None,
            "renewal_state": "unset",
            "renewal_label": "Ngày không hợp lệ",
            "renewal_date_display": raw,
        }

    ref_today = today or datetime.now(VN_TZ).date()
    days_left = (target - ref_today).days
    disp = target.strftime("%d/%m/%Y")
    if days_left < 0:
        state = "overdue"
        label = f"Quá hạn {abs(days_left)} ngày"
    elif days_left == 0:
        state = "today"
        label = "Gia hạn hôm nay"
    elif days_left <= max(0, int(alert_days)):
        state = "soon"
        label = f"Còn {days_left} ngày"
    else:
        state = "ok"
        label = f"Còn {days_left} ngày"

    return {
        "days_left": days_left,
        "renewal_state": state,
        "renewal_label": label,
        "renewal_date_display": disp,
    }


def decorate_ai_account(acc: dict[str, Any], alert_days: int = 3, today: date | None = None) -> dict[str, Any]:
    out = dict(acc)
    meta = compute_renewal_meta(out.get("renewal_date"), alert_days=alert_days, today=today)
    out.update(meta)
    prov = (out.get("provider") or "other").lower()
    out["provider_label"] = PROVIDER_LABELS.get(prov, prov.replace("-", " ").title())
    cost = _to_float(out.get("cost_amount"), 0.0)
    cycle = (out.get("billing_cycle") or "monthly").lower()
    if cycle == "yearly":
        monthly_eq = cost / 12.0
    elif cycle == "quarterly":
        monthly_eq = cost / 3.0
    elif cycle == "none":
        monthly_eq = 0.0
    else:
        monthly_eq = cost
    out["monthly_cost_equiv"] = round(monthly_eq, 2)
    quotas = out.get("quotas") or []
    measured = [q for q in quotas if isinstance(q, dict) and not q.get("unlimited")]
    out["min_remaining_pct"] = (
        min((int(q.get("remaining_pct", 100)) for q in measured), default=None)
        if measured
        else None
    )
    return out


def summarize_ai_accounts(accounts: list[dict[str, Any]]) -> dict[str, Any]:
    monthly_usd = 0.0
    monthly_vnd = 0.0
    expiring_soon = 0
    overdue = 0
    low_quota = 0
    for a in accounts:
        st = a.get("renewal_state")
        if st == "overdue":
            overdue += 1
        elif st in ("today", "soon"):
            expiring_soon += 1
        if a.get("status") != "inactive":
            cur = (a.get("cost_currency") or "USD").upper()
            meq = _to_float(a.get("monthly_cost_equiv"), 0.0)
            if cur == "VND":
                monthly_vnd += meq
            else:
                monthly_usd += meq
        min_rem = a.get("min_remaining_pct")
        if isinstance(min_rem, int) and min_rem <= 20:
            low_quota += 1
    return {
        "total": len(accounts),
        "active": sum(1 for a in accounts if a.get("status") != "inactive"),
        "overdue": overdue,
        "expiring_soon": expiring_soon,
        "low_quota": low_quota,
        "monthly_usd": round(monthly_usd, 2),
        "monthly_vnd": round(monthly_vnd),
    }


def build_renewal_notification_text(accounts: list[dict[str, Any]], alert_days: int = 3) -> str:
    due = [a for a in accounts if a.get("renewal_state") in ("overdue", "today", "soon")]
    due.sort(key=lambda a: a.get("days_left") if a.get("days_left") is not None else 9999)
    lines = ["📋 Tài khoản AI Coding — Lịch gia hạn:"]
    if not due:
        lines.append(f"• Không có tài khoản nào cần gia hạn trong {alert_days} ngày tới ({len(accounts)} tài khoản đang theo dõi).")
        return "\n".join(lines)

    for a in due:
        cost = _to_float(a.get("cost_amount"), 0.0)
        cur = (a.get("cost_currency") or "USD").upper()
        cost_str = ""
        if cost > 0:
            cost_str = f" · {int(cost):,}đ" if cur == "VND" else f" · ${cost:g}"
        plan_str = f" ({a['plan_name']})" if a.get("plan_name") else ""
        lines.append(
            f"• [{a.get('provider_label')}] {a.get('label')}{plan_str}: "
            f"{a.get('renewal_label')} ({a.get('renewal_date_display')}){cost_str}"
        )
    return "\n".join(lines)
