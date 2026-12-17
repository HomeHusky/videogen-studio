import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, muse
from app.main import app


class MuseTest(unittest.TestCase):
    def test_director_auto_edit(self):
        import json
        from app import editor, pipeline
        data = dict(batch_id=self.batch, title="Trăng", genre="science",
                    brief="A full moon rises over the pine ridge.", max_part_sec=10,
                    storyboard=json.dumps([dict(caption="Trăng đỏ", diagram=True)]))
        res = self.admin.post("/api/jobs", data=data)
        self.assertEqual(res.status_code, 200, res.text)
        jid = res.json()["id"]
        self.dispatch = self.poll()["batch_id"]
        claim = self.claim().json()
        with patch.object(pipeline, "run_voiceover_job_async") as run, patch(
                "app.muse_qa.muse_drive.local_video"), patch("app.muse_qa.inspect_video",
                return_value=({"technical_status": "PASS", "duration": 10}, None)):
            self.send(claim, "DONE", drive_file_id="abc123456789").raise_for_status()
            editor.release(db.get_job(jid), "abc123456789")
            run.assert_called_once()
            child = db.get_job(run.call_args.args[0])
            self.assertEqual(child["parent_job_id"], jid)
            self.assertEqual(child["voice_config"]["master_file"], "abc123456789")
            self.assertFalse(child["voice_script"])

    def test_director_trial(self):
        from app import eclipse_batch as order, pipeline
        self.assertTrue(order.enqueue_director_trial())
        self.assertFalse(order.enqueue_director_trial())
        self.dispatch = self.poll()["batch_id"]
        claim = self.claim(2).json()
        self.assertEqual([j["job_id"] for j in claim["jobs"]], [order.TRIAL])
        self.assertEqual(len(claim["jobs"][0]["segments"]), 2)
        with patch.object(pipeline, "run_voiceover_job_async") as run, patch(
                "app.muse_qa.muse_drive.local_video"), patch("app.muse_qa.inspect_video",
                return_value=({"technical_status": "PASS", "duration": 20}, None)):
            self.send(claim, "DONE", drive_file_id="abc123456789").raise_for_status()
            run.assert_called_once()
            child = db.get_job(run.call_args.args[0])
            self.assertEqual(len(child["voice_script"].splitlines()), 2)
            self.assertEqual(child["platforms"], [])
            self.assertTrue(all(s["diagram"] for s in child["voice_config"]["board"]))

    def test_eclipse_order(self):
        from app import eclipse_batch as order, pipeline
        self.assertTrue(order.enqueue_once())
        self.assertFalse(order.enqueue_once())
        self.dispatch = self.poll()["batch_id"]
        claim = self.claim().json()
        self.assertEqual([j["job_id"] for j in claim["jobs"]], [order.MASTER])
        self.assertEqual(len(claim["jobs"][0]["segments"]), 2)
        with patch.object(pipeline, "run_voiceover_job_async") as dub:
            order.release_voice(order.MASTER)
            dub.assert_not_called()
            with patch("app.muse_qa.muse_drive.local_video"), patch(
                    "app.muse_qa.inspect_video", return_value=({"technical_status": "PASS", "duration": 20}, None)):
                self.send(claim, "DONE", drive_file_id="abc123456789").raise_for_status()
            order.release_voice(order.MASTER)
            dub.assert_called_once_with(order.DUB)
        job = db.get_job(order.DUB)
        self.assertEqual(job["voice_config"]["master_file"], "abc123456789")
        self.assertEqual(job["voice_config"]["tts_provider"], "elevenlabs")
        self.assertEqual(job["platforms"], [])

    def test_director_to_deferred_voice(self):
        brief = "A duck jumps over the waffle press.\n\nThe duck lands on the edge of a cup."
        script = "Vịt con thoát khỏi chiếc máy làm bánh khi chiếc nắp vừa chuẩn bị sập xuống.\nNó bật lên cao rồi đáp gọn xuống vành chiếc cốc trên bàn ăn trong bếp."
        res = self.admin.post("/api/jobs", data=dict(batch_id=self.batch, title="Vịt", genre="comedy",
                                                      narration=script, brief=brief, max_part_sec=20))
        self.assertEqual(res.status_code, 200, res.text)
        jid = res.json()["id"]
        self.assertEqual(db.get_job(jid)["voice_script"], script)
        self.dispatch = self.poll()["batch_id"]
        item = self.claim(2).json()["jobs"][0]
        self.assertEqual([s["prompt"] for s in item["segments"]], brief.split("\n\n"))
        part = db.replace_video_parts(jid, [dict(part_index=1, total_parts=1, file_path="",
                                               duration=20, gdrive_file_id="file12345678")])[0]
        payload = dict(batch_id=self.batch, title="Vịt", voice_script=script, visual_mode="muse_master",
                       muse_job_id=jid, muse_part_id="stale", tts_provider="elevenlabs", run_now=False)
        self.assertEqual(self.admin.post("/api/voice/jobs", data=payload).status_code, 409)
        payload["muse_part_id"] = part["id"]
        res = self.admin.post("/api/voice/jobs", data=payload)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertNotEqual(res.json()["id"], jid)
        self.assertEqual(res.json()["voice_config"]["master_file"], "file12345678")
        self.assertEqual(db.get_job(jid)["source_mode"], "muse_hook")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in [(db, "DB_PATH", Path(tmp.name) / "test.db"),
                                    (db, "IS_POSTGRES", False), (auth, "APP_AUTH_ENABLED", True)]:
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        db.init_db()
        db.init_db()
        self.admin = TestClient(app)
        self.client = TestClient(app)
        self.addCleanup(self.admin.close)
        self.addCleanup(self.client.close)
        self.admin.cookies.set(auth.SESSION_COOKIE, auth.issue_session_cookie("test"))
        self.admin.headers["X-Muse-Admin"] = "1"
        self.key = self.admin.post("/api/muse/manage/rotate").json()["key"]
        self.headers = {"X-API-Key": self.key}
        self.batch = db.create_batch("test")["id"]

    def create(self, **fields):
        response = self.admin.post("/api/jobs", data=dict(batch_id=self.batch, title="Clip",
                                   brief="Private scene", source_provider="muse_hook", **fields))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["id"]

    def poll(self):
        with patch.object(muse, "_last_poll", 0):
            return self.client.get("/api/muse/has-jobs").json()

    def claim(self, limit=6):
        return self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": self.dispatch, "limit": limit})

    def send(self, claim, status, **extra):
        payload = dict(batch_id=claim["batch_id"], claim_id=claim["claim_id"],
                       job_id=claim["jobs"][0]["job_id"], status=status, **extra)
        return self.client.post("/api/muse/jobs/result", headers=self.headers, json=payload)

    def test_private_claim_and_replay(self):
        db.create_job(self.batch, "Other", "Other", [], [], 45)
        self.assertEqual(self.poll(), {"has_jobs": False})
        job = self.create()
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.poll(), {"has_jobs": True, "batch_id": self.dispatch, "count": 1})
        self.assertEqual(self.client.post("/api/muse/jobs/claim", json={"batch_id": self.batch}).status_code, 401)
        self.assertEqual(self.client.get("/api/settings", headers=self.headers).status_code, 401)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: self.claim(), range(2)))
        self.assertEqual(sorted(len(r.json()["jobs"]) for r in responses), [0, 1])
        claim = next(r.json() for r in responses if r.json()["jobs"])
        self.assertEqual(claim["jobs"][0]["drive_filename"], job + ".mp4")
        self.assertEqual(self.send(claim, "DONE").status_code, 422)
        for _ in range(2):
            self.assertEqual(self.send(claim, "DONE", drive_file_id="abc123456789").status_code, 200)
        self.assertEqual(self.send(claim, "FAILED").status_code, 409)
        fresh = db.get_job(job)
        self.assertEqual(len(fresh["parts"]), 1)
        self.assertEqual(fresh["status"], "PENDING_APPROVAL")

    def test_key_rotation_and_pause(self):
        self.create()
        self.assertEqual(self.client.post("/api/muse/manage/rotate", headers=self.headers).status_code, 401)
        self.admin.post("/api/muse/manage/pause").raise_for_status()
        self.assertFalse(self.poll()["has_jobs"])
        self.admin.post("/api/muse/manage/resume").raise_for_status()
        self.dispatch = self.poll()["batch_id"]
        self.admin.post("/api/muse/manage/rotate").raise_for_status()
        self.assertEqual(self.claim().status_code, 401)
        self.assertEqual(self.client.get("/api/jobs").status_code, 401)

    def test_quota_and_expiry(self):
        for _ in range(7):
            self.create()
        self.dispatch = self.poll()["batch_id"]
        claim = self.claim().json()
        self.assertEqual(len(claim["jobs"]), 6)
        self.assertEqual(self.send(claim, "QUOTA_EXCEEDED").status_code, 200)
        self.assertEqual(self.poll(), {"has_jobs": False})
        self.assertEqual(self.claim().json()["jobs"], [])
        self.admin.post("/api/muse/manage/resume").raise_for_status()
        self.assertNotEqual(self.dispatch, self.poll()["batch_id"])
        self.dispatch = self.poll()["batch_id"]
        second = self.claim().json()
        with db.get_conn() as conn:
            conn.execute("UPDATE jobs SET lease_until='2000' WHERE status='MUSE_RENDERING'")
        self.assertNotEqual(self.dispatch, self.poll()["batch_id"])
        self.dispatch = self.poll()["batch_id"]
        third = self.claim().json()
        self.assertEqual(self.send(second, "FAILED").status_code, 409)
        self.assertEqual(self.send(third, "FAILED", error="Rejected").status_code, 200)
        self.assertEqual(db.get_job(third["jobs"][0]["job_id"])["status"], "FAILED")

    def test_duration_and_partial_dispatch(self):
        for seconds in [15, 30, 10, 60]:
            self.create(max_part_sec=seconds)
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.poll()["count"], 3)
        self.assertEqual(self.claim(1).json()["jobs"], [])
        first = self.claim(2).json()
        self.assertEqual(len(first["jobs"]), 1)
        self.assertIn("vertical 720x1280", first["jobs"][0]["prompt"])
        self.send(first, "DONE", drive_file_id="abc123456789").raise_for_status()
        job = db.get_job(first["jobs"][0]["job_id"])
        self.assertEqual(job["parts"][0]["duration"], 15)
        self.assertEqual(self.claim().json()["jobs"], [])
        self.dispatch = self.poll()["batch_id"]
        second = self.claim(99).json()
        self.assertEqual([j["duration_seconds"] for j in second["jobs"]], [30, 10])
        for item in second["jobs"]:
            self.send({**second, "jobs": [item]}, "FAILED", error="Rejected").raise_for_status()
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.claim().json()["jobs"][0]["duration_seconds"], 60)

    def test_edit_duration(self):
        job = self.create()
        url = f"/api/jobs/{job}/edit"
        data = dict(title="Clip", brief="Updated", max_part_sec=61)
        self.assertEqual(self.admin.post(url, data=data).status_code, 422)
        data["max_part_sec"] = 45
        self.admin.post(url, data=data).raise_for_status()
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.claim(4).json()["jobs"], [])
        self.assertEqual(self.claim(5).json()["jobs"][0]["duration_seconds"], 45)

    def test_single_clip_then_full_budget(self):
        for seconds in [10, 30, 30, 10]:
            self.create(max_part_sec=seconds)
        self.dispatch = self.poll()["batch_id"]
        first = self.claim(1).json()
        self.assertEqual(len(first["jobs"]), 1)
        self.send(first, "DONE", drive_file_id="file12345678").raise_for_status()
        self.assertNotEqual(self.poll()["batch_id"], self.dispatch)
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.poll()["count"], 2)
        self.assertEqual([j["duration_seconds"] for j in self.claim().json()["jobs"]], [30, 30])

    def test_private_drive_preview(self):
        from app.integrations import muse_drive
        job = self.create()
        self.dispatch = self.poll()["batch_id"]
        self.send(self.claim().json(), "DONE", drive_file_id="file12345678").raise_for_status()
        data = self.admin.get("/api/jobs/" + job).json()
        stream = data["parts"][0]["video_url"]
        self.assertTrue(data["poster_url"].endswith("/poster"))
        self.assertEqual(self.client.get(stream).status_code, 401)
        self.assertEqual(self.admin.get(stream).status_code, 503)
        endpoint = "/api/worker/muse-drive"
        self.assertEqual(self.admin.put(endpoint, json={}).status_code, 403)
        with patch.object(auth, "WORKER_API_TOKEN", "test-token"), patch.object(
            muse_drive, "APP_SECRET_KEY", "test-secret"
        ), patch.object(muse_drive, "_session") as session:
            meta = session.return_value.__enter__.return_value.get.return_value
            meta.json.return_value = {"mimeType": "application/vnd.google-apps.folder",
                                      "trashed": False, "capabilities": {"canEdit": False}}
            cfg = {"folder_id": "folder123456", "service_account": {"private_key": "test-value"}}
            self.client.put(endpoint, json=cfg, headers={"Authorization": "Bearer test-token"}).raise_for_status()
            with db.get_conn() as conn:
                stored = conn.fetchone("SELECT encrypted_config FROM muse_drive_reader WHERE id=1")
                self.assertNotIn("test-value", stored["encrypted_config"])
            response = session.return_value.get.return_value
            info = {"name": job + ".mp4", "parents": ["other"], "mimeType": "video/mp4"}
            response.json.return_value = info
            self.assertEqual(self.admin.get(stream).status_code, 404)
            info["parents"] = [cfg["folder_id"]]
            response.status_code = 206
            response.headers = {"Content-Range": "bytes 0-3/256", "Content-Length": "4"}
            response.iter_content.return_value = iter([b"test"])
            r = self.admin.get(stream, headers={"Range": "bytes=0-3"})
            self.assertEqual((r.status_code, r.content), (206, b"test"))
            self.assertEqual(session.return_value.get.call_args.kwargs["headers"]["Range"], "bytes=0-3")
            response.close.assert_called()

    def test_signed_reference_and_segments(self):
        from io import BytesIO
        from urllib.parse import urlsplit
        from PIL import Image
        img = BytesIO()
        Image.new("RGB", (45, 80), "red").save(img, "PNG")
        payload = dict(batch_id=self.batch, title="Scene", brief="First\n\nSecond",
                       max_part_sec=20, source_provider="muse_hook")
        r = self.admin.post("/api/jobs", data=payload, files={"images": ("ref.png", img.getvalue())})
        r.raise_for_status()
        self.dispatch = self.poll()["batch_id"]
        claim = self.claim(2).json()
        item = claim["jobs"][0]
        self.assertEqual([s["prompt"] for s in item["segments"]], ["First", "Second"])
        url = urlsplit(item["reference_image_url"])
        path = url.path + "?" + url.query
        image = self.client.get(path)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(Image.open(BytesIO(image.content)).size, (45, 80))
        self.assertEqual(self.client.get(path + "a").status_code, 404)
        self.assertEqual(self.client.get(path.replace("index=0", "index=-1")).status_code, 404)
        self.send(claim, "DONE", drive_file_id="file12345678").raise_for_status()
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.admin.post("/api/jobs", data=payload,
                         files={"images": ("bad.jpg", b"not an image")}).status_code, 400)

    def test_limits_and_bulk_source_transaction(self):
        ids = [db.create_job(self.batch, str(n), "Keep me", [], [], 45)["id"] for n in range(3)]
        payload = {"job_ids": ids, "provider": "muse_hook"}
        route = "/api/muse/queue/source"
        self.assertEqual(self.client.post(route, headers=self.headers, json=payload).status_code, 401)
        db.update_job(ids[1], status="CLAIMED")
        self.assertEqual(self.admin.post(route, json=payload).status_code, 409)
        self.assertTrue(all(db.get_job(i)["source_mode"] == "auto_code" for i in ids))
        db.update_job(ids[1], status="QUEUED")
        self.admin.post(route, json=payload).raise_for_status()
        self.assertTrue(all(db.get_job(i)["brief"] == "Keep me" for i in ids))
        self.admin.put("/api/muse/limits", json={"video_limit": 2, "clip_limit": 4}).raise_for_status()
        self.assertFalse(self.poll()["has_jobs"])
        self.admin.put("/api/muse/limits", json={"video_limit": 2, "clip_limit": 5}).raise_for_status()
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.claim(2).json()["jobs"], [])
        self.assertEqual(len(self.claim(6).json()["jobs"]), 1)
        self.assertEqual(self.admin.post(route, json={**payload, "provider": "src_antigravity"}).status_code, 409)
        self.admin.post(route, json={"job_ids": ids[1:], "provider": "src_antigravity"}).raise_for_status()

    def test_max_videos(self):
        for _ in range(4):
            self.create()
        for value in (0,7):
            self.assertEqual(self.admin.put("/api/muse/limits", json={"video_limit":value,"clip_limit":6}).status_code,422)
        self.admin.put("/api/muse/limits", json={"video_limit":2,"clip_limit":6}).raise_for_status()
        self.dispatch = self.poll()["batch_id"]
        self.assertEqual(self.poll()["count"], 2)
        self.assertEqual(len(self.claim().json()["jobs"]), 2)

    def test_revision_memory_and_approval(self):
        job = self.create()
        rule = db.create_memory_rule("GENERAL", "Keep the camera still")
        self.dispatch = self.poll()["batch_id"]
        first = self.claim().json()
        self.assertIn(rule["rule_text"], first["jobs"][0]["prompt"])
        self.send(first, "DONE", drive_file_id="file0000000001", memory_checks=None).raise_for_status()
        approve = f"/api/jobs/{job}/approve"
        self.assertEqual(self.admin.post(approve,json={"version":1}).status_code,409)
        revision = f"/api/jobs/{job}/request-revision"
        feedback = {"feedback":"Fix the red scooter","run_now":True}
        self.admin.post(revision, json=feedback).raise_for_status()
        self.assertEqual(self.admin.post(revision,json=feedback).status_code,409)
        self.assertEqual(len(db.list_feedback_entries()),1)
        self.assertFalse(db.get_job(job)["parts"])
        self.dispatch = self.poll()["batch_id"]
        second = self.claim().json()
        item = second["jobs"][0]
        self.assertIn(feedback["feedback"], item["prompt"])
        self.assertEqual(item["drive_filename"],job+"_v2.mp4")
        self.assertEqual(self.send(second,"DONE",drive_file_id="file0000000001").status_code,409)
        checks = [{"id":rule["id"],"status":"APPLIED","note":"Fixed view"}]
        self.send(second, "DONE", drive_file_id="file0000000002",memory_checks=checks).raise_for_status()
        j = db.get_job(job)
        self.assertEqual(len(j["parts"]),1)
        self.assertEqual(j["muse_versions"][0]["file_id"],"file0000000001")
        self.assertTrue(j["qa_report"]["memory_audit"]["all_passed"])
        db.update_job(job, qa_report={**j["qa_report"], "technical_status":"PASS"})
        self.assertEqual(self.admin.post(approve,json={"version":1}).status_code,409)
        account = db.create_social_account("Test", "webhook")
        data = {"version":2,"account_ids":[account["id"]]}
        self.admin.post(approve,json=data).raise_for_status()
        self.assertEqual(self.admin.post(approve,json=data).status_code,409)
        self.assertEqual(len(db.list_publish_tasks()),1)

    def test_qa_video(self):
        import shutil
        import subprocess
        from app.muse_qa import inspect_video
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("Requires FFmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"test.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=red:s=720x1280:r=24:d=10",
                            "-f","lavfi","-i","sine=frequency=440:duration=10","-c:v","libx264","-preset","ultrafast",
                            "-c:a","aac",str(path)],check=True,timeout=60)
            report, sheet = inspect_video(path,10)
            self.assertEqual(report["technical_status"],"PASS")
            self.assertEqual(sheet[:2],b"\xff\xd8")
            self.assertEqual(inspect_video(path,20)[0]["technical_status"],"FAIL")

    def test_job_status_cancellation(self):
        job = self.create()
        url = f"/api/muse/jobs/{job}/status"
        self.assertEqual(self.client.get(url).status_code, 401)
        self.dispatch = self.poll()["batch_id"]
        self.claim().raise_for_status()
        live = self.client.get(url, headers=self.headers)
        self.assertEqual(live.status_code, 200)
        self.assertEqual(live.json(), {"exists": True, "status": "RENDERING", "job_status": "MUSE_RENDERING", "active": True})
        self.admin.delete(f"/api/jobs/{job}").raise_for_status()
        gone = self.client.get(url, headers=self.headers)
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(gone.json(), {"exists": False, "status": "DELETED", "active": False})
        unknown = self.client.get("/api/muse/jobs/job_missing/status", headers=self.headers)
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(unknown.json(), {"exists": False, "status": "DELETED", "active": False})

    def test_bulk_delete_jobs(self):
        ids = [self.create(), self.create()]
        self.dispatch = self.poll()["batch_id"]
        self.claim(1).raise_for_status()
        self.assertEqual(self.client.post("/api/jobs/bulk-delete", json={"job_ids": ids}).status_code, 401)
        res = self.admin.post("/api/jobs/bulk-delete", json={"job_ids": ids})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["deleted"], 2)
        for jid in ids:
            self.assertIsNone(db.get_job(jid))
            st = self.client.get(f"/api/muse/jobs/{jid}/status", headers=self.headers)
            self.assertEqual(st.json(), {"exists": False, "status": "DELETED", "active": False})

    def test_migrate_legacy_job_with_stale_parts_to_muse(self):
        legacy = db.create_job(self.batch, "Old AGY", "Old script", [], [], 45)["id"]
        db.replace_video_parts(legacy, [{"part_index": 1, "total_parts": 1, "file_path": "", "duration": 45.0, "is_final": True}])
        db.update_job(legacy, status="QUEUED", attempt=1)
        self.admin.post("/api/muse/queue/source", json={"job_ids": [legacy], "provider": "muse_hook"}).raise_for_status()
        fresh = db.get_job(legacy)
        self.assertEqual(fresh["source_mode"], "muse_hook")
        self.assertEqual(fresh["status"], "QUEUED")
        self.assertEqual(fresh["attempt"], 0)
        self.assertEqual(fresh["parts"], [])

    def test_schedule_hub_golden_slots_presets_and_bulk_ops(self):
        from app.integrations.publisher import has_auto_publish_creds
        acc = self.admin.post("/api/social-accounts", json={
            "name": "TikTok Main",
            "platform": "tiktok",
            "handle": "@husveo",
            "credentials": {
                "golden_slots": ["11:30", "18:00", "21:00"],
                "default_caption_template": "{title} · Part {part}/{total}!",
                "default_hashtags": "#fyp #satisfying",
            },
        }).json()
        self.assertIn("id", acc)
        # Update channel presets
        upd = self.admin.put(f"/api/social-accounts/{acc['id']}", json={
            "name": "TikTok Main",
            "platform": "tiktok",
            "handle": "@husveo",
            "credentials": {
                "golden_slots": ["11:30", "21:00"],
                "default_caption_template": "{title} — Watch to end!",
                "default_hashtags": "#fyp #viral",
            },
        })
        self.assertEqual(upd.status_code, 200)
        # Create two approved jobs with parts
        jids = []
        for idx in range(2):
            j = db.create_job(self.batch, f"Race {idx+1}", "Brief", [], [], 20, source_mode="muse_hook", source_provider="muse_hook")["id"]
            db.replace_video_parts(j, [{"part_index": 1, "total_parts": 1, "file_path": "", "duration": 20.0, "is_final": True, "gdrive_file_id": f"file00000000{idx+1}"}])
            db.update_job(j, status="APPROVED")
            jids.append(j)
        # Bulk schedule onto golden slots
        res = self.admin.post("/api/publish-tasks/schedule-job", json={
            "job_ids": jids,
            "account_ids": [acc["id"]],
            "use_golden_slots": True,
        })
        self.assertEqual(res.status_code, 200, res.text)
        tasks = res.json()["tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertNotEqual(tasks[0]["scheduled_at"], tasks[1]["scheduled_at"])
        self.assertIn("Race 1 — Watch to end!", tasks[0]["caption"])
        self.assertIn("#fyp #viral", tasks[0]["caption"])
        # Manual-only channel must NOT be picked up by auto-publisher
        self.assertFalse(has_auto_publish_creds(tasks[0], db.get_settings()))
        # Bulk append hashtags
        tids = [t["id"] for t in tasks]
        self.admin.post("/api/publish-tasks/bulk-update", json={
            "task_ids": tids, "action": "append_hashtags", "hashtags": "#shorts",
        }).raise_for_status()
        self.assertIn("#shorts", db.get_publish_task(tids[0])["caption"])
        # Edit single task
        self.admin.patch(f"/api/publish-tasks/{tids[0]}", json={
            "title": "Custom Title", "caption": "New body\n#custom",
        }).raise_for_status()
        self.assertEqual(db.get_publish_task(tids[0])["title"], "Custom Title")
        # Mark manual published
        self.admin.post(f"/api/publish-tasks/{tids[0]}/mark-published").raise_for_status()
        self.assertEqual(db.get_publish_task(tids[0])["status"], "PUBLISHED")
        # Bulk delete
        d = self.admin.post("/api/publish-tasks/bulk-delete", json={"task_ids": tids})
        self.assertEqual(d.json()["deleted"], 2)

    def test_multi_muse_parallel_and_quota_isolation(self):
        # Add 2nd Muse account with its own key
        w2_res = self.admin.post("/api/muse/workers", json={"name": "Muse Acc 2"})
        self.assertEqual(w2_res.status_code, 200, w2_res.text)
        w2_id = w2_res.json()["worker"]["id"]
        h2 = {"X-API-Key": w2_res.json()["key"]}

        # Create 2 jobs of 45s (5 clips each) so each worker takes 1 job at a time
        j1 = self.create(max_part_sec=45)
        j2 = self.create(max_part_sec=45)

        # Worker 1 claims j1
        d1 = self.poll()["batch_id"]
        c1 = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": d1, "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c1["jobs"]], [j1])

        # Worker 1 is busy, but Worker 2 is available -> has_jobs stays True for j2!
        p2 = self.poll()
        self.assertTrue(p2["has_jobs"])
        self.assertEqual(p2["count"], 1)
        # Worker 1 cannot double-claim while busy
        self.assertEqual(self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": p2["batch_id"], "limit": 6}).json()["jobs"], [])
        # Worker 2 claims j2 IN PARALLEL
        c2 = self.client.post("/api/muse/jobs/claim", headers=h2, json={"batch_id": p2["batch_id"], "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c2["jobs"]], [j2])
        # Now BOTH workers are busy -> has_jobs is False
        self.assertFalse(self.poll()["has_jobs"])

        # Worker 1 hits QUOTA_EXCEEDED -> ONLY Worker 1 pauses, j1 returns to QUEUED
        self.send(c1, "QUOTA_EXCEEDED").raise_for_status()
        self.assertEqual(db.get_job(j1)["status"], "QUEUED")
        # Worker 2 finishes j2 -> Worker 2 is free and picks up j1 even though Worker 1 is quota-paused!
        self.client.post("/api/muse/jobs/result", headers=h2, json={
            "batch_id": c2["batch_id"], "claim_id": c2["claim_id"], "job_id": j2,
            "status": "DONE", "drive_file_id": "file2000000002",
        }).raise_for_status()
        p3 = self.poll()
        self.assertTrue(p3["has_jobs"])
        # Worker 1 is still paused and gets []
        self.assertEqual(self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": p3["batch_id"], "limit": 6}).json()["jobs"], [])
        # Worker 2 claims j1!
        c3 = self.client.post("/api/muse/jobs/claim", headers=h2, json={"batch_id": p3["batch_id"], "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c3["jobs"]], [j1])

        # Deleting Worker 2 releases its in-flight job j1 back to QUEUED and revokes its key
        self.assertEqual(self.client.get("/api/muse", headers=h2).status_code, 200)
        self.assertEqual(self.client.get("/api/muse/", headers={"Authorization": "Bearer " + w2_res.json()["key"] + " "}).status_code, 200)
        self.assertEqual(self.client.get("/api/muse").status_code, 401)
        self.admin.delete(f"/api/muse/workers/{w2_id}").raise_for_status()
        self.assertEqual(db.get_job(j1)["status"], "QUEUED")
        self.assertEqual(self.client.post("/api/muse/jobs/claim", headers=h2, json={"batch_id": p3["batch_id"], "limit": 6}).status_code, 401)

    def test_quota_silent_handoff_and_auto_cooldown_recovery(self):
        w2_res = self.admin.post("/api/muse/workers", json={"name": "Muse Acc 2"})
        h2 = {"X-API-Key": w2_res.json()["key"]}
        j1 = self.create(max_part_sec=20)
        d1 = self.poll()["batch_id"]
        c1 = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": d1, "limit": 6}).json()
        # Worker 1 hits QUOTA_EXCEEDED while Worker 2 is ready -> job requeued cleanly with NO error_message
        self.send(c1, "QUOTA_EXCEEDED", error="Video daily quota exhausted").raise_for_status()
        fresh = db.get_job(j1)
        self.assertEqual(fresh["status"], "QUEUED")
        self.assertIsNone(fresh["error_message"])
        # Worker 2 immediately picks up j1 on next poll
        d2 = self.poll()["batch_id"]
        c2 = self.client.post("/api/muse/jobs/claim", headers=h2, json={"batch_id": d2, "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c2["jobs"]], [j1])
        # Simulate cooldown expiry on Worker 1 -> Worker 1 automatically becomes available again without manual resume!
        with db.get_conn() as conn:
            conn.execute("UPDATE muse_connector SET primary_quota_paused_at='2000-01-01T00:00:00+00:00' WHERE id=1")
        j2 = self.create(max_part_sec=10)
        d3 = self.poll()["batch_id"]
        c3 = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": d3, "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c3["jobs"]], [j2])

    def test_groq_optimize_scenes_custom_frame_sec_and_auto_unpause(self):
        # Global pause gets auto-cleared when adding a new Muse worker
        self.admin.post("/api/muse/manage/pause").raise_for_status()
        self.assertTrue(self.admin.get("/api/settings").json()["muse_paused"])
        self.admin.post("/api/muse/workers", json={"name": "Muse Acc 2"}).raise_for_status()
        self.assertFalse(self.admin.get("/api/settings").json()["muse_paused"])

        # Save Groq key (masked on GET /api/settings)
        self.admin.post("/api/settings", json={"groq_api_key": "gsk_test_key", "groq_model": "openai/gpt-oss-120b"}).raise_for_status()
        cfg = self.admin.get("/api/settings").json()
        self.assertTrue(cfg["has_groq_key"])
        self.assertEqual(cfg["groq_api_key"], "")

        # Optimize 45s with 10s/frame -> [10, 10, 10, 10, 5]
        class FakeResp:
            status_code = 200
            text = ""
            def json(self):
                return {"choices": [{"message": {"content": '{"scenes": ["S1", "S2", "S3", "S4", "S5"]}'}}]}

        with patch("httpx.Client.post", return_value=FakeResp()):
            opt = self.admin.post("/api/ai/optimize-scenes", json={
                "title": "Demo Battle", "brief": "Raw idea", "total_seconds": 45, "frame_seconds": 10,
            })
            self.assertEqual(opt.status_code, 200, opt.text)
            body = opt.json()
            self.assertEqual(body["durations"], [10, 10, 10, 10, 5])
            self.assertEqual(body["scenes"], ["S1", "S2", "S3", "S4", "S5"])

        # Edit job with custom segment_sec=8 for 20s -> [8, 8, 4] in Muse claim segments
        job = self.create(max_part_sec=20)
        self.admin.post(f"/api/jobs/{job}/edit", data={
            "title": "Custom Frame",
            "brief": "F1\n\nF2\n\nF3",
            "max_part_sec": 20,
            "segment_sec": 8,
        }).raise_for_status()
        d = self.poll()["batch_id"]
        claimed = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": d, "limit": 6}).json()
        segs = claimed["jobs"][0]["segments"]
        self.assertEqual([s["duration_seconds"] for s in segs], [8, 8, 4])
        self.assertEqual([s["prompt"] for s in segs], ["F1", "F2", "F3"])

    def test_ai_key_pool_rotation_and_failover(self):
        from app import ai_pool
        ai_pool._cooldown_until.clear()
        ai_pool._rr_cursor.update({"gemini": 0, "openrouter": 0})
        self.admin.post("/api/settings", json={
            "gemini_api_keys": "acc1:AQ.testkey000001,acc2:AQ.testkey000002",
            "openrouter_api_keys": "sk-or-v1-testkey000001,sk-or-v1-testkey000002",
        }).raise_for_status()
        cfg = self.admin.get("/api/settings").json()
        self.assertEqual(cfg["gemini_key_count"], 2)
        self.assertEqual(cfg["openrouter_key_count"], 2)
        self.assertEqual(cfg["gemini_api_keys"], "")
        self.assertEqual(cfg["openrouter_api_keys"], "")

        calls = []
        class FakeResp:
            def __init__(self, code, data):
                self.status_code = code
                self._data = data
                self.text = str(data)
            def json(self):
                return self._data

        def fake_post(self_client, url, **kwargs):
            calls.append(url)
            if len(calls) <= 2:
                return FakeResp(429, {"error": "quota"})
            return FakeResp(200, {"model": "openrouter/free", "choices": [{"message": {"content": '{"scenes": ["A", "B", "C"]}'}}]})

        with patch("httpx.Client.post", new=fake_post):
            r = self.admin.post("/api/ai/optimize-scenes", json={
                "title": "Pool Failover", "brief": "Idea", "total_seconds": 30, "frame_seconds": 10,
            })
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["scenes"], ["A", "B", "C"])
            self.assertIn("OpenRouter", body["provider"])
            self.assertEqual(len(calls), 3)

    def test_revise_muse_job_with_edits_images_and_feedback(self):
        import io
        from PIL import Image

        def make_png(color):
            buf = io.BytesIO()
            Image.new("RGB", (64, 64), color).save(buf, format="PNG")
            return buf.getvalue()

        r0 = self.admin.post(
            "/api/jobs",
            data=dict(batch_id=self.batch, title="Old Title", brief="Old brief", max_part_sec=20, source_provider="muse_hook"),
            files=[("images", ("orig.png", make_png((20, 40, 80)), "image/png"))],
        )
        self.assertEqual(r0.status_code, 200, r0.text)
        job = r0.json()["id"]
        old_imgs = db.get_job(job)["image_paths"]
        self.assertEqual(len(old_imgs), 1)

        # Render v1 -> PENDING_APPROVAL
        self.dispatch = self.poll()["batch_id"]
        first = self.claim().json()
        self.send(first, "DONE", drive_file_id="file_v1_000001").raise_for_status()
        self.assertEqual(db.get_job(job)["status"], "PENDING_APPROVAL")

        # Revise with full edits: new title, multi-frame brief, duration 25s / 10s frame, drop old img + upload new img + feedback
        rev = self.admin.post(
            f"/api/jobs/{job}/revise",
            data={
                "title": "New Revised Title",
                "brief": "Scene 1 clean start\n\nScene 2 fast clash\n\nScene 3 clear winner",
                "feedback": "Remove HUD text and slow down finish",
                "max_part_sec": 25,
                "segment_sec": 10,
                "keep_image_paths_json": "[]",
            },
            files=[("images", ("new_ref.png", make_png((200, 60, 40)), "image/png"))],
        )
        self.assertEqual(rev.status_code, 200, rev.text)
        body = rev.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["requeued"])

        fresh = db.get_job(job)
        self.assertEqual(fresh["status"], "QUEUED")
        self.assertEqual(fresh["attempt"], 2)
        self.assertEqual(fresh["title"], "New Revised Title")
        self.assertEqual(fresh["max_part_sec"], 25)
        self.assertEqual(fresh["segment_sec"], 10)
        self.assertEqual(fresh["parts"], [])
        self.assertEqual(fresh["muse_versions"][0]["file_id"], "file_v1_000001")
        self.assertEqual(len(fresh["image_paths"]), 1)
        self.assertNotEqual(fresh["image_paths"][0], old_imgs[0])
        self.assertTrue(fresh["image_paths"][0].endswith(".jpg"))
        self.assertEqual(len(fresh["feedback_history"]), 1)
        self.assertIn("Remove HUD text", fresh["feedback_history"][0]["text"])

        # Claim v2 and verify drive_filename, segments [10, 10, 5], prompt, and signed image URL
        self.dispatch = self.poll()["batch_id"]
        second = self.claim().json()
        item = second["jobs"][0]
        self.assertEqual(item["drive_filename"], f"{job}_v2.mp4")
        self.assertEqual([s["duration_seconds"] for s in item["segments"]], [10, 10, 5])
        self.assertEqual([s["prompt"] for s in item["segments"]], [
            "Scene 1 clean start", "Scene 2 fast clash", "Scene 3 clear winner",
        ])
        self.assertIn("New Revised Title", item["prompt"])
        self.assertIn("Remove HUD text", item["prompt"])
        img_resp = self.client.get(item["reference_image_url"])
        self.assertEqual(img_resp.status_code, 200)
        self.assertTrue(img_resp.content.startswith(b"\xff\xd8"))

    def test_per_segment_reference_mapping_and_hard_cut(self):
        import io
        from PIL import Image

        def make_png(color):
            buf = io.BytesIO()
            Image.new("RGB", (45, 80), color).save(buf, format="PNG")
            return buf.getvalue()

        r = self.admin.post(
            "/api/jobs",
            data=dict(
                batch_id=self.batch,
                title="Duck Twist",
                brief="[REF:1] Small duck faces hydraulic press.\n\n[REF:1,2] Arms burst out and grab piston.\n\n[REF:2] Buff duck shatters steel piston.",
                max_part_sec=30,
                source_provider="muse_hook",
            ),
            files=[
                ("images", ("ref1.png", make_png((255, 220, 0)), "image/png")),
                ("images", ("ref2.png", make_png((200, 40, 20)), "image/png")),
            ],
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.dispatch = self.poll()["batch_id"]
        item = self.claim(6).json()["jobs"][0]
        self.assertEqual(item["transition_style"], "hard_cut")
        self.assertEqual(item["audio_crossfade_sec"], 0.08)
        segs = item["segments"]
        self.assertEqual([s["reference_image_indices"] for s in segs], [[0], [0, 1], [1]])
        self.assertEqual([len(s["reference_image_urls"]) for s in segs], [1, 2, 1])
        self.assertTrue(all("[REF:" not in s["prompt"] for s in segs))
        self.assertEqual(segs[0]["reference_image_urls"][0], item["reference_image_urls"][0])
        self.assertEqual(segs[2]["reference_image_urls"][0], item["reference_image_urls"][1])

    def test_dispatch_id_rotates_on_epoch_cooldown_and_reissue(self):
        w2_res = self.admin.post("/api/muse/workers", json={"name": "Muse Acc 2"})
        w2_res.raise_for_status()
        j1 = self.create(max_part_sec=20)

        # Pause primary with expired cooldown later -> workers_fp must rotate batch_id
        with db.get_conn() as conn:
            conn.execute("UPDATE muse_connector SET primary_paused=1, primary_quota_paused_at='2099-01-01T00:00:00+00:00' WHERE id=1")
        with patch.object(muse, "_dispatch_epoch", return_value=100):
            b_paused = self.poll()["batch_id"]
            with db.get_conn() as conn:
                conn.execute("UPDATE muse_connector SET primary_quota_paused_at='2000-01-01T00:00:00+00:00' WHERE id=1")
            b_recovered = self.poll()["batch_id"]
        self.assertNotEqual(b_paused, b_recovered)

        # Hourly epoch rotates batch_id, while claim accepts previous epoch (epoch - 1) to prevent boundary races
        with patch.object(muse, "_dispatch_epoch", return_value=101):
            b_next_hour = self.poll()["batch_id"]
            self.assertNotEqual(b_recovered, b_next_hour)
            # Claiming with b_recovered (epoch=100) right after boundary (epoch=101) succeeds!
            c = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": b_recovered, "limit": 6}).json()
            self.assertEqual([j["job_id"] for j in c["jobs"]], [j1])

        # Requeue & verify manual POST /api/muse/reissue rotates batch_id immediately
        j2 = self.create(max_part_sec=10)
        b_before = self.poll()["batch_id"]
        re_res = self.admin.post("/api/muse/reissue")
        self.assertEqual(re_res.status_code, 200, re_res.text)
        self.assertGreaterEqual(re_res.json()["reissued"], 1)
        b_after = self.poll()["batch_id"]
        self.assertNotEqual(b_before, b_after)
        self.assertEqual(self.poll()["count"], 1)
        c2 = self.client.post("/api/muse/jobs/claim", headers={"X-API-Key": w2_res.json()["key"]}, json={"batch_id": b_after, "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c2["jobs"]], [j2])

    def test_geo_block_403_auto_quarantines_worker_and_requeues(self):
        w2_res = self.admin.post("/api/muse/workers", json={"name": "Muse Blocked"})
        w2_res.raise_for_status()
        w2_id = w2_res.json()["worker"]["id"]
        h2 = {"X-API-Key": w2_res.json()["key"]}

        j1 = self.create(max_part_sec=30)
        j2 = self.create(max_part_sec=30)
        d1 = self.poll()["batch_id"]
        c2 = self.client.post("/api/muse/jobs/claim", headers=h2, json={"batch_id": d1, "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c2["jobs"]], [j1, j2])

        # Blocked worker reports 403 country/region failure on j1
        res = self.client.post("/api/muse/jobs/result", headers=h2, json={
            "batch_id": c2["batch_id"],
            "claim_id": c2["claim_id"],
            "job_id": j1,
            "status": "FAILED",
            "error": "Video generation is not available for this account in its country or region (403); segment 1 could not be generated.",
        })
        self.assertEqual(res.status_code, 200, res.text)

        # Blocked worker is permanently paused (quota_paused_at is NULL) and BOTH jobs silently return to QUEUED
        workers = self.admin.get("/api/muse/workers").json()["workers"]
        w2 = next(w for w in workers if w["id"] == w2_id)
        self.assertTrue(w2["paused"])
        self.assertIsNone(w2["quota_paused_at"])
        self.assertEqual(db.get_job(j1)["status"], "QUEUED")
        self.assertIsNone(db.get_job(j1)["error_message"])
        self.assertEqual(db.get_job(j2)["status"], "QUEUED")

        # Healthy primary immediately gets a rotated batch_id and claims both jobs; blocked worker gets []
        d2 = self.poll()["batch_id"]
        self.assertNotEqual(d1, d2)
        self.assertEqual(self.client.post("/api/muse/jobs/claim", headers=h2, json={"batch_id": d2, "limit": 6}).json()["jobs"], [])
        c1 = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": d2, "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c1["jobs"]], [j1, j2])

    def test_transient_failed_auto_retries_with_bound_and_worker_revive(self):
        j1 = self.create(max_part_sec=20)
        d1 = self.poll()["batch_id"]
        self.dispatch = d1
        c1 = self.claim().json()
        # Transient error schedules bounded auto-retry (1/2)
        self.send(c1, "FAILED", error="reference image download failed: host is not entirely public").raise_for_status()
        f1 = db.get_job(j1)
        self.assertEqual(f1["status"], "FAILED")
        self.assertIsNotNone(f1["muse_retry_after"])
        self.assertIn("Tự thử lại", f1["error_message"])
        # Not due yet -> has_jobs is False
        self.assertFalse(self.poll()["has_jobs"])

        # Fast-forward muse_retry_after -> automatically ready with new batch_id and claimed (retry 1)
        with db.get_conn() as conn:
            conn.execute("UPDATE jobs SET muse_retry_after='2000-01-01T00:00:00+00:00' WHERE id=?", (j1,))
        p2 = self.poll()
        self.assertTrue(p2["has_jobs"])
        self.assertNotEqual(p2["batch_id"], d1)
        c2 = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": p2["batch_id"], "limit": 6}).json()
        self.assertEqual([j["job_id"] for j in c2["jobs"]], [j1])
        self.assertEqual(db.get_job(j1)["muse_retry_count"], 1)

        # Second transient failure schedules retry 2/2; admin resume revives immediately without waiting
        self.send(c2, "FAILED", error="network timeout").raise_for_status()
        self.assertEqual(db.get_job(j1)["status"], "FAILED")
        self.assertIsNotNone(db.get_job(j1)["muse_retry_after"])
        self.admin.post("/api/muse/manage/resume").raise_for_status()
        self.assertEqual(db.get_job(j1)["status"], "QUEUED")
        self.assertIsNone(db.get_job(j1)["error_message"])

        # Exhaust retry cap (2/2) -> 3rd transient failure stays permanently FAILED
        p3 = self.poll()
        c3 = self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": p3["batch_id"], "limit": 6}).json()
        with db.get_conn() as conn:
            conn.execute("UPDATE jobs SET muse_retry_count=? WHERE id=?", (muse.MAX_AUTO_RETRIES, j1))
        self.send(c3, "FAILED", error="network timeout again").raise_for_status()
        f_end = db.get_job(j1)
        self.assertEqual(f_end["status"], "FAILED")
        self.assertIsNone(f_end["muse_retry_after"])
        self.assertFalse(self.poll()["has_jobs"])




