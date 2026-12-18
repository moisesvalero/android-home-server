import sys
import json
import shutil
import subprocess
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "media_server"))
import mac_helper


@unittest.skipUnless(shutil.which("ffmpeg"), "Requiere FFmpeg")
class ConversionTests(unittest.TestCase):
    def test_real_conversion_with_simulated_transfer(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            movie = folder / "sample.avi"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=blue:s=160x90:d=0.4", "-c:v", "mpeg4", str(movie)], check=True)
            data = movie.read_bytes()
            for success in (True, False):
                handler = mac_helper.MacHelperHandler.__new__(mac_helper.MacHelperHandler)
                handler.headers = {"Content-Length": str(len(data))}
                handler.path = "/api/convert?name=sample.avi&storage=external&server_url=http://10.0.0.5:8090/api/upload"
                handler.rfile = BytesIO(data)
                handler._send_json = Mock()

                def upload(req, **kwargs):
                    self.assertIn("/api/upload?name=sample.mp4", req.full_url)
                    self.assertIn("&storage=external", req.full_url)
                    self.assertIn(b"ftyp", req.data.read(32))
                    if not success:
                        raise TimeoutError("simulated")
                    response = BytesIO(json.dumps({"status": "ok"}).encode())
                    response.status = 200
                    return response

                with patch.object(mac_helper, "TEMP_DIR", folder), \
                     patch("urllib.request.urlopen", side_effect=upload) as transfer:
                    handler.do_POST()
                transfer.assert_called_once()
                result = handler._send_json.call_args.args
                self.assertEqual(result[0]["uploaded"], success)
                saved = list(folder.glob("pendiente_*/*.mp4"))
                if success:
                    self.assertFalse(saved)
                else:
                    self.assertEqual(result[1], 502)
                    self.assertEqual(len(saved), 1)
                    self.assertIn(b"ftyp", saved[0].read_bytes()[:32])
