from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import db
from app.integrations import nine_router
from app.main import app


class NineRouterUnitTests(unittest.TestCase):
    def test_normalize_url(self):
        self.assertEqual(
            nine_router.normalize_nine_router_url("https://my-9router.onrender.com/dashboard/quota/"),
            "https://my-9router.onrender.com",
        )
        self.assertEqual(
            nine_router.normalize_nine_router_url("my-9router.onrender.com/v1"),
            "https://my-9router.onrender.com",
        )
        with self.assertRaises(ValueError):
            nine_router.normalize_nine_router_url("ftp://bad-scheme.example")

    def test_parse_codex_quotas(self):
        plan, quotas, msg = nine_router.parse_9router_quotas(
            "codex",
            {
                "plan": "plus",
                "quotas": {
                    "session": {"used": 35, "total": 100, "remaining": 65, "resetAt": "2026-12-14T08:00:00Z"},
                    "weekly": {"used": 80, "total": 100, "remaining": 20, "resetAt": "2026-12-20T00:00:00Z"},
                },
            },
        )
        self.assertEqual(plan, "plus")
        self.assertEqual(msg, "")
        self.assertEqual(len(quotas), 2)
        self.assertEqual(quotas[0]["name"], "5h")
        self.assertEqual(quotas[0]["remaining_pct"], 65)
        self.assertEqual(quotas[1]["name"], "Tuần")
        self.assertEqual(quotas[1]["remaining_pct"], 20)

    def test_parse_antigravity_family_collapse(self):
        plan, quotas, _ = nine_router.parse_9router_quotas(
            "antigravity",
            {
                "plan": "Google AI Pro",
                "quotas": {
                    "gemini-3-pro": {"used": 400, "total": 1000, "resetAt": "2026-12-14T10:00:00Z"},
                    "gemini-3-flash": {"used": 100, "total": 1000, "resetAt": "2026-12-14T10:00:00Z"},
                    "claude-sonnet-4": {"used": 800, "total": 1000, "resetAt": "2026-12-14T12:00:00Z"},
                },
            },
        )
        self.assertEqual(plan, "Google AI Pro")
        by_name = {q["name"]: q for q in quotas}
        self.assertEqual(by_name["Gemini"]["remaining_pct"], 60)
        self.assertEqual(by_name["Claude / GPT"]["remaining_pct"], 20)

    def test_renewal_meta_states(self):
        today = date(2026, 12, 14)
        self.assertEqual(nine_router.compute_renewal_meta("2026-12-12", 3, today)["renewal_state"], "overdue")
        self.assertEqual(nine_router.compute_renewal_meta("2026-12-14", 3, today)["renewal_state"], "today")
        self.assertEqual(nine_router.compute_renewal_meta("2026-12-17", 3, today)["renewal_state"], "soon")
        self.assertEqual(nine_router.compute_renewal_meta("2026-12-25", 3, today)["renewal_state"], "ok")
        self.assertEqual(nine_router.compute_renewal_meta("", 3, today)["renewal_state"], "unset")


class AiAccountsApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db_path = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "test_ai_accounts.db"
        db.init_db()
        self.client = TestClient(app)

    def tearDown(self):
        db.DB_PATH = self._old_db_path
        self._tmp.cleanup()

    def test_manual_crud_and_month_end_renewal(self):
        r = self.client.post(
            "/api/ai-accounts",
            json={
                "provider": "antigravity",
                "label": "Antigravity chính",
                "email": "dev@example.com",
                "plan_name": "Pro",
                "renewal_date": "2026-01-31",
                "billing_cycle": "monthly",
                "cost_amount": 19.99,
                "cost_currency": "USD",
                "notes": "Visa 4242",
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        acc = r.json()["account"]
        self.assertEqual(acc["provider_label"], "Antigravity")
        self.assertEqual(acc["renewal_date"], "2026-01-31")

        # Advance +1 month from Jan 31 -> Feb 28
        r_ren = self.client.post(f"/api/ai-accounts/{acc['id']}/renew")
        self.assertEqual(r_ren.status_code, 200)
        self.assertEqual(r_ren.json()["account"]["renewal_date"], "2026-02-28")

        # Update notes and cost
        r_upd = self.client.patch(
            f"/api/ai-accounts/{acc['id']}",
            json={"cost_amount": 20, "notes": "Updated"},
        )
        self.assertEqual(r_upd.status_code, 200)
        self.assertEqual(r_upd.json()["account"]["notes"], "Updated")
        self.assertEqual(r_upd.json()["summary"]["monthly_usd"], 20.0)

        # Delete
        r_del = self.client.delete(f"/api/ai-accounts/{acc['id']}")
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json()["summary"]["total"], 0)

    def test_9router_sync_preserves_renewal_and_masks_password(self):
        fake_sync_result = {
            "base_url": "https://my-9router.onrender.com",
            "total_connections": 2,
            "errors": [],
            "items": [
                {
                    "external_id": "conn-codex-1",
                    "provider": "codex",
                    "label": "codex-main@example.com",
                    "email": "codex-main@example.com",
                    "plan_name": "plus",
                    "status": "active",
                    "quotas": [
                        {"key": "session", "name": "5h", "remaining_pct": 82, "used_pct": 18, "used": 18, "total": 100, "reset_at": None, "unlimited": False},
                        {"key": "weekly", "name": "Tuần", "remaining_pct": 54, "used_pct": 46, "used": 46, "total": 100, "reset_at": None, "unlimited": False},
                    ],
                    "usage_message": "",
                },
                {
                    "external_id": "conn-agy-1",
                    "provider": "antigravity",
                    "label": "agy-pro@example.com",
                    "email": "agy-pro@example.com",
                    "plan_name": "Pro",
                    "status": "active",
                    "quotas": [
                        {"key": "gemini_session", "name": "Gemini 5h", "remaining_pct": 90, "used_pct": 10, "used": 100, "total": 1000, "reset_at": None, "unlimited": False},
                    ],
                    "usage_message": "",
                },
            ],
        }

        with patch("app.integrations.nine_router.sync_from_nine_router", return_value=fake_sync_result) as mocked:
            r1 = self.client.post(
                "/api/ai-accounts/sync-9router",
                json={"url": "https://my-9router.onrender.com/dashboard", "password": "super-secret-pass", "alert_days": 5},
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            body1 = r1.json()
            self.assertEqual(body1["synced_count"], 2)
            self.assertEqual(body1["config"]["nine_router_url"], "https://my-9router.onrender.com")
            self.assertTrue(body1["config"]["has_nine_router_password"])
            mocked.assert_called_once()

        # Verify password is masked in /api/settings and preserved when blank is saved
        s_get = self.client.get("/api/settings").json()
        self.assertEqual(s_get["nine_router_password"], "")
        self.assertTrue(s_get["has_nine_router_password"])
        self.assertEqual(s_get["nine_router_url"], "https://my-9router.onrender.com")

        self.client.post("/api/settings", json={"nine_router_password": "", "ai_renewal_alert_days": 4})
        self.assertEqual(db.get_settings()["nine_router_password"], "super-secret-pass")

        # User sets renewal_date + cost on the synced Codex account
        codex_acc = next(a for a in body1["accounts"] if a["provider"] == "codex")
        self.client.patch(
            f"/api/ai-accounts/{codex_acc['id']}",
            json={"renewal_date": "2026-12-28", "cost_amount": 20, "cost_currency": "USD", "notes": "Main seat"},
        )

        # Second sync updates quota % while preserving renewal_date, cost, and notes
        fake_sync_result["items"][0]["quotas"][0]["remaining_pct"] = 41
        with patch("app.integrations.nine_router.sync_from_nine_router", return_value=fake_sync_result):
            r2 = self.client.post("/api/ai-accounts/sync-9router", json={})
            self.assertEqual(r2.status_code, 200, r2.text)
            codex_after = next(a for a in r2.json()["accounts"] if a["provider"] == "codex")
            self.assertEqual(codex_after["quotas"][0]["remaining_pct"], 41)
            self.assertEqual(codex_after["renewal_date"], "2026-12-28")
            self.assertEqual(codex_after["cost_amount"], 20.0)
            self.assertEqual(codex_after["notes"], "Main seat")


if __name__ == "__main__":
    unittest.main()
