import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import scout


class ScoutTest(unittest.TestCase):
    def test_filter_links_and_html(self):
        raw = b'<rss><channel><item><title>Test</title><link>https://www.ithome.com/x</link><description><![CDATA[<b>One</b> useful story about the satellite launch today]]></description></item></channel></rss>'
        row, = scout.parse_feed("IT Home", raw)
        self.assertTrue(row["text"].startswith("One useful"))
        self.assertFalse(list(scout.parse_feed("IT Home", raw.replace(b".com/", b".com.evil/"))))

    @patch("app.scout.platform_guide", return_value={"text": ""})
    def test_no_partial_or_duplicate_orders(self, platform):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with patch.object(scout, "fetch", return_value=([], "offline")):
                with self.assertRaises(RuntimeError):
                    scout.collect(folder)
            self.assertFalse((folder / "research.json").exists())
            def feed(name):
                return [dict(url=name, title="test", text="x"*1200)], None
            with patch.object(scout, "fetch", side_effect=feed) as fetch:
                data = scout.collect(folder)
                self.assertEqual(data["status"], "PENDING_LLM")
                self.assertEqual(scout.collect(folder), data)
                self.assertEqual(fetch.call_count, len(scout.FEEDS))
                self.assertEqual(platform.call_count, 2)
            (folder / "brief.md").write_text("IT Home and Videomaker")
            with patch("app.video_sdk.video_post.probe_media", return_value=dict(width=720,height=1280,has_audio=True)):
                with self.assertRaises(ValueError):
                    scout.finish(folder, "x.mp4")
            self.assertEqual(scout.collect(folder)["status"], "PENDING_LLM")
