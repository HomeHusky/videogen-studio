import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from app.editor import compose, inspect_video


@unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
class EditorTest(unittest.TestCase):
    def test_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:s=720x1280:d=10:r=24", "-f", "lavfi",
                            "-i", "sine=d=10", "-preset", "ultrafast", str(source)], check=True)
            for script in ("", "Ánh sáng đi qua khí quyển và chiếu lên Mặt Trăng."):
                with patch("app.editor.tts.synthesize_speech",
                           return_value=SimpleNamespace(audio_path=source, duration=10)) as speech:
                    out = compose(source, root, [dict(caption="Trăng đỏ", diagram=True)], script, {})
                    self.assertEqual(speech.call_count, int(bool(script)))
                    self.assertEqual(inspect_video(out, 10)[0]["technical_status"], "PASS")
                    frame = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", "6", "-i", str(out),
                                                     "-vf", "scale=72:128", "-frames:v", "1",
                                                     "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
                    self.assertGreater(max(frame[::3]), 160)
