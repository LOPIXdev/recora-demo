from copy import deepcopy
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import create_app
from app.storage import save_visual_clock_offset
import test_archives


class ResultsTests(unittest.TestCase):
    def setUp(self):
        self.harness = test_archives.ArchiveTests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.settings = self.harness.settings
        self.session, self.root = self.harness.lecture([2, 1502, 1508, None], duration=1510)
        self.client = self.enterContext(TestClient(create_app(self.settings)))
        self.base = f"/api/lectures/{self.session['lecture_id']}"

    def prepare(self):
        response = self.client.post(self.base + "/prepare-results")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def report(self, data):
        result_id = data["parts"][0]["downloads"]["audio"]["url"].split("/results/")[1].split("/")[0]
        path = self.root / "generated/results" / result_id / "results.json"
        return json.loads(path.read_text(encoding="utf-8")), path

    def test_unprepared_get_is_read_only_and_page_is_compact(self):
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        response = self.client.get(self.base + "/results")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "not_prepared")
        self.assertTrue(data["can_prepare"])
        self.assertEqual(data["part_count"], 2)
        self.assertEqual(data["visual_count"], 4)
        self.assertIsNone(data["full_archive"])
        for part in data["parts"]:
            self.assertTrue(all(link is None for link in part["downloads"].values()))
        after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        page = self.client.get(f"/lectures/{self.session['lecture_id']}")
        self.assertEqual(page.status_code, 200)
        self.assertIn('width=device-width, initial-scale=1, viewport-fit=cover', page.text)
        self.assertIn('id="part-cards"', page.text)
        self.assertIn('id="full-archive"', page.text)
        self.assertIn('rel="icon" href="/static/assets/favicon.svg?v=', page.text)
        self.assertIn("Visual Timeline", page.text)
        self.assertNotIn("PROCESS LECTURE", page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        script = self.client.get("/static/results.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("Download Audio", script.text)
        self.assertIn("Download Manifest", script.text)
        self.assertIn("Download Part ZIP", script.text)
        self.assertNotIn("innerHTML", script.text)
        self.assertNotIn(".blob()", script.text)
        css = self.client.get("/static/styles.css").text
        self.assertIn("min-height: 48px", css)

    def test_prepared_summary_downloads_headers_and_unchanged_sources(self):
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        data = self.prepare()
        self.assertEqual(data["status"], "ready")
        self.assertEqual(data["master_duration"], "00:25:10")
        self.assertEqual([p["visual_count"] for p in data["parts"]], [2, 2])
        self.assertTrue(data["warnings"])
        self.assertEqual(len(data["visual_timeline"]), 4)
        self.assertEqual(data, self.client.get(self.base + "/results").json())
        self.assertNotIn(str(self.root), json.dumps(data))
        self.assertNotIn("path", data)
        for index, part in enumerate(data["parts"], 1):
            for kind, mime in (("audio", "audio/mp4"), ("manifest", "text/markdown"),
                               ("manifest-json", "application/json"), ("zip", "application/zip")):
                response = self.client.get(part["downloads"][kind]["url"])
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(mime, response.headers["content-type"])
                self.assertIn("attachment;", response.headers["content-disposition"])
                self.assertIn(f"part_{index:02d}", response.headers["content-disposition"])
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertEqual(len(response.content), part["downloads"][kind]["size_bytes"])
            response = self.client.get(part["visuals"][0]["download"]["url"])
            self.assertEqual(response.status_code, 200)
            self.assertIn("attachment;", response.headers["content-disposition"])
        audio_url = data["parts"][0]["downloads"]["audio"]["url"]
        self.assertEqual(self.client.get(audio_url, headers={"Range": "bytes=0-4"}).status_code, 206)
        response = self.client.get(data["full_archive"]["url"])
        self.assertEqual(response.status_code, 200)
        self.assertIn("RECORA_2026-09-28_FULL_ARCHIVE.zip", response.headers["content-disposition"])
        self.assertEqual(len(response.content), data["full_archive"]["size_bytes"])
        for path, facts in before.items():
            if path.name != "session.json":
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), facts)
        self.assertEqual(self.client.get(self.base).json()["processing_status"], "ready")

    def test_invalid_ids_kinds_traversal_and_cross_lecture_are_denied(self):
        data = self.prepare()
        report, _ = self.report(data)
        prefix = f"{self.base}/results/{report['result_id']}"
        for url in ("/lectures/not-a-lecture", "/api/lectures/not-a-lecture/results",
                    self.base + "/results/invalid/parts/1/audio", prefix + "/parts/0/audio",
                    prefix + "/parts/999/audio", prefix + "/parts/1/session.json",
                    prefix + "/parts/1/%2e%2e%5c.env", prefix + "/parts/1/C%3A%5cWindows",
                    prefix + "/parts/1/visuals/img_003", prefix + "/parts/1/visuals/img_004",
                    prefix + "/parts/1/visuals/%2e%2e%5csecret", "/static/%2e%2e/results.py"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertIn(response.status_code, (404, 422))
                self.assertNotIn("Traceback", response.text)
                self.assertNotIn(str(self.settings.data_root), response.text)
        audio_url = data["parts"][0]["downloads"]["audio"]["url"]
        # Arbitrary extra query parameters cannot change which recorded file is served.
        response = self.client.get(audio_url + "?path=../../.env&filename=secret.env")
        self.assertEqual(response.content, self.client.get(audio_url).content)
        self.assertNotIn("secret.env", response.headers["content-disposition"])
        other_id = "e" * 32
        other = self.root.parent / other_id
        shutil.copytree(self.root, other)
        session = deepcopy(self.session)
        session["lecture_id"] = other_id
        session["audio_exports"]["lecture_id"] = other_id
        (other / "session.json").write_text(json.dumps(session), encoding="utf-8")
        response = self.client.get(audio_url.replace(self.session["lecture_id"], other_id))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("immutable master audio", response.text)

    def test_missing_files_controlled_download_errors_and_status(self):
        data = self.prepare()
        report, _ = self.report(data)
        package = self.root / "generated" / report["package_id"] / "chatgpt_packages/part_01"
        archive = self.root / "generated/archives" / report["archive_run_id"]
        cases = [(package / "audio.m4a", data["parts"][0]["downloads"]["audio"]["url"]),
                 (package / "manifest.md", data["parts"][0]["downloads"]["manifest"]["url"]),
                 (archive / "part_01.zip", data["parts"][0]["downloads"]["zip"]["url"]),
                 (archive / "full_archive.zip", data["full_archive"]["url"])]
        for path, url in cases:
            with self.subTest(path=path):
                content = path.read_bytes()
                path.unlink()
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertIn("missing", response.json()["detail"])
                self.assertNotIn(str(path), response.text)
                self.assertEqual(self.client.get(self.base + "/results").json()["status"], "attention_required")
                path.write_bytes(content)

    def test_changed_content_same_size_refused_and_corrupt_index_is_controlled(self):
        data = self.prepare()
        report, index_path = self.report(data)
        zip_path = self.root / "generated/archives" / report["archive_run_id"] / "part_01.zip"
        original = zip_path.read_bytes()
        zip_path.write_bytes(b"X" + original[1:])
        self.assertEqual(self.client.get(data["parts"][0]["downloads"]["zip"]["url"]).status_code, 409)
        report["package_id"] = "../../.env"
        index_path.write_text(json.dumps(report), encoding="utf-8")
        self.assertEqual(self.client.get(data["parts"][0]["downloads"]["audio"]["url"]).status_code, 503)
        index_path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.client.get(data["full_archive"]["url"]).status_code, 503)
        self.assertEqual(self.client.get(self.base + "/results").status_code, 200)

    def test_timing_edits_invalidate_downloads_and_reprepare_preserves_archives(self):
        data = self.prepare()
        report, _ = self.report(data)
        old = self.root / "generated/archives" / report["archive_run_id"] / "full_archive.zip"
        original = old.read_bytes()
        save_visual_clock_offset(self.settings, self.session["lecture_id"], 1)
        self.assertEqual(self.client.get(data["full_archive"]["url"]).status_code, 409)
        self.assertEqual(self.client.get(self.base + "/results").json()["status"], "not_prepared")
        new_data = self.prepare()
        self.assertNotEqual(new_data["full_archive"]["url"], data["full_archive"]["url"])
        self.assertEqual(old.read_bytes(), original)
        self.assertEqual(self.client.get(new_data["full_archive"]["url"]).status_code, 200)

    def test_busy_storage_failure_and_incomplete_processing(self):
        self.client.app.state.processing_lock.acquire()
        try:
            self.assertEqual(self.client.post(self.base + "/prepare-results").status_code, 409)
        finally:
            self.client.app.state.processing_lock.release()
        with patch("app.main.prepare_results", side_effect=OSError("disk full")):
            self.assertEqual(self.client.post(self.base + "/prepare-results").status_code, 503)
        self.session["audio_exports"]["success"] = False
        (self.root / "session.json").write_text(json.dumps(self.session), encoding="utf-8")
        data = self.client.get(self.base + "/results").json()
        self.assertEqual(data["status"], "not_ready")
        self.assertFalse(data["can_prepare"])
        self.assertEqual(self.client.post(self.base + "/prepare-results").status_code, 409)


if __name__ == "__main__":
    unittest.main()
