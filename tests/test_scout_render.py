import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import scout_render as render


class ProductionTest(unittest.TestCase):
    def test_narration_drives_timeline(self):
        track = [dict(duration=2.5), dict(duration=3.75)]
        end = render.timing([dict(duration=5)], track)
        self.assertAlmostEqual(track[1]["start"], 2.825)
        self.assertGreater(end, track[-1]["start"] + 3.75)

    def test_reference_cache_invalidates_on_content_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "2026-12-22"
            day.mkdir()
            video = day / "reference.mp4"
            def decompose(source, folder):
                folder.mkdir()
                (folder / "breakdown.json").write_text('{"shots":[{"duration":3}]}')
            with patch.object(render, "TOOLS", root), patch.object(render, "analyze", side_effect=decompose) as analyze:
                video.write_bytes(b"one")
                render.reference_shots(day)
                render.reference_shots(day)
                self.assertEqual(analyze.call_count, 1)
                video.write_bytes(b"two")
                render.reference_shots(day)
                self.assertEqual(analyze.call_count, 2)
