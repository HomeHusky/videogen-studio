from contextlib import nullcontext
from unittest.mock import patch
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, db
from app.main import app


class ScoutApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in [(db, "DB_PATH", Path(tmp.name)/"test.db"),
                                    (db, "IS_POSTGRES", False), (auth, "APP_AUTH_ENABLED", True)]:
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        db.init_db()
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.url = "/api/scout/runs/2026-12-22"
        self.report = dict(stage="READY", ideas=[
            dict(topic=str(i), angle="why", rationale="how", sourceUrls=["https://example.org"])
            for i in range(3)], delivery=dict(title="Sea", voice="VN", caption="Text",
            script="Speech", duration=20.8, file_id="abcde1234567", digest="a"*64))

    def login(self):
        self.client.cookies.set(auth.SESSION_COOKIE, auth.issue_session_cookie("test"))

    def test_auth_and_control(self):
        self.assertEqual(self.client.get("/api/scout").status_code, 401)
        self.assertEqual(self.client.put(self.url, json=self.report).status_code, 401)
        self.login()
        settings = {"enabled": False, "topic": "Sea"}
        self.assertEqual(self.client.put("/api/scout/controls", json=settings).status_code, 200)
        self.assertEqual(self.client.get("/api/scout").json()["controls"], settings)

    def test_mismatched_file(self):
        self.login()
        with patch("app.scout_api.muse_drive._source", side_effect=HTTPException(404)) as source:
            self.assertEqual(self.client.put(self.url, json=self.report).status_code, 404)
            self.assertEqual(source.call_args.kwargs["digest"], "a"*64)
        self.assertFalse(db.list_jobs())

    def test_review_once_no_publication(self):
        self.login()
        self.client.put(self.url, json={"stage":"PLANNING"}).raise_for_status()
        with patch("app.scout_api.muse_drive._source", return_value=nullcontext()):
            jid = self.client.put(self.url, json=self.report).json()["job_id"]
            self.assertTrue(self.client.put(self.url, json=self.report).json()["duplicate"])
            self.report["delivery"]["digest"] = "b"*64
            self.assertEqual(self.client.put(self.url, json=self.report).status_code, 409)
        self.assertEqual(self.client.put(self.url, json={"stage":"QA"}).status_code, 409)
        job, = self.client.get("/api/jobs").json()["jobs"]
        self.assertEqual(job["status"], "PENDING_APPROVAL")
        self.assertTrue(job["parts"][0]["video_url"])
        path = f"/api/jobs/{jid}/approve"
        self.assertTrue(self.client.post(path).json()["manual"])
        self.assertEqual(self.client.post(path).status_code, 409)
        self.assertEqual(self.client.get("/api/scout").json()["runs"][0]["status"], "APPROVED")
        self.assertFalse(db.list_publish_tasks())

    def test_variant_requires_valid_source_and_preserves_daily(self):
        self.login()
        url = self.url + "?variant=muse"
        self.assertEqual(self.client.put(url, json=self.report).status_code, 422)
        self.report.update(muse_job="job_missing", muse_file="source")
        self.assertEqual(self.client.put(url, json=self.report).status_code, 409)
        master = dict(source_mode="muse_hook", qa_passed=True, parts=[dict(gdrive_file_id="source")])
        with patch("app.scout_api.db.get_job", return_value=master), patch(
                "app.scout_api.muse_drive._source", return_value=nullcontext()):
            self.client.put(self.url, json={"stage":"PLANNING"}).raise_for_status()
            self.client.put(url, json=self.report).raise_for_status()
            self.assertEqual(len(self.client.get("/api/scout").json()["runs"]), 2)
