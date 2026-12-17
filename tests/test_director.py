import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.director import GENRES, Plan, build_plan, validate_cut
from app.integrations.tts import dub_video_with_voiceover, probe_duration


class DirectorTests(unittest.TestCase):
    @patch("app.director.complete_with_pool")
    def test_all_genres(self, ai):
        clips = [{"visual": f"An orange cat rides through a market at dawn and {action}.",
                  "narration": "Chú mèo ôm chặt con cá vừa lấy được rồi phóng xe qua khu chợ đông người."}
                 for action in ("stops", "turns")]
        ai.return_value = json.dumps(dict(title="Mèo", clips=clips)), "", ""
        for genre in GENRES:
            for narrated in (True, False):
                with self.subTest(genre=genre, narrated=narrated):
                    req = Plan(genre=genre, source="小猫骑着摩托车穿过市场，公鸡追上来却踩到了香蕉皮。",
                               seconds=20, narrated=narrated)
                    draft = build_plan(req, {})
                    self.assertEqual(len(draft["brief"].split("\n\n")), 2)
                    self.assertEqual(bool(draft["script"]), narrated)

    @patch("app.director.complete_with_pool", return_value=("{}", "", ""))
    def test_retry_limit(self, ai):
        with self.assertRaises(ValueError):
            build_plan(Plan(genre="game", source="test", seconds=10), {})
        self.assertEqual(ai.call_count, 2)

    def test_repeated_clip(self):
        with self.assertRaises(ValueError):
            validate_cut("\n\n".join(["A long shot of the bird in the market."] * 2), "", 20)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires ffmpeg")
class CutTests(unittest.TestCase):
    def test_keep_last_shot(self):
        with tempfile.TemporaryDirectory() as folder:
            video, voice, out = [Path(folder) / f for f in ("base.mp4", "voice.wav", "out.mp4")]
            ff = ["ffmpeg", "-loglevel", "error"]
            subprocess.run(ff + ["-f", "lavfi", "-i", "color=black:s=180x320:d=2:r=30",
                                 "-f", "lavfi", "-i", "sine=d=2", "-vf",
                                 "drawbox=color=white:t=fill:enable='gte(t,1.7)'", str(video)], check=True)
            subprocess.run(ff + ["-f", "lavfi", "-i", "sine=d=1.75", str(voice)], check=True)
            dub_video_with_voiceover(video, voice, out, width=180, height=320, preserve_cut=True)
            self.assertAlmostEqual(probe_duration(out), 2.2, delta=0.08)
            frame = subprocess.check_output(ff + ["-ss", "2.1", "-i", str(out), "-frames:v", "1",
                                                   "-pix_fmt", "gray", "-f", "rawvideo", "-"])
            self.assertTrue(frame and min(frame) > 220)
            subprocess.run(ff + ["-y", "-f", "lavfi", "-i", "sine=d=4", str(voice)], check=True)
            with self.assertRaises(ValueError):
                dub_video_with_voiceover(video, voice, out, preserve_cut=True)

    def test_master_to_review(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from app import db, pipeline

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video, voice, subs = root / "master.mp4", root / "test.mp3", root / "vi.srt"
            ff = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"]
            subprocess.run(ff + ["testsrc2=s=180x320:d=2:r=24", str(video)], check=True)
            subprocess.run(ff + ["sine=d=1.55", str(voice)], check=True)
            subs.write_text("1\n00:00:00,000 --> 00:00:01,400\nXin chào\n", encoding="utf-8")
            audio = SimpleNamespace(audio_path=voice, srt_path=subs, duration=1.55,
                                    provider="local_http", voice_id="test")
            with (patch.object(db, "DB_PATH", root / "test.db"), patch.object(db, "IS_POSTGRES", False),
                  patch.object(pipeline, "STAGING_DIR", root), patch.object(pipeline, "notify_job_ready"),
                  patch.object(pipeline.muse_drive, "local_video", return_value=nullcontext(video)),
                  patch.object(pipeline, "synthesize_speech", return_value=audio)):
                db.init_db()
                job = db.create_job(db.create_batch("test")["id"], "Test", "Test", [], [], 30,
                                    source_mode="voiceover_direct", video_type="voiceover", language="vi",
                                    voice_script="Xin chào", voice_config=dict(visual_mode="muse_master",
                                    master_file="test", master_job="job", master_attempt=1))
                done = pipeline.process_voiceover_job(job["id"])
                self.assertEqual(done["status"], "PENDING_APPROVAL", done.get("error_message"))
                self.assertIsNone(done["qa_score"])
                self.assertEqual(done["qa_report"]["outputs"][0]["height"], 1920)
                self.assertTrue(db.get_media_blob("vblob_" + job["id"] + "_p1"))
