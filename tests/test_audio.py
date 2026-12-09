import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.audio import parse_probe, probe_audio, PROBE_TIMEOUT_SECONDS
from app.config import Settings
from app.main import create_app
from test_uploads import AUDIO, FIELDS, IMAGE


def metadata():
    return {"format": {"format_name": "wav", "duration": "0.025", "size": str(len(AUDIO)),
                       "bit_rate": "128000", "tags": {"creation_time": "2026-09-28T00:00:00Z"}},
            "streams": [{"index": 0, "codec_type": "audio", "codec_name": "pcm_s16le",
                         "sample_rate": "8000", "channels": 1, "duration": "0.025",
                         "duration_ts": 200, "time_base": "1/8000", "bit_rate": "128000"}]}


class ParsingTests(unittest.TestCase):
    def test_complete_and_optional_fields(self):
        result = parse_probe(json.dumps(metadata()))
        self.assertEqual(result["duration_seconds"], 0.025)
        self.assertEqual(result["duration_human"], "00:00:00.02")
        self.assertEqual(result["audio_codec"], "pcm_s16le")
        self.assertEqual(result["sample_rate"], 8000)
        self.assertEqual(result["channels"], 1)
        self.assertEqual(result["bitrate"], 128000)
        self.assertEqual(result["stream_count"], 1)
        self.assertIsNone(result["channel_layout"])
        self.assertFalse(result["creation_time"]["trusted"])
        self.assertEqual(result["warnings"], [])

    def test_bad_json_structure_and_no_audio(self):
        for payload in ("{broken", "null", "[]", '{"streams":{}}', '{"streams":[null]}',
                        '{"streams":[]}', '{"streams":[{"codec_type":"video"}]}'):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_probe(payload)

    def test_invalid_numbers_do_not_escape_as_nan_or_infinity(self):
        for value in ("N/A", "NaN", "Infinity", "-1", True, {}, "1e999", "0"):
            data = metadata()
            data["format"]["duration"] = value
            data["streams"][0].update(duration=value, duration_ts=value, sample_rate=value, channels=value)
            result = parse_probe(json.dumps(data))
            self.assertIsNone(result["duration_seconds"])
            self.assertIsNone(result["sample_rate"])
            self.assertIsNone(result["channels"])
            json.dumps(result, allow_nan=False)

    def test_duration_disagreement_fallback_and_multiple_streams(self):
        data = metadata()
        data["format"]["duration"] = "100"
        data["streams"].insert(0, {"index": 3, "codec_type": "video"})
        result = parse_probe(json.dumps(data))
        self.assertEqual(result["selected_audio_stream_index"], 0)
        self.assertEqual(result["stream_count"], 2)
        self.assertEqual(result["duration_seconds"], 0.025)
        self.assertIn("disagree", result["warnings"][0])
        data["streams"][1].pop("duration")
        self.assertEqual(parse_probe(json.dumps(data))["duration_source"], "stream_time_base")
        data["streams"][1].pop("duration_ts")
        self.assertEqual(parse_probe(json.dumps(data))["duration_source"], "container")

    def test_unknown_tags_and_filename_are_not_copied(self):
        data = metadata()
        data["format"].update(filename="C:/private/audio.wav", tags={"title": "private", "creation_time": "bad\ntext"})
        result = parse_probe(json.dumps(data))
        self.assertIsNone(result["creation_time"]["container"])
        self.assertNotIn("private", json.dumps(result))

    def test_first_recognized_audio_and_stream_creation_time(self):
        data = metadata()
        data["streams"].insert(0, {"codec_type": "audio", "codec_name": "unknown"})
        data["streams"][1].update(channel_layout="mono", tags={"creation_time": "2026-09-28T12:00:00Z"})
        result = parse_probe(json.dumps(data))
        self.assertEqual(result["channel_layout"], "mono")
        self.assertEqual(result["creation_time"]["audio_stream"], "2026-09-28T12:00:00Z")
        self.assertEqual(result["selected_audio_stream_index"], 0)

    def test_excessive_json_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_probe(" " * (1024 * 1024 + 1))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.client = self.enterContext(TestClient(create_app(self.settings)))

    def upload(self, audio=AUDIO):
        response = self.client.post("/api/lectures", data=FIELDS, files=[
            ("audio", ("lecture.wav", audio, "audio/wav")),
            ("images", ("photo.png", IMAGE, "image/png")),
        ])
        self.assertEqual(response.status_code, 201, response.text)
        session = response.json()
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        self.assertEqual((root / "original/audio/lecture.wav").read_bytes(), audio)
        self.assertEqual(session["uploaded_files"]["audio"]["sha256"], hashlib.sha256(audio).hexdigest())
        self.assertEqual((root / "original/images/photo.png").read_bytes(), IMAGE)
        self.assertEqual(json.loads((root / "session.json").read_text(encoding="utf-8")), session)
        self.assertEqual(self.client.get(f'/api/lectures/{session["lecture_id"]}').json(), session)
        self.assertNotIn(str(self.settings.data_root), response.text)
        return session, root

    def test_success_argument_list_safety_and_originals(self):
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(metadata()), stderr="")
        with patch("app.audio.shutil.which", return_value="ffprobe.exe"), patch("app.audio.subprocess.run", return_value=completed) as run:
            session, root = self.upload()
        self.assertEqual(session["processing_status"], "probed")
        probe = session["audio_probe"]
        self.assertTrue(probe["success"])
        self.assertIn("+00:00", probe["probed_at"])
        args, kwargs = run.call_args
        self.assertIsInstance(args[0], list)
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["timeout"], PROBE_TIMEOUT_SECONDS)
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(args[0][-1], str(root / "original/audio/lecture.wav"))
        for option, value in (("-of", "json"), ("-protocol_whitelist", "file"),
                              ("-format_whitelist", "mov,mp3,wav,aac"), ("-enable_drefs", "0")):
            self.assertEqual(args[0][args[0].index(option) + 1], value)

    def test_missing_executable(self):
        with patch("app.audio.shutil.which", return_value=None), patch("app.audio.subprocess.run") as run:
            session, _ = self.upload()
        run.assert_not_called()
        self.assertFalse(session["audio_probe"]["success"])

    @unittest.skipUnless(__import__("os").name == "nt", "Windows native executable policy")
    def test_batch_executable_is_refused(self):
        with patch("app.audio.shutil.which", return_value="ffprobe.cmd"), patch("app.audio.subprocess.run") as run:
            session, _ = self.upload()
        run.assert_not_called()
        self.assertIn("native .exe", session["audio_probe"]["error"])

    def test_size_disagreement_and_private_diagnostics(self):
        data = metadata()
        data["format"]["size"] = "1"
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr="private path " * 1000)
        with patch("app.audio.shutil.which", return_value="ffprobe.exe"), patch("app.audio.subprocess.run", return_value=completed):
            session, root = self.upload()
        self.assertTrue(session["audio_probe"]["success"])
        self.assertIn("size differs", session["audio_probe"]["media_metadata"]["warnings"][0])
        self.assertEqual(len((root / "probe.stderr.txt").read_text()), 4096)
        self.assertEqual(self.client.get(f'/data/lectures/{session["lecture_id"]}/probe.stderr.txt').status_code, 404)

    def test_invalid_media_timeout_bad_json_and_execution_failure(self):
        failures = [SimpleNamespace(returncode=1, stdout="{}", stderr="C:/private/audio.wav: invalid media"),
                    SimpleNamespace(returncode=0, stdout="{bad", stderr=""),
                    SimpleNamespace(returncode=0, stdout='{"streams":[]}', stderr=""),
                    subprocess.TimeoutExpired("ffprobe", 30, stderr=b"C:/private/audio.wav"),
                    OSError("C:/private/ffprobe.exe")]
        for failure in failures:
            with self.subTest(failure=failure), patch("app.audio.shutil.which", return_value="ffprobe.exe"):
                kwargs = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch("app.audio.subprocess.run", **kwargs):
                    session, root = self.upload(b"not audio")
                self.assertEqual(session["processing_status"], "probe_failed")
                self.assertNotIn("private", json.dumps(session))
                if (root / "probe.stderr.txt").exists():
                    self.assertIn("private", (root / "probe.stderr.txt").read_text())

    def test_unsafe_audio_path_never_invokes_tool(self):
        with patch("app.audio.shutil.which", return_value=None):
            session, _ = self.upload()
        session["original_audio_filename"] = "../outside.wav"
        with patch("app.audio.subprocess.run") as run:
            self.assertFalse(probe_audio(self.settings, session)["success"])
        run.assert_not_called()

    def test_failed_probe_metadata_write_retains_accepted_session(self):
        with patch("app.audio.shutil.which", return_value=None), patch("app.uploads.save_probe", side_effect=OSError("disk full")):
            response = self.client.post("/api/lectures", data=FIELDS, files={"audio": ("lecture.wav", AUDIO, "audio/wav")})
        self.assertEqual(response.status_code, 503)
        root = next((self.settings.data_root / "lectures").iterdir())
        self.assertEqual((root / "original/audio/lecture.wav").read_bytes(), AUDIO)
        self.assertEqual(json.loads((root / "session.json").read_text())["processing_status"], "probing")

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe is not installed on PATH")
    def test_real_generated_wav_and_invalid_media(self):
        session, _ = self.upload()
        self.assertTrue(session["audio_probe"]["success"], session)
        self.assertAlmostEqual(session["audio_probe"]["media_metadata"]["duration_seconds"], 0.025)
        invalid, _ = self.upload(b"not audio")
        self.assertFalse(invalid["audio_probe"]["success"])


if __name__ == "__main__":
    unittest.main()
