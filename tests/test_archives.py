import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from app.archives import export_archives, member_name, _write_zip, ZIP_DATE
from app.config import Settings
from app.packages import assemble_packages
from app.storage import UploadError, save_processing
import test_packages
import test_visual_parts


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.harness = test_packages.PackageTests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.settings = self.harness.settings

    def lecture(self, seconds=(), duration=10, derived=False):
        session, root = self.harness.lecture(seconds, duration)
        original = root / "original/audio/lecture.wav"
        data = original.read_bytes()
        audio = {"filename": "lecture.wav", "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        session["uploaded_files"]["audio"] = audio
        source_data = data
        if derived:
            source_data = b"accepted processed master audio"
            filename = f"processed/{session['audio_processing']['run_id']}/normalized.m4a"
            path = root / filename
            path.parent.mkdir(parents=True)
            path.write_bytes(source_data)
            session["audio_processing"].update(output_source="derived", status="success", output_filename=filename)
            session["audio_segmentation"]["source"].update(kind="derived", filename=filename)
        digest = hashlib.sha256(source_data).hexdigest()
        session["audio_processing"].update(output_sha256=digest, output_size_bytes=len(source_data))
        session["audio_segmentation"]["source"]["sha256"] = digest
        session["audio_exports"]["source"] = dict(session["audio_segmentation"]["source"])
        (root / "generated" / session["audio_exports"]["run_id"] / "segmentation.json").write_text(
            json.dumps(session["audio_exports"]), encoding="utf-8")
        (root / "session.json").write_text(json.dumps(session), encoding="utf-8")
        return session, root

    def export(self, session, root):
        response = export_archives(self.settings, session)
        files = {record["filename"]: root / record["path"] for record in response["archives"]}
        return response, files

    def test_part_zip_exact_contents_and_empty_visuals(self):
        session, root = self.lecture()
        package_result = assemble_packages(self.settings, session)
        package = root / package_result["parts"][0]
        response, files = self.export(session, root)
        self.assertEqual(set(files), {"part_01.zip", "full_archive.zip"})
        with zipfile.ZipFile(files["part_01.zip"]) as archive:
            self.assertEqual(archive.namelist(), ["audio.m4a", "manifest.json", "manifest.md", "visuals/"])
            for name in archive.namelist():
                if not name.endswith("/"):
                    self.assertEqual(archive.read(name), (package / name).read_bytes())
        for record in response["archives"]:
            self.assertEqual(record["size_bytes"], files[record["filename"]].stat().st_size)
            self.assertGreater(record["size_bytes"], 0)
            self.assertEqual(record["sha256"], hashlib.sha256(files[record["filename"]].read_bytes()).hexdigest())

    def test_full_archive_allowlist_extract_original_hashes_and_derived_master(self):
        session, root = self.lecture([2, None], derived=True)
        # Deliberate noise at lecture, project, package-neighbor and other-lecture levels.
        for name in (".env", "secret.txt", "temp/unfinished.wav", "__pycache__/cache.pyc",
                     ".venv/secrets.txt", "app/main.py", "generated/old-run/old.mp3"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"MUST NOT BE ARCHIVED")
        other = self.settings.data_root / "lectures" / ("0" * 32) / "original/audio/unrelated.wav"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"OTHER LECTURE")
        _, files = self.export(session, root)
        with zipfile.ZipFile(files["full_archive.zip"]) as archive:
            names = archive.namelist()
            required = {"original/audio/lecture.wav", "original/images/img_001.HEIC", "original/images/img_002.HEIC",
                session["audio_processing"]["output_filename"], "manifest.json", "manifest.md", "session.json", "README.txt",
                "part_manifests/part_01/manifest.json", "part_manifests/part_01/manifest.md",
                "metadata/visual_alignment.json", "metadata/audio_processing.json", "metadata/audio_segmentation.json",
                "metadata/audio_exports.json", f"generated/{session['audio_exports']['run_id']}/audio_parts/part_01.m4a",
                "chatgpt_packages/part_01/audio.m4a", "chatgpt_packages/part_01/manifest.json",
                "chatgpt_packages/part_01/manifest.md", "chatgpt_packages/part_01/visuals/",
                "chatgpt_packages/part_01/visuals/V001_00h00m02s_img_001.heic"}
            self.assertEqual(set(names), required)
            self.assertEqual(json.loads(archive.read("manifest.json"))["visual_count"], 2)
            self.assertIn("visual_part_mapping", json.loads(archive.read("metadata/visual_alignment.json")))
            self.assertEqual(json.loads(archive.read("session.json"))["lecture_id"], session["lecture_id"])
            with tempfile.TemporaryDirectory() as directory:
                archive.extractall(directory)
                for uploaded, prefix in [(session["uploaded_files"]["audio"], "original/audio"),
                                         *[(image, "original/images") for image in session["uploaded_files"]["images"]]]:
                    copied = Path(directory) / prefix / uploaded["filename"]
                    self.assertEqual(hashlib.sha256(copied.read_bytes()).hexdigest(), uploaded["sha256"])
                processed = Path(directory) / session["audio_processing"]["output_filename"]
                self.assertEqual(hashlib.sha256(processed.read_bytes()).hexdigest(), session["audio_processing"]["output_sha256"])

    def test_skipped_master_stored_once_and_readme_explains(self):
        session, root = self.lecture()
        _, files = self.export(session, root)
        with zipfile.ZipFile(files["full_archive.zip"]) as archive:
            self.assertIn("original/audio/lecture.wav", archive.namelist())
            self.assertFalse(any(name.startswith("processed/") for name in archive.namelist()))
            self.assertIn("also the processed master, stored once", archive.read("README.txt").decode())

    def test_overlap_each_part_contains_only_its_package_and_local_times(self):
        session, root = self.lecture([2, 1502, 1508], duration=1510)
        packages = assemble_packages(self.settings, session)
        _, files = self.export(session, root)
        shared = []
        for index in (1, 2):
            package = root / packages["parts"][index - 1]
            expected = {p.relative_to(package).as_posix() + ("/" if p.is_dir() else "") for p in package.rglob("*")}
            with zipfile.ZipFile(files[f"part_{index:02d}.zip"]) as archive:
                self.assertEqual(set(archive.namelist()), expected)
                document = json.loads(archive.read("manifest.json"))
                visual = next(v for v in document["parts"][0]["included_visuals"] if v["visual_id"] == "img_002")
                shared.append(visual)
                self.assertEqual(hashlib.sha256(archive.read(visual["package_filename"])).hexdigest(), visual["package_sha256"])
        self.assertEqual([v["local_seconds"] for v in shared], [1502, 2])
        self.assertEqual([v["inclusion"] for v in shared], ["overlap-context", "primary"])

    def test_safe_sorted_paths_fixed_zip_metadata_and_unicode(self):
        session, root = self.lecture([2])
        image = session["uploaded_files"]["images"][0]
        original_path = root / "original/images" / image["filename"]
        filename = "görsel_İstanbul.HEIC"
        original_path.rename(original_path.with_name(filename))
        image["filename"] = filename
        session["image_metadata"][0]["filename"] = filename
        _, files = self.export(session, root)
        for path in files.values():
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.namelist(), sorted(archive.namelist()))
                for info in archive.infolist():
                    name = info.filename
                    self.assertFalse(name.startswith(("/", "\\")))
                    self.assertNotIn(":", name)
                    self.assertNotIn("\\", name)
                    self.assertNotIn("..", name.split("/"))
                    self.assertEqual(info.date_time, ZIP_DATE)
                    self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                    self.assertEqual(info.create_system, 3)
        with zipfile.ZipFile(files["full_archive.zip"]) as archive:
            self.assertIn("original/images/" + filename, archive.namelist())

    def test_rebuild_preserves_all_sources_and_produces_identical_zip_bytes(self):
        session, root = self.lecture([2])
        assemble_packages(self.settings, session)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
        first_response, first = self.export(session, root)
        prior = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in first.values()}
        second_response, second = self.export(session, root)
        self.assertNotEqual(first_response["run_id"], second_response["run_id"])
        for name in first:
            self.assertEqual(first[name].read_bytes(), second[name].read_bytes())
        for p, facts in {**before, **prior}.items():
            self.assertEqual((p.read_bytes(), p.stat().st_mtime_ns), facts)

    def test_failed_rebuild_never_deletes_sources_or_completed_archives(self):
        session, root = self.lecture([2])
        _, first = self.export(session, root)
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        def failed_write(path, entries):
            path.write_bytes(b"unfinished ZIP")
            raise OSError("disk full")
        with patch("app.archives._write_zip", failed_write):
            with self.assertRaises(OSError):
                export_archives(self.settings, session)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        directories = list((root / "generated/archives").iterdir())
        self.assertEqual(sum(not p.name.startswith("pending_") for p in directories), 1)
        _, second = self.export(session, root)
        for name in first:
            self.assertEqual(first[name].read_bytes(), second[name].read_bytes())

    def test_changed_source_during_archive_and_verification_failure_are_unpublished(self):
        session, root = self.lecture([2])
        def changed_write(path, entries):
            _write_zip(path, entries)
            (root / "original/audio/lecture.wav").write_bytes(b"external modification")
        with patch("app.archives._write_zip", changed_write):
            with self.assertRaises(UploadError):
                export_archives(self.settings, session)
        self.assertTrue(all(p.name.startswith("pending_") for p in (root / "generated/archives").iterdir()))

    def test_invalid_original_media_and_unsafe_paths_are_refused(self):
        for names in ((), ("../secret",), ("..", "secret"), ("/absolute",), ("C:", "secret"),
                      ("\\\\host", "secret"), ("safe", "bad\\name"), ("secret\x00",), (".",), ("",)):
            with self.subTest(names=names), self.assertRaises(UploadError):
                member_name(names)
        session, root = self.lecture()
        (root / "original/audio/lecture.wav").write_bytes(b"altered")
        with self.assertRaises(UploadError):
            export_archives(self.settings, session)
        self.assertFalse((root / "generated/archives").exists())

    def test_package_document_change_after_validation_is_refused(self):
        session, root = self.lecture([2])
        real_assemble = assemble_packages
        def altered_package(settings, current):
            result = real_assemble(settings, current)
            (root / result["parts"][0] / "manifest.json").write_text("{}")
            return result
        with patch("app.archives.assemble_packages", altered_package):
            with self.assertRaises(UploadError):
                export_archives(self.settings, session)
        self.assertFalse((root / "generated/archives").exists())


