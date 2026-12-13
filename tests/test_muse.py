import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, muse
from app.main import app


class MuseTest(unittest.TestCase):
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
