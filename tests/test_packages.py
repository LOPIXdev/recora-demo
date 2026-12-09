from copy import deepcopy
import hashlib
import json
import shutil
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.config import Settings
from app.exports import POLICY
from app.manifests import build_manifest, render_manifest_md
from app.packages import assemble_packages, visual_filename
from app.storage import UploadError, save_processing
import test_manifests
import test_visual_parts


class PackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = Settings(data_root=Path(temp.name) / "data")

    def lecture(self, seconds=(), duration=10):
        session = test_manifests.manifest_session(seconds, duration)
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        originals = root / "original" / "images"
        originals.mkdir(parents=True)
        uploads = []
        for image in session["image_metadata"]:
            data = ("original image " + image["image_id"]).encode() + b"\0\xff\x80"
            path = originals / image["filename"]
            path.write_bytes(data)
            record = {"filename": image["filename"], "size_bytes": len(data),
                      "sha256": hashlib.sha256(data).hexdigest()}
            uploads.append(record)
        session["uploaded_files"] = {"images": uploads}
        audio = root / "original" / "audio" / "lecture.wav"
        audio.parent.mkdir()
        audio.write_bytes(b"immutable master audio - never packaged")
        exported = root / "generated" / session["audio_exports"]["run_id"]
        parts_path = exported / "audio_parts"
        parts_path.mkdir(parents=True)
        session["audio_exports"]["policy"] = POLICY
        for part in session["audio_exports"]["parts"]:
            data = f"audio for exported part {part['part_index']}".encode()
            (parts_path / part["filename"]).write_bytes(data)
            part.update(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        (exported / "segmentation.json").write_text(json.dumps(session["audio_exports"]), encoding="utf-8")
        (root / "session.json").write_text(json.dumps(session), encoding="utf-8")
        return session, root

    def assemble(self, session, root):
        result = assemble_packages(self.settings, session)
        directory = root / result["directory"]
        docs = [json.loads((directory / f"part_{part['part_index']:02d}" / "manifest.json").read_text(encoding="utf-8"))
                for part in session["audio_exports"]["parts"]]
        return result, directory, docs

    def test_zero_visuals_exact_audio_and_manifest_agreement(self):
        session, root = self.lecture()
        _, packages, docs = self.assemble(session, root)
        package = packages / "part_01"
        self.assertEqual({p.name for p in package.iterdir()}, {"audio.m4a", "manifest.md", "manifest.json", "visuals"})
        self.assertEqual(list((package / "visuals").iterdir()), [])
        source = root / "generated" / session["audio_exports"]["run_id"] / "audio_parts" / "part_01.m4a"
        self.assertEqual((package / "audio.m4a").read_bytes(), source.read_bytes())
        self.assertNotEqual((package / "audio.m4a").read_bytes(), (root / "original/audio/lecture.wav").read_bytes())
        self.assertEqual(docs[0]["parts"][0]["included_visuals"], [])
        self.assertEqual((package / "manifest.md").read_text(encoding="utf-8"), render_manifest_md(docs[0]))
        self.assertIn("Package audio: audio.m4a", (package / "manifest.md").read_text(encoding="utf-8"))

    def test_several_visuals_names_membership_hashes_and_original_filename(self):
        session, root = self.lecture([9, 1, 4])
        session["image_metadata"][1]["original_filename"] = "My original photo.HEIC"
        _, packages, docs = self.assemble(session, root)
        visuals = docs[0]["parts"][0]["included_visuals"]
        self.assertEqual([v["visual_id"] for v in visuals], ["img_002", "img_003", "img_001"])
        self.assertEqual([Path(v["package_filename"]).name for v in visuals], [
            "V001_00h00m01s_img_002.heic", "V002_00h00m04s_img_003.heic", "V003_00h00m09s_img_001.heic"])
        self.assertEqual(visuals[0]["original_filename"], "My original photo.HEIC")
        self.assertEqual({p.name for p in (packages / "part_01/visuals").iterdir()},
                         {Path(v["package_filename"]).name for v in visuals})
        for visual in visuals:
            source = root / "original/images" / visual["stored_filename"]
            copied = packages / "part_01" / visual["package_filename"]
            self.assertEqual(source.read_bytes(), copied.read_bytes())
            self.assertEqual(hashlib.sha256(copied.read_bytes()).hexdigest(), visual["package_sha256"])
            self.assertFalse(source.samefile(copied))
        md = (packages / "part_01/manifest.md").read_text(encoding="utf-8")
        self.assertIn("Package file: visuals/V001", md)

    def test_long_photo_name_uses_short_package_alias_and_preserves_original(self):
        session, root = self.lecture([2])
        image = session["image_metadata"][0]
        previous = image["filename"]
        stored = "G" * 100 + ".heic"
        (root / "original/images" / previous).rename(root / "original/images" / stored)
        image["filename"] = stored
        image["original_filename"] = stored
        session["uploaded_files"]["images"][0]["filename"] = stored
        original = root / "original/images" / stored
        accepted = original.read_bytes()

        _, packages, documents = self.assemble(session, root)
        visual = documents[0]["parts"][0]["included_visuals"][0]
        copied = packages / "part_01" / visual["package_filename"]
        self.assertEqual(visual["stored_filename"], stored)
        self.assertEqual(visual["original_filename"], stored)
        self.assertRegex(visual["package_filename"], r"^visuals/V001_00h00m02s_visual_[0-9a-f]{16}\.heic$")
        self.assertEqual(copied.read_bytes(), accepted)
        self.assertEqual(original.read_bytes(), accepted)

    def test_overlap_shared_name_unique_primary_and_no_unrelated_visuals(self):
        session, root = self.lecture([2, 1502, 1508, None], duration=1510)
        _, packages, docs = self.assemble(session, root)
        one, two = [doc["parts"][0]["included_visuals"] for doc in docs]
        self.assertEqual([v["visual_id"] for v in one], ["img_001", "img_002"])
        self.assertEqual([v["visual_id"] for v in two], ["img_002", "img_003"])
        shared_one, shared_two = one[1], two[0]
        self.assertEqual(shared_one["package_filename"], shared_two["package_filename"])
        self.assertEqual(shared_one["inclusion"], "overlap-context")
        self.assertEqual(shared_two["inclusion"], "primary")
        self.assertEqual((shared_one["local_seconds"], shared_two["local_seconds"]), (1502, 2))
        self.assertEqual(shared_one["primary_part_index"], shared_two["primary_part_index"])
        self.assertEqual((packages / "part_01" / shared_one["package_filename"]).read_bytes(),
                         (packages / "part_02" / shared_two["package_filename"]).read_bytes())
        self.assertEqual(len(list((packages / "part_01/visuals").iterdir())), 2)
        self.assertEqual(len(list((packages / "part_02/visuals").iterdir())), 2)
        self.assertEqual(docs[0]["unassigned_visuals"][0]["visual_id"], "img_004")
        self.assertNotIn("package_filename", docs[0]["unassigned_visuals"][0])

    def test_determinism_tie_order_fractional_times_and_no_source_writes(self):
        session, root = self.lecture([1.123456, 1.123456, 9])
        before = deepcopy(session)
        facts = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
        result, packages, docs = self.assemble(session, root)
        copies = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in packages.rglob("*") if p.is_file()}
        self.assertEqual(result, assemble_packages(self.settings, session))
        self.assertEqual(session, before)
        for p, value in {**facts, **copies}.items():
            self.assertEqual((p.read_bytes(), p.stat().st_mtime_ns), value)
        visuals = docs[0]["parts"][0]["included_visuals"]
        self.assertEqual([v["visual_id"] for v in visuals[:2]], ["img_001", "img_002"])
        self.assertIn("00h00m01.123456s", visuals[0]["package_filename"])
        session["visual_clock_offset_seconds"] = 1
        changed = assemble_packages(self.settings, session)
        self.assertNotEqual(changed["package_id"], result["package_id"])
        for p, value in copies.items():
            self.assertEqual(p.read_bytes(), value[0])

    def test_every_upstream_manifest_fact_is_retained(self):
        session, root = self.lecture([1502], duration=1510)
        _, _, docs = self.assemble(session, root)
        for index, doc in enumerate(docs, 1):
            stripped = deepcopy(doc)
            stripped.pop("package_layout_version")
            part = stripped["parts"][0]
            part.pop("package_audio_filename")
            part.pop("package_audio_sha256")
            for visual in part["included_visuals"]:
                visual.pop("package_filename")
                visual.pop("package_sha256")
            self.assertEqual(stripped, build_manifest(session, index))

    def test_mp3_extension_is_preserved(self):
        session, root = self.lecture()
        export = root / "generated" / session["audio_exports"]["run_id"]
        part = session["audio_exports"]["parts"][0]
        (export / "audio_parts" / part["filename"]).rename(export / "audio_parts/part_01.mp3")
        part["filename"] = "part_01.mp3"
        (export / "segmentation.json").write_text(json.dumps(session["audio_exports"]), encoding="utf-8")
        _, packages, docs = self.assemble(session, root)
        self.assertTrue((packages / "part_01/audio.mp3").is_file())
        self.assertFalse((packages / "part_01/audio.m4a").exists())
        self.assertEqual(docs[0]["parts"][0]["package_audio_filename"], "audio.mp3")

    def test_missing_empty_tampered_sources_and_stale_exports_are_refused(self):
        edits = (
            lambda s, r: (r / "original/images/img_001.HEIC").unlink(),
            lambda s, r: (r / "original/images/img_001.HEIC").write_bytes(b""),
            lambda s, r: (r / "original/images/img_001.HEIC").write_bytes(b"tampered"),
            lambda s, r: s["uploaded_files"]["images"].clear(),
            lambda s, r: (r / "generated" / s["audio_exports"]["run_id"] / "audio_parts/part_01.m4a").write_bytes(b""),
            lambda s, r: s["audio_segmentation"].update(run_id="f" * 32),
            lambda s, r: s["audio_exports"].update(policy="wrong"),
        )
        for edit in edits:
            with self.subTest(edit=edit), tempfile.TemporaryDirectory() as directory:
                self.settings = Settings(data_root=Path(directory))
                session, root = self.lecture([2])
                edit(session, root)
                with self.assertRaises(UploadError):
                    assemble_packages(self.settings, session)
                self.assertEqual(list((root / "generated").iterdir()), [root / "generated" / ("c" * 32)])

    def test_existing_packages_with_missing_extra_or_corrupt_files_are_not_reused(self):
        for edit in (lambda p: (p / "part_01/audio.m4a").unlink(),
                     lambda p: (p / "part_01/visuals/extra.heic").write_bytes(b"extra"),
                     lambda p: (p / "part_01/visuals/extra_directory").mkdir(),
                     lambda p: (p / "part_01/manifest.json").write_text("{}"),
                     lambda p: (p / "part_01/audio.m4a").write_bytes(b"corrupt")):
            with self.subTest(edit=edit), tempfile.TemporaryDirectory() as directory:
                self.settings = Settings(data_root=Path(directory))
                session, root = self.lecture([2])
                _, packages, _ = self.assemble(session, root)
                edit(packages)
                before = {p: p.read_bytes() for p in packages.rglob("*") if p.is_file()}
                with self.assertRaises(UploadError):
                    assemble_packages(self.settings, session)
                for p, data in before.items():
                    self.assertEqual(p.read_bytes(), data)

    def test_copy_failure_never_publishes_and_retry_succeeds(self):
        session, root = self.lecture([2])
        with patch("app.packages.shutil.copyfileobj", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                assemble_packages(self.settings, session)
        generated = root / "generated"
        self.assertTrue(all(p.name == "c" * 32 or p.name.startswith("packages_pending_") for p in generated.iterdir()))
        self.assertTrue(assemble_packages(self.settings, session)["parts"])

    def test_copy_corruption_and_source_change_during_copy_are_refused(self):
        original_copy = shutil.copyfileobj
        for corrupt_source in (False, True):
            with self.subTest(corrupt_source=corrupt_source), tempfile.TemporaryDirectory() as directory:
                self.settings = Settings(data_root=Path(directory))
                session, root = self.lecture([2])

                def corrupted_copy(incoming, outgoing, **kwargs):
                    original_copy(incoming, outgoing, **kwargs)
                    if corrupt_source:
                        Path(incoming.name).write_bytes(b"source changed")
                    else:
                        outgoing.write(b"extra bytes")

                with patch("app.packages.shutil.copyfileobj", corrupted_copy):
                    with self.assertRaises(UploadError):
                        assemble_packages(self.settings, session)
                self.assertTrue(all(p.name == "c" * 32 or p.name.startswith("packages_pending_") for p in (root / "generated").iterdir()))

    def test_naming_safe_unique_and_deterministic(self):
        visual = {"global_time": "00:12:34", "stored_filename": "safe image.HEIC"}
        self.assertEqual(visual_filename(visual, 1), "V001_00h12m34s_safe image.heic")
        self.assertEqual(visual_filename(visual, 1), visual_filename(deepcopy(visual), 1))
        self.assertNotEqual(visual_filename(visual, 1).casefold(), visual_filename(visual, 2).casefold())
        with self.assertRaises(UploadError):
            visual_filename({**visual, "stored_filename": "../escape.HEIC"}, 1)


class PackageAPITests(unittest.TestCase):
    def setUp(self):
        self.harness = test_visual_parts.VisualPartAPITests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.client, self.settings = self.harness.client, self.harness.settings

    def test_real_upload_mapping_exports_and_package_action(self):
        session, root = self.harness.exported_lecture()
        session = save_processing(self.settings, session, {**session["audio_processing"],
            "output_filename": session["audio_exports"]["source"]["filename"]})
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
        url = f"/api/lectures/{session['lecture_id']}/assemble-packages"
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.post(url).json(), response.json())
        for p, value in before.items():
            self.assertEqual((p.read_bytes(), p.stat().st_mtime_ns), value)
        self.assertEqual(self.client.get(f"/api/lectures/{session['lecture_id']}").json(), session)
        self.assertEqual(response.json()["copy_method"], "byte_copy")
        package = root / response.json()["parts"][0]
        self.assertTrue((package / "audio.m4a").stat().st_size > 0)
        self.assertIn("inclusion: overlap-context", (package / "manifest.md").read_text(encoding="utf-8"))
        self.client.app.state.processing_lock.acquire()
        try:
            self.assertEqual(self.client.post(url).status_code, 409)
        finally:
            self.client.app.state.processing_lock.release()
        with patch("app.main.assemble_packages", side_effect=OSError("disk full")):
            self.assertEqual(self.client.post(url).status_code, 503)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post("/api/lectures/" + "0" * 32 + "/assemble-packages").status_code, 404)


if __name__ == "__main__":
    unittest.main()
