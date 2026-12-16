import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, muse
from app.main import app
from app.muse_qa import inspect_video


class CreativeViralBackendTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in [
            (db, "DB_PATH", Path(tmp.name) / "test.db"),
            (db, "IS_POSTGRES", False),
            (auth, "APP_AUTH_ENABLED", True),
        ]:
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        db.init_db()
        db.init_db()  # verify idempotent migrations
        self.admin = TestClient(app)
        self.client = TestClient(app)
        self.addCleanup(self.admin.close)
        self.addCleanup(self.client.close)
        self.admin.cookies.set(auth.SESSION_COOKIE, auth.issue_session_cookie("test"))
        self.admin.headers["X-Muse-Admin"] = "1"
        self.key = self.admin.post("/api/muse/manage/rotate").json()["key"]
        self.headers = {"X-API-Key": self.key}
        self.batch = db.create_batch("viral-test")["id"]

    def poll(self):
        with patch.object(muse, "_last_poll", 0):
            return self.client.get("/api/muse/has-jobs").json()

    def claim(self, batch_id: str, limit: int = 6):
        return self.client.post(
            "/api/muse/jobs/claim",
            headers=self.headers,
            json={"batch_id": batch_id, "limit": limit},
        )

    def send_result(self, claim_resp: dict, status: str, job_index: int = 0, **extra):
        payload = {
            "batch_id": claim_resp["batch_id"],
            "claim_id": claim_resp["claim_id"],
            "job_id": claim_resp["jobs"][job_index]["job_id"],
            "status": status,
            **extra,
        }
        return self.client.post("/api/muse/jobs/result", headers=self.headers, json=payload)

    def test_legacy_job_backward_compatible_claim_render_result(self):
        """AC 1 & AC 7: Legacy job without new fields claims/renders/results identically; creative_report not required."""
        r = self.admin.post(
            "/api/jobs",
            data={
                "batch_id": self.batch,
                "title": "Legacy Clip",
                "brief": "Beat one\n\nBeat two",
                "max_part_sec": 20,
                "source_provider": "muse_hook",
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        jid = r.json()["id"]

        poll = self.poll()
        self.assertTrue(poll["has_jobs"])
        claim = self.claim(poll["batch_id"]).json()
        self.assertTrue(claim["capabilities"]["creative_report"])
        item = claim["jobs"][0]
        self.assertEqual(item["job_id"], jid)
        self.assertEqual(item["result_schema_version"], 1)
        self.assertFalse(item["supports_creative_report"])
        self.assertEqual(item["duration_seconds"], 20)
        self.assertEqual(item["duration_mode"], "exact")
        self.assertEqual(item["creative_freedom"], "strict")
        self.assertEqual(item["source_clip_budget"], 2)
        self.assertEqual(item["regeneration_budget"], 0)
        self.assertFalse(item["allow_trim"])
        self.assertEqual([s["duration_seconds"] for s in item["segments"]], [10, 10])

        # Legacy Muse sends result WITHOUT creative_report and WITHOUT winner
        res = self.send_result(claim, "DONE", drive_file_id="legacyFile00001")
        self.assertEqual(res.status_code, 200, res.text)
        job = db.get_job(jid)
        self.assertEqual(job["status"], "PENDING_APPROVAL")
        self.assertEqual(job["parts"][0]["duration"], 20)
        self.assertNotIn("creative_report", job["qa_report"] or {})

    def test_range_duration_mode_and_qa_validation(self):
        """AC 2: duration_mode='range' accepts video within [min, max] and rejects out-of-range."""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("Requires FFmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            p24 = Path(tmp) / "v24.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error",
                    "-f", "lavfi", "-i", "color=blue:s=720x1280:r=24:d=24.8",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=24.8",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    str(p24),
                ],
                check=True,
                timeout=60,
            )
            # In-range [20, 30] -> PASS
            rep_ok, _ = inspect_video(p24, 30, duration_mode="range", duration_min=20, duration_max=30)
            self.assertEqual(rep_ok["technical_status"], "PASS")
            self.assertTrue(rep_ok["checks"]["Thời lượng"])

            # Out-of-range [10, 20] -> FAIL
            rep_hi, _ = inspect_video(p24, 20, duration_mode="range", duration_min=10, duration_max=20)
            self.assertEqual(rep_hi["technical_status"], "FAIL")
            self.assertFalse(rep_hi["checks"]["Thời lượng"])

            # Out-of-range [28, 35] -> FAIL
            rep_lo, _ = inspect_video(p24, 35, duration_mode="range", duration_min=28, duration_max=35)
            self.assertEqual(rep_lo["technical_status"], "FAIL")
            self.assertFalse(rep_lo["checks"]["Thời lượng"])

            # Legacy exact mode expecting 30s -> FAIL on 24.8s
            rep_exact, _ = inspect_video(p24, 30, duration_mode="exact")
            self.assertEqual(rep_exact["technical_status"], "FAIL")

    def test_quota_accounts_for_source_plus_regeneration_budget(self):
        """AC 3: source_clip_budget + regeneration_budget counted into quota; degrades regen or defers without cutting content."""
        # Create two jobs: each needs 3 source clips + 1 regen = 4 clips total
        for i in range(2):
            r = self.admin.post(
                "/api/intake/ideas",
                json={
                    "batch_id": self.batch,
                    "title": f"Task {i+1}",
                    "duration_seconds": 30,
                    "duration_mode": "range",
                    "duration_target_seconds": 26,
                    "duration_min_seconds": 20,
                    "duration_max_seconds": 30,
                    "source_clip_budget": 3,
                    "regeneration_budget": 1,
                    "allow_trim": True,
                    "creative_freedom": "balanced",
                    "segments": [
                        {"purpose": "hook", "target_seconds": 6, "min_seconds": 4, "max_seconds": 10, "prompt": "Hero leaps across rooftop"},
                        {"purpose": "escalation", "target_seconds": 9, "min_seconds": 6, "max_seconds": 10, "prompt": "Wind blows bridge away"},
                        {"purpose": "payoff", "target_seconds": 9, "min_seconds": 6, "max_seconds": 10, "prompt": "Hero lands using umbrella"},
                    ],
                },
            )
            self.assertEqual(r.status_code, 200, r.text)

        # With default clip_limit=6: Job 1 takes 4 clips (3+1). Remaining=2 < Job 2's 3 source clips -> only 1 job fits!
        poll1 = self.poll()
        self.assertTrue(poll1["has_jobs"])
        self.assertEqual(poll1["count"], 1)

        # Worker with limit=2 cannot fit even source_clip_budget=3 -> returns empty (never silently cuts content!)
        too_small = self.claim(poll1["batch_id"], limit=2).json()
        self.assertEqual(too_small["jobs"], [])

        # Worker with limit=3 on head job (src=3, regen=1): keeps src=3 intact, gracefully reduces regen to 0!
        tight = self.claim(poll1["batch_id"], limit=3).json()
        self.assertEqual(len(tight["jobs"]), 1)
        self.assertEqual(tight["jobs"][0]["source_clip_budget"], 3)
        self.assertEqual(tight["jobs"][0]["regeneration_budget"], 0)

        # Finish Job 1 -> Job 2 is now claimed with full limit=6 -> gets full src=3 + regen=1!
        self.send_result(tight, "DONE", drive_file_id="regenFile00001").raise_for_status()
        poll2 = self.poll()
        full = self.claim(poll2["batch_id"], limit=6).json()
        self.assertEqual(len(full["jobs"]), 1)
        self.assertEqual(full["jobs"][0]["source_clip_budget"], 3)
        self.assertEqual(full["jobs"][0]["regeneration_budget"], 1)

    def test_creative_freedom_flexible_beats_bibles_and_warnings(self):
        """AC 4 & AC 5: creative_freedom strict/balanced/high, flexible beats (not forced 10s), bibles, rights/warnings."""
        for mode in ("strict", "balanced", "high"):
            res = self.admin.post(
                "/api/intake/ideas",
                json={
                    "batch_id": self.batch,
                    "title": f"Freedom {mode}",
                    "duration_seconds": 30,
                    "duration_mode": "range",
                    "duration_target_seconds": 24,
                    "duration_min_seconds": 20,
                    "duration_max_seconds": 30,
                    "source_clip_budget": 3,
                    "regeneration_budget": 0,
                    "allow_trim": True,
                    "creative_freedom": mode,
                    "must_keep": ["nhân vật chính", "payoff cuối"],
                    "can_change": ["hook", "nhịp cắt"],
                    "avoid": ["cảnh tĩnh 3 giây đầu"],
                    "creative": {
                        "format": "character_task",
                        "audience_promise": "xem nhân vật giải quyết nhiệm vụ bất khả thi",
                        "market": "global",
                        "platform": "multi",
                        "language": "none",
                        "hook_type": "impossible",
                        "hook_text": None,
                        "open_loop": f"Liệu nhân vật {mode} có kịp không?",
                        "payoff": f"Cách giải quyết bất ngờ {mode}",
                        "share_reason": "khoảnh khắc cuối lạ",
                        "comment_prompt": None,
                        "loop_ending": True,
                    },
                    "character_bible": {
                        "name": "Tin Duck",
                        "fixed_appearance": "Small yellow rubber duck with tiny red cape",
                        "signature_colors": ["yellow", "red"],
                    },
                    "set_bible": {
                        "location": "Miniature sunlit kitchen counter",
                        "visual_style": "Macro photorealistic toy cinema",
                    },
                    "captions": {"enabled": True, "language": "en", "style": "bold_clean", "items": [{"start": 0.0, "end": 2.5, "text": "Can it survive?"}]},
                    "audio": {"music_mood": "playful tension", "music_asset_id": "track_01", "sfx": ["whoosh", "pop"]},
                    "rights": {"music_license": "unknown", "image_rights": "owned"},
                    "disclosure": {"ai_generated": True, "realistic": False, "platform_label_required": True},
                    "segments": [
                        {"purpose": "hook", "target_seconds": 6, "min_seconds": 4, "max_seconds": 10, "prompt": "Tin Duck stands inches from falling whisk", "camera": "macro push-in", "continuity": "same_scene"},
                        {"purpose": "escalation", "target_seconds": 9, "min_seconds": 6, "max_seconds": 10, "prompt": "Whisk slams down; Tin Duck rides butter slide", "audio_cue": "rising percussion", "continuity": "match_cut"},
                        {"purpose": "payoff", "target_seconds": 9, "min_seconds": 6, "max_seconds": 10, "prompt": "Duck flips spatula to catapult cleanly onto mug", "continuity": "same_scene"},
                    ],
                },
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()["jobs"][0]
            self.assertEqual(body["creative_freedom"], mode)
            # Unclear music rights warning triggered
            warn_codes = {w["code"] for w in body["validation_warnings"]}
            self.assertIn("UNCLEAR_MUSIC_RIGHTS", warn_codes)

        # Claim all 3 (each 3 source clips -> 2 fit in limit=6, then 1)
        poll1 = self.poll()
        c1 = self.claim(poll1["batch_id"], limit=6).json()
        self.assertEqual([j["creative_freedom"] for j in c1["jobs"]], ["strict", "balanced"])
        balanced = c1["jobs"][1]
        self.assertEqual(balanced["duration_target_seconds"], 24)
        self.assertEqual(balanced["duration_min_seconds"], 20)
        self.assertEqual(balanced["duration_max_seconds"], 30)
        self.assertEqual(balanced["must_keep"], ["nhân vật chính", "payoff cuối"])
        self.assertEqual(balanced["can_change"], ["hook", "nhịp cắt"])
        self.assertEqual(balanced["character_bible"]["name"], "Tin Duck")
        self.assertEqual(balanced["captions"]["render_engine"], "ffmpeg")
        self.assertTrue(balanced["disclosure"]["ai_generated"])
        # Flexible beats: target_seconds [6, 9, 9], NOT forced to 10s
        self.assertEqual([s["purpose"] for s in balanced["segments"]], ["hook", "escalation", "payoff"])
        self.assertEqual([s["target_seconds"] for s in balanced["segments"]], [6.0, 9.0, 9.0])
        self.assertEqual([s["min_seconds"] for s in balanced["segments"]], [4.0, 6.0, 6.0])
        self.assertEqual([s["max_seconds"] for s in balanced["segments"]], [10.0, 10.0, 10.0])

        # Finish first two, claim third ('high')
        for idx in range(2):
            self.send_result(c1, "DONE", job_index=idx, drive_file_id=f"freedomFile000{idx}").raise_for_status()
        poll2 = self.poll()
        c2 = self.claim(poll2["batch_id"], limit=6).json()
        self.assertEqual(c2["jobs"][0]["creative_freedom"], "high")

        # Validation warnings: bad beat order, too many actions, too long dialogue, engagement bait
        bad_warn_res = self.admin.post(
            "/api/intake/ideas",
            json={
                "batch_id": self.batch,
                "title": "Warning Checks",
                "duration_mode": "range",
                "duration_min_seconds": 20,
                "duration_max_seconds": 30,
                "creative": {
                    "format": "impossible_rule",
                    "comment_prompt": "Comment 1 and tag 3 friends right now!",
                },
                "segments": [
                    {
                        "purpose": "setup",
                        "target_seconds": 4,
                        "min_seconds": 3,
                        "max_seconds": 6,
                        "prompt": "He runs then jumps and then climbs after that kicks next flips finally lands.",
                        "dialogue": "This is way too many spoken words crammed inside a tiny four second video beat so the speaker cannot possibly finish talking on time.",
                    },
                    {
                        "purpose": "escalation",
                        "target_seconds": 8,
                        "min_seconds": 6,
                        "max_seconds": 10,
                        "prompt": "Ends without payoff",
                    },
                ],
            },
        )
        self.assertEqual(bad_warn_res.status_code, 200, bad_warn_res.text)
        codes = {w["code"] for w in bad_warn_res.json()["jobs"][0]["validation_warnings"]}
        self.assertIn("MISSING_FIRST_HOOK", codes)
        self.assertIn("MISSING_FINAL_PAYOFF", codes)
        self.assertIn("TOO_MANY_ACTIONS", codes)
        self.assertIn("DIALOGUE_TOO_LONG", codes)
        self.assertIn("ENGAGEMENT_BAIT", codes)

    def test_winner_required_only_for_competitive_format(self):
        """AC 6: Winner is required for fictional_versus, optional/null for non-versus formats."""
        r_non = self.admin.post(
            "/api/intake/ideas",
            json={
                "batch_id": self.batch,
                "title": "Non Versus Task",
                "brief": "Tiny robot builds a paper boat during rain.",
                "max_part_sec": 20,
                "creative": {"format": "character_task", "open_loop": "Will the paper boat float?", "payoff": "Boat sails away"},
            },
        )
        self.assertEqual(r_non.status_code, 200, r_non.text)
        jid_non = r_non.json()["jobs"][0]["id"]

        r_vs = self.admin.post(
            "/api/intake/ideas",
            json={
                "batch_id": self.batch,
                "title": "Versus Clash",
                "brief": "Ice Golem vs Lava Knight duel.",
                "max_part_sec": 20,
                "creative": {"format": "fictional_versus", "open_loop": "Who survives?", "payoff": "Lava Knight wins"},
            },
        )
        self.assertEqual(r_vs.status_code, 200, r_vs.text)

        poll = self.poll()
        claim = self.claim(poll["batch_id"]).json()
        self.assertFalse(claim["jobs"][0]["requires_winner"])
        self.assertTrue(claim["jobs"][1]["requires_winner"])

        # Non-versus succeeds with winner=None
        res_non = self.send_result(claim, "DONE", job_index=0, drive_file_id="nonVersusFile01", winner=None)
        self.assertEqual(res_non.status_code, 200, res_non.text)
        self.assertIsNone(db.get_job(jid_non)["winner"])

        # Versus rejects winner=None with 422, succeeds with winner="Lava Knight"
        res_vs_bad = self.send_result(claim, "DONE", job_index=1, drive_file_id="versusFile00001", winner=None)
        self.assertEqual(res_vs_bad.status_code, 422)
        res_vs_ok = self.send_result(claim, "DONE", job_index=1, drive_file_id="versusFile00001", winner="Lava Knight")
        self.assertEqual(res_vs_ok.status_code, 200, res_vs_ok.text)

        # Non-versus publish metadata does not force "Who Wins?"
        from app.integrations.publisher import build_english_metadata
        title, caption = build_english_metadata(
            job_title="Tiny Robot Boat",
            winner=None,
            part_index=1,
            total_parts=1,
            cta_text=None,
            creative={"format": "character_task", "open_loop": "Will the paper boat float?"},
        )
        self.assertNotIn("Who Wins", title)
        self.assertIn("Will the paper boat float?", caption)

    def test_memory_priority_nice_to_have_and_conflict_blocking(self):
        """Section E: priority/scope on memory rules, nice_to_have non-blocking, conflicts detected before queue."""
        r_must = self.admin.post(
            "/api/memory/rules",
            json={"topic": "VISUAL", "rule_text": "Keep subject sharp in center", "priority": "must", "scope": "style"},
        )
        self.assertEqual(r_must.status_code, 200)
        must_id = r_must.json()["rule"]["id"]
        self.assertEqual(r_must.json()["rule"]["priority"], "must")
        self.assertEqual(r_must.json()["rule"]["scope"], "style")

        r_nice = self.admin.post(
            "/api/memory/rules",
            json={"topic": "AUDIO", "rule_text": "Add gentle chime at ending", "priority": "nice_to_have", "scope": "audio"},
        )
        self.assertEqual(r_nice.status_code, 200)
        nice_id = r_nice.json()["rule"]["id"]

        # Create job, claim, violate nice_to_have while applying must -> memory_audit.all_passed MUST stay True!
        create_res = self.admin.post(
            "/api/jobs",
            data={"batch_id": self.batch, "title": "Priority Test", "brief": "Scene A", "max_part_sec": 10, "source_provider": "muse_hook"},
        )
        self.assertEqual(create_res.status_code, 200, create_res.text)
        jid = create_res.json()["id"]
        poll = self.poll()
        claim = self.claim(poll["batch_id"]).json()
        self.assertEqual(claim["jobs"][0]["memory_rules"][0]["priority"], "must")
        self.send_result(
            claim,
            "DONE",
            drive_file_id="prioFile000001",
            memory_checks=[
                {"id": must_id, "status": "APPLIED", "note": "Centered cleanly"},
                {"id": nice_id, "status": "VIOLATED", "note": "Skipped chime to preserve abrupt comedy payoff"},
            ],
        ).raise_for_status()
        audit = db.get_job(jid)["qa_report"]["memory_audit"]
        self.assertTrue(audit["all_passed"])
        self.assertEqual(audit["advisory_violated_ids"], [nice_id])

        # Now add two conflicting rules -> BE detects conflict before queueing new job (409)!
        r_c1 = self.admin.post(
            "/api/memory/rules",
            json={"topic": "PHYSICS", "rule_text": "Chuyển động nhanh hơn", "priority": "must", "scope": "style"},
        )
        r_c2 = self.admin.post(
            "/api/memory/rules",
            json={"topic": "PHYSICS", "rule_text": "Chuyển động chậm hơn", "priority": "must", "scope": "style"},
        )
        self.assertEqual(r_c1.status_code, 200)
        self.assertEqual(r_c2.status_code, 200)
        self.assertTrue(r_c2.json()["rule"]["conflict_flag"])
        conflicts = self.admin.get("/api/memory/conflicts").json()
        self.assertTrue(conflicts["has_conflicts"])

        blocked = self.admin.post(
            "/api/jobs",
            data={"batch_id": self.batch, "title": "Blocked Job", "brief": "Scene B", "max_part_sec": 10, "source_provider": "muse_hook"},
        )
        self.assertEqual(blocked.status_code, 409)

        # Deactivate one conflicting rule and clear flag on the other -> queueing succeeds again
        self.admin.patch(f"/api/memory/rules/{r_c2.json()['rule']['id']}", json={"active": False, "conflict_flag": False}).raise_for_status()
        self.admin.patch(f"/api/memory/rules/{r_c1.json()['rule']['id']}", json={"conflict_flag": False}).raise_for_status()
        unblocked = self.admin.post(
            "/api/jobs",
            data={"batch_id": self.batch, "title": "Unblocked Job", "brief": "Scene B", "max_part_sec": 10, "source_provider": "muse_hook"},
        )
        self.assertEqual(unblocked.status_code, 200, unblocked.text)

    def test_creative_report_publications_timeseries_analytics_and_feedback_loop(self):
        """AC 7 & AC 8: creative_report, publications, multi-snapshot analytics, beat drop-off, medians, and child feedback."""
        # Create two baseline jobs of the same format for honest median benchmarking
        base_ids = []
        for idx in range(2):
            r = self.admin.post(
                "/api/intake/ideas",
                json={
                    "batch_id": self.batch,
                    "title": f"Baseline {idx+1}",
                    "brief": f"Unique baseline story {idx+1}",
                    "max_part_sec": 24,
                    "duration_mode": "range",
                    "duration_min_seconds": 20,
                    "duration_max_seconds": 30,
                    "creative": {
                        "format": "character_task",
                        "open_loop": f"Unique question {idx+1}?",
                        "payoff": f"Unique outcome {idx+1}",
                    },
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            jid = r.json()["jobs"][0]["id"]
            base_ids.append(jid)
            self.admin.post(
                f"/api/jobs/{jid}/analytics",
                json={
                    "platform": "tiktok",
                    "account_id": "acc_main",
                    "window_label": "72h",
                    "views": 10000,
                    "avg_view_duration_sec": 18.0 + idx * 2.0,
                    "completion_rate": 42.0 + idx * 4.0,
                    "shares": 120,
                    "saves": 80,
                    "follows": 40,
                },
            ).raise_for_status()

        # Target job with creative_report beat_timings
        r_main = self.admin.post(
            "/api/intake/ideas",
            json={
                "batch_id": self.batch,
                "title": "Main Viral Test",
                "duration_seconds": 30,
                "duration_mode": "range",
                "duration_target_seconds": 25,
                "duration_min_seconds": 20,
                "duration_max_seconds": 30,
                "source_clip_budget": 3,
                "regeneration_budget": 1,
                "creative_freedom": "balanced",
                "disclosure": {"ai_generated": True, "realistic": False, "platform_label_required": True},
                "creative": {
                    "format": "character_task",
                    "hook_type": "impossible",
                    "open_loop": "Can a teacup hold a storm?",
                    "payoff": "Teacup freezes storm into snowglobe",
                },
                "segments": [
                    {"purpose": "hook", "target_seconds": 5, "min_seconds": 4, "max_seconds": 8, "prompt": "Storm cloud hovers over porcelain teacup"},
                    {"purpose": "escalation", "target_seconds": 10, "min_seconds": 7, "max_seconds": 10, "prompt": "Lightning arcs inside spinning tea"},
                    {"purpose": "payoff", "target_seconds": 9, "min_seconds": 6, "max_seconds": 10, "prompt": "Lid snaps shut turning storm into snowglobe"},
                ],
                "experiment_id": "exp_teacup",
                "variant_id": "A",
                "hypothesis": "Storm-in-teacup hook holds viewers past 5s",
            },
        )
        self.assertEqual(r_main.status_code, 200, r_main.text)
        main_id = r_main.json()["jobs"][0]["id"]

        # Duplicate template check: near-identical job triggers DUPLICATE_TEMPLATE_RISK warning
        r_dup = self.admin.post(
            "/api/intake/ideas",
            json={
                "batch_id": self.batch,
                "title": "Almost Same Teacup",
                "brief": "Same storm teacup",
                "max_part_sec": 25,
                "creative": {
                    "format": "character_task",
                    "hook_type": "impossible",
                    "open_loop": "Can a teacup hold a storm?",
                    "payoff": "Teacup freezes storm into snowglobe",
                },
            },
        )
        dup_codes = {w["code"] for w in r_dup.json()["jobs"][0]["validation_warnings"]}
        self.assertIn("DUPLICATE_TEMPLATE_RISK", dup_codes)
        self.admin.delete(f"/api/jobs/{r_dup.json()['jobs'][0]['id']}").raise_for_status()

        # Claim baseline + main? Delete baselines' queued state by marking APPROVED so only main is claimed
        for bid in base_ids:
            db.update_job(bid, status="APPROVED")

        poll = self.poll()
        claim = self.claim(poll["batch_id"]).json()
        self.assertEqual(claim["jobs"][0]["job_id"], main_id)
        self.assertEqual(claim["jobs"][0]["result_schema_version"], 2)
        self.assertTrue(claim["jobs"][0]["supports_creative_report"])
        self.assertEqual(claim["jobs"][0]["experiment_id"], "exp_teacup")
        self.assertEqual(claim["jobs"][0]["variant_id"], "A")

        # Send result WITH structured creative_report
        res = self.send_result(
            claim,
            "DONE",
            drive_file_id="teacupFile00001",
            creative_report={
                "actual_duration_seconds": 24.8,
                "source_clips_generated": 4,
                "source_clips_used": 3,
                "regenerations": 1,
                "rejected_reasons": ["first frame static"],
                "format": "character_task",
                "hook_type": "impossible",
                "beat_timings": [
                    {"purpose": "hook", "start": 0, "end": 5.2},
                    {"purpose": "escalation", "start": 5.2, "end": 15.0},
                    {"purpose": "payoff", "start": 15.0, "end": 24.8},
                ],
                "qa": {
                    "first_frame_clear": True,
                    "character_drift": "low",
                    "text_artifacts": False,
                    "audio_issues": [],
                    "payoff_clear": True,
                },
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        main_job = db.get_job(main_id)
        self.assertAlmostEqual(main_job["total_duration"], 24.8, places=1)
        self.assertEqual(main_job["qa_report"]["creative_report"]["regenerations"], 1)

        # Record publication with disclosure enabled
        pub_res = self.admin.post(
            "/api/publications",
            json={
                "job_id": main_id,
                "platform": "tiktok",
                "account_id": "acc_main",
                "post_id": "tt_998877",
                "post_url": "https://tiktok.com/@demo/video/998877",
                "caption": "Storm in a teacup #shorts",
            },
        )
        self.assertEqual(pub_res.status_code, 200, pub_res.text)
        pub_id = pub_res.json()["publication"]["id"]
        self.assertTrue(pub_res.json()["publication"]["disclosure_enabled"])

        # Save 24h, 72h, and 7d snapshots with retention curve dropping sharply at 8s (escalation beat)
        for win, views, avd, comp in [
            ("24h", 4000, 14.5, 31.0),
            ("72h", 12000, 15.2, 34.0),
            ("7d", 15000, 15.5, 35.0),
        ]:
            s_res = self.admin.post(
                f"/api/jobs/{main_id}/analytics",
                json={
                    "publication_id": pub_id,
                    "window_label": win,
                    "views": views,
                    "unique_viewers": int(views * 0.9),
                    "avg_view_duration_sec": avd,
                    "completion_rate": comp,
                    "likes": 600,
                    "comments": 35,
                    "shares": 90,
                    "saves": 70,
                    "follows": 25,
                    "traffic_source": {"fyp": 0.85, "profile": 0.15},
                    "retention_curve": [
                        {"second": 0, "retention": 100},
                        {"second": 3, "retention": 82},
                        {"second": 6, "retention": 78},
                        {"second": 9, "retention": 44},
                        {"second": 18, "retention": 36},
                    ],
                },
            )
            self.assertEqual(s_res.status_code, 200, s_res.text)
            snap = s_res.json()["snapshot"]
            self.assertEqual(snap["biggest_drop_second"], 9.0)
            self.assertEqual(snap["biggest_drop_beat"], "escalation")

        anl = self.admin.get(f"/api/jobs/{main_id}/analytics").json()
        self.assertEqual(len(anl["snapshots"]), 3)
        self.assertEqual([s["window_label"] for s in anl["snapshots"]], ["24h", "72h", "7d"])
        self.assertEqual(anl["feedback"]["biggest_drop_beat"], "escalation")
        self.assertEqual(anl["benchmarks"]["sample_size"], 2)
        self.assertIn("completion_rate", anl["feedback"]["vs_median"])

        # Create variant B referencing parent_job_id=main_id -> claim automatically includes quantitative analytics_feedback!
        r_child = self.admin.post(
            "/api/intake/ideas",
            json={
                "batch_id": self.batch,
                "title": "Main Viral Test Variant B",
                "brief": "Tighter escalation cut.",
                "max_part_sec": 22,
                "duration_mode": "range",
                "duration_min_seconds": 18,
                "duration_max_seconds": 26,
                "creative_freedom": "balanced",
                "creative": {
                    "format": "character_task",
                    "hook_type": "visual_shock",
                    "open_loop": "Can a teacup survive lightning?",
                    "payoff": "Teacup freezes storm into snowglobe",
                },
                "experiment_id": "exp_teacup",
                "variant_id": "B",
                "changed_variable": "hook",
                "parent_job_id": main_id,
            },
        )
        self.assertEqual(r_child.status_code, 200, r_child.text)
        poll_child = self.poll()
        claim_child = self.claim(poll_child["batch_id"]).json()
        fb_in_claim = claim_child["jobs"][0].get("analytics_feedback")
        self.assertIsNotNone(fb_in_claim)
        self.assertEqual(fb_in_claim["biggest_drop_beat"], "escalation")
        self.assertEqual(fb_in_claim["biggest_drop_second"], 9.0)

        # Verify experiment registry endpoint
        exp_detail = self.admin.get("/api/experiments/exp_teacup").json()
        self.assertEqual(len(exp_detail["variants"]), 2)

    def test_controlled_three_format_test_plan_and_72h_evaluation(self):
        """Section K: Create 3-format 20-30s test plan and evaluate at 72h against channel median across multi-metrics."""
        plan_res = self.admin.post(
            "/api/experiments/plans",
            json={
                "name": "Q4 Format Discovery",
                "platform": "tiktok",
                "evaluation_window_hours": 72,
                "duration_min_seconds": 20,
                "duration_max_seconds": 30,
                "formats": [
                    {
                        "format": "character_task",
                        "hypotheses": [
                            {"title": "Duck Bridges", "hypothesis": "Macro toy stakes drive shares", "changed_variable": "hook"},
                        ],
                    },
                    {
                        "format": "impossible_rule",
                        "hypotheses": [
                            {"title": "Floor Is Glass", "hypothesis": "Visual constraint raises completion", "changed_variable": "format"},
                        ],
                    },
                    {
                        "format": "transformation",
                        "hypotheses": [
                            {"title": "Rust To Gold", "hypothesis": "Before/after drives saves", "changed_variable": "payoff"},
                        ],
                    },
                ],
            },
        )
        self.assertEqual(plan_res.status_code, 200, plan_res.text)
        plan = plan_res.json()["plan"]
        job_ids = plan_res.json()["created_job_ids"]
        self.assertEqual(len(job_ids), 3)

        # Before data arrives -> awaiting_72h_data
        ev0 = self.admin.get(f"/api/experiments/plans/{plan['id']}/evaluate").json()
        self.assertTrue(all(f["recommendation"] == "awaiting_72h_data" for f in ev0["formats"]))

        # Feed 72h analytics: character_task outperforms median on retention/completion/shares/saves/follows;
        # transformation has high views only but poor retention/shares/saves/follows!
        metrics = [
            (job_ids[0], {"views": 8000, "avg_view_duration_sec": 21.0, "completion_rate": 58.0, "shares": 240, "saves": 160, "follows": 80}),
            (job_ids[1], {"views": 9000, "avg_view_duration_sec": 16.0, "completion_rate": 40.0, "shares": 90, "saves": 60, "follows": 30}),
            (job_ids[2], {"views": 25000, "avg_view_duration_sec": 8.0, "completion_rate": 15.0, "shares": 25, "saves": 10, "follows": 5}),
        ]
        for jid, m in metrics:
            self.admin.post(
                f"/api/jobs/{jid}/analytics",
                json={"platform": "tiktok", "window_label": "72h", **m},
            ).raise_for_status()

        ev1 = self.admin.get(f"/api/experiments/plans/{plan['id']}/evaluate").json()
        by_fmt = {f["format"]: f for f in ev1["formats"]}
        self.assertEqual(by_fmt["character_task"]["recommendation"], "keep_and_scale")
        self.assertEqual(by_fmt["transformation"]["recommendation"], "pause")

        # Verify GET /api/experiments/plans returns the plan (not shadowed by /{experiment_id})
        plans_list = self.admin.get("/api/experiments/plans").json()
        self.assertEqual(len(plans_list["plans"]), 1)
        self.assertEqual(plans_list["plans"][0]["id"], plan["id"])