class ArchiveAPITests(unittest.TestCase):
    def setUp(self):
        self.harness = test_visual_parts.VisualPartAPITests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.client, self.settings = self.harness.client, self.harness.settings

    def test_action_current_metadata_sizes_busy_and_storage_failure(self):
        session, root = self.harness.exported_lecture()
        session = save_processing(self.settings, session, {**session["audio_processing"],
            "output_filename": session["audio_exports"]["source"]["filename"],
            "output_size_bytes": session["uploaded_files"]["audio"]["size_bytes"]})
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
        url = f"/api/lectures/{session['lecture_id']}/export-archives"
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["archives"]), 4)
        for record in response.json()["archives"]:
            self.assertEqual((root / record["path"]).stat().st_size, record["size_bytes"])
        for p, facts in before.items():
            if p.name != "session.json":
                self.assertEqual((p.read_bytes(), p.stat().st_mtime_ns), facts)
        self.assertEqual(self.client.get(f"/api/lectures/{session['lecture_id']}").json()["processing_status"],
                         "ready")
        self.client.app.state.processing_lock.acquire()
        try:
            self.assertEqual(self.client.post(url).status_code, 409)
        finally:
            self.client.app.state.processing_lock.release()
        with patch("app.main.export_archives", side_effect=OSError("disk full")):
            self.assertEqual(self.client.post(url).status_code, 503)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post("/api/lectures/" + "0" * 32 + "/export-archives").status_code, 404)


if __name__ == "__main__":
    unittest.main()
