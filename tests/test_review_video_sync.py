import hashlib
import tempfile
from contextlib import nullcontext
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, pipeline
from app.main import app


class ReviewVideoSyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, name, value in [
            (db, "DB_PATH", Path(tmp.name) / "settings.db"),
            (db, "IS_POSTGRES", False),
            (auth, "APP_AUTH_ENABLED", True),
        ]:
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        db.init_db()
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_persists_preview_only_setting_without_rescheduling(self):
        self.client.cookies.set(auth.SESSION_COOKIE, auth.issue_session_cookie("test"))
        db.update_settings({"gdrive_enabled": True})
        self.assertIs(self.client.get("/api/settings").json()["review_video_sync_enabled"], True)

        with patch.object(pipeline, "sync_schedule_from_settings") as reschedule:
            url = "/api/settings/review-video-sync"
            for enabled in (False, True):
                response = self.client.put(url, json={"enabled": enabled})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"review_video_sync_enabled": enabled})
                settings = self.client.get("/api/settings").json()
                self.assertIs(settings["review_video_sync_enabled"], enabled)
                self.assertIs(settings["gdrive_enabled"], True)
            self.assertEqual(self.client.put(url, json={"enabled": "false"}).status_code, 422)
            self.assertIs(db.get_settings()["review_video_sync_enabled"], True)
            reschedule.assert_not_called()

    def test_link_verified_cut(self):
        job = db.create_job(db.create_batch("Review")["id"], "cut", "", [], [], 30,
                            source_mode="voiceover_direct", initial_status="PENDING_APPROVAL")
        path = db.upsert_video_preview_blob(job["id"], 1, "YWJj")
        part, = db.replace_video_parts(job["id"], [dict(part_index=1, total_parts=1,
                                                      file_path=path, duration=10)])
        url = f"/api/parts/{part['id']}/drive/abcdefghijk"
        self.assertEqual(self.client.put(url).status_code, 401)
        self.client.cookies.set(auth.SESSION_COOKIE, auth.issue_session_cookie("test"))
        meta = {"sha256Checksum": "wrong"}
        with patch("app.integrations.muse_drive._source", return_value=nullcontext((None, meta))):
            self.assertEqual(self.client.put(url).status_code, 409)
            meta["sha256Checksum"] = hashlib.sha256(b"abc").hexdigest()
            self.assertEqual(self.client.put(url).status_code, 200)
            self.assertEqual(self.client.put(url).status_code, 200)
            self.assertEqual(self.client.put(url + "2").status_code, 409)
        self.assertEqual(db.get_job(job["id"])["parts"][0]["gdrive_file_id"], "abcdefghijk")

    def test_sign_in_is_required(self):
        response = self.client.put("/api/settings/review-video-sync", json={"enabled": False})
        self.assertEqual(response.status_code, 401)
        self.assertIs(db.get_settings()["review_video_sync_enabled"], True)
