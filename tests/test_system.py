import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.diagnostics import data_status, tool_status
from app.main import create_app


class SystemTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.settings = Settings(data_root=self.root / "data")

    def test_health_and_startup_folders(self):
        with TestClient(create_app(self.settings)) as client:
            response = client.get("/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "ok", "app": "recora"})
            for name in ("inbox", "lectures", "temp"):
                self.assertTrue((self.settings.data_root / name).is_dir())

    @patch("app.diagnostics.shutil.which", return_value=None)
    def test_status_with_missing_tools_is_safe(self, _which):
        with TestClient(create_app(self.settings)) as client:
            response = client.get("/api/system/status")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"status", "app", "python", "ffmpeg", "ffprobe", "data"})
        self.assertEqual(payload["status"], "attention_required")
        self.assertTrue(payload["data"]["writable"])
        self.assertTrue(payload["python"]["supported"])
        for name in ("ffmpeg", "ffprobe"):
            self.assertFalse(payload[name]["available"])
            self.assertIsNone(payload[name]["version"])
            self.assertIn("manually", payload[name]["message"])
        self.assertNotIn(str(self.root), response.text)

    @patch("app.diagnostics.shutil.which", return_value="C:/private/bin/ffmpeg.exe")
    @patch("app.diagnostics.subprocess.run")
    def test_tool_version_hides_build_details_and_uses_safe_arguments(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 0, "ffmpeg version 7.1 Copyright\nconfiguration: C:/private/build", "")
        payload = tool_status("ffmpeg", "ffmpeg")
        self.assertEqual(payload["version"], "7.1")
        self.assertNotIn("private", json.dumps(payload))
        self.assertEqual(run.call_args.args[0], ["C:/private/bin/ffmpeg.exe", "-version"])
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    @patch("app.diagnostics.shutil.which", return_value="ffmpeg.exe")
    @patch("app.diagnostics.subprocess.run", side_effect=subprocess.TimeoutExpired("private", 5))
    def test_timeout_is_safe(self, _run, _which):
        payload = tool_status("ffmpeg", "ffmpeg")
        self.assertFalse(payload["available"])
        self.assertIn("timed out", payload["message"])
        self.assertNotIn("private", json.dumps(payload))

    @patch("app.diagnostics.shutil.which", return_value="ffmpeg.exe")
    @patch("app.diagnostics.subprocess.run")
    def test_failed_version_check_is_unavailable(self, run, _which):
        run.return_value = subprocess.CompletedProcess([], 1, "ffmpeg version 7.1", "private error")
        self.assertFalse(tool_status("ffmpeg", "ffmpeg")["available"])

    @patch("app.diagnostics.shutil.which", side_effect=["ffmpeg.exe", "ffprobe.exe"] * 2)
    @patch("app.diagnostics.subprocess.run")
    def test_status_when_all_prerequisites_are_ready(self, run, _which):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "ffmpeg version 7.1 Copyright", ""),
            subprocess.CompletedProcess([], 0, "ffprobe version 7.1 Copyright", ""),
        ] * 2  # Startup readiness and the explicit diagnostics request.
        with TestClient(create_app(self.settings)) as client:
            payload = client.get("/api/system/status").json()
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["ffprobe"]["available"])
        self.assertEqual(payload["ffprobe"]["version"], "7.1")

    @unittest.skipUnless(os.name == "nt", "Windows executable policy")
    @patch("app.diagnostics.shutil.which", return_value="ffmpeg.bat")
    @patch("app.diagnostics.subprocess.run")
    def test_windows_batch_tool_is_not_executed(self, run, _which):
        self.assertFalse(tool_status("ffmpeg", "ffmpeg")["available"])
        run.assert_not_called()

    def test_status_when_data_root_is_a_file(self):
        self.settings.data_root.write_text("existing content", encoding="utf-8")
        with patch("app.diagnostics.shutil.which", return_value=None):
            with TestClient(create_app(self.settings)) as client:
                payload = client.get("/api/system/status").json()
        self.assertFalse(payload["data"]["writable"])
        self.assertEqual(self.settings.data_root.read_text(), "existing content")

    def test_config_relative_paths_are_project_relative(self):
        (self.root / "config.local.json").write_text(
            json.dumps({"data_root": "media", "ffmpeg_path": "tools/ffmpeg.exe"}), encoding="utf-8")
        settings = load_settings(self.root)
        self.assertEqual(settings.data_root, (self.root / "media").resolve())
        self.assertEqual(settings.ffmpeg_path, str((self.root / "tools/ffmpeg.exe").resolve()))

    def test_invalid_configuration_is_rejected(self):
        for content in ('[]', '{"unknown": "value"}', '{"data_root": ""}', '{"data_root": 42}', '{broken'):
            with self.subTest(content=content):
                (self.root / "config.local.json").write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_settings(self.root)

    def test_escaping_child_path_is_rejected_before_writes(self):
        self.settings.data_root.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (self.settings.data_root / "inbox").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Creating directory symlinks is not permitted on this host.")
        self.assertFalse(data_status(self.settings.data_root)["writable"])
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.settings.data_root / "lectures").exists())


if __name__ == "__main__":
    unittest.main()
