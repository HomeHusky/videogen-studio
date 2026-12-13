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

    def create(self):
        response = self.admin.post("/api/jobs", data=dict(batch_id=self.batch, title="Clip",
                                   brief="Private scene", source_provider="muse_hook"))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["id"]

    def poll(self):
        with patch.object(muse, "_last_poll", 0):
            return self.client.get("/api/muse/has-jobs").json()

    def claim(self):
        return self.client.post("/api/muse/jobs/claim", headers=self.headers, json={"batch_id": self.batch})

    def send(self, claim, status, **extra):
        payload = dict(batch_id=self.batch, claim_id=claim["claim_id"],
                       job_id=claim["jobs"][0]["job_id"], status=status, **extra)
        return self.client.post("/api/muse/jobs/result", headers=self.headers, json=payload)

    def test_private_claim_and_replay(self):
        db.create_job(self.batch, "Other", "Other", [], [], 45)
        self.assertEqual(self.poll(), {"has_jobs": False})
        job = self.create()
        self.assertEqual(self.poll(), {"has_jobs": True, "batch_id": self.batch, "count": 1})
        self.assertEqual(self.client.post("/api/muse/jobs/claim", json={"batch_id": self.batch}).status_code, 401)
        self.assertEqual(self.client.get("/api/settings", headers=self.headers).status_code, 401)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: self.claim(), range(2)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        claim = next(r.json() for r in responses if r.status_code == 200)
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
        self.assertTrue(self.poll()["has_jobs"])
        self.admin.post("/api/muse/manage/rotate").raise_for_status()
        self.assertEqual(self.claim().status_code, 401)
        self.assertEqual(self.client.get("/api/jobs").status_code, 401)

    def test_quota_and_expiry(self):
        for _ in range(7):
            self.create()
        claim = self.claim().json()
        self.assertEqual(len(claim["jobs"]), 6)
        self.assertEqual(self.send(claim, "QUOTA_EXCEEDED").status_code, 200)
        self.assertEqual(self.poll(), {"has_jobs": False})
        self.assertEqual(self.claim().status_code, 409)
        self.admin.post("/api/muse/manage/resume").raise_for_status()
        second = self.claim().json()
        with db.get_conn() as conn:
            conn.execute("UPDATE jobs SET lease_until='2000' WHERE status='MUSE_RENDERING'")
        third = self.claim().json()
        self.assertEqual(self.send(second, "FAILED").status_code, 409)
        self.assertEqual(self.send(third, "FAILED", error="Rejected").status_code, 200)
        self.assertEqual(db.get_job(third["jobs"][0]["job_id"])["status"], "FAILED")
