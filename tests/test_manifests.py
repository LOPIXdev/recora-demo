from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.config import Settings
from app.manifests import build_manifest, generate_manifests, render_manifest_md, serialize_manifest
from app.storage import UploadError, save_processing
from app.visual_parts import with_visual_part_mapping
import test_visual_parts


def manifest_session(seconds=(), duration=10, overlap=5):
    session = test_visual_parts.fixture(seconds, duration, overlap)
    session.update(course_name="Physics", lecture_date="2026-09-28",
                   original_audio_filename="lecture.wav", errors=[])
    session["audio_start_time"].update(source="user", confidence="user_confirmed",
        date_source="lecture_date", timezone_offset="+03:00")
    session["audio_processing"]["output_filename"] = session["audio_exports"]["source"]["filename"]
    for part in session["audio_exports"]["parts"]:
        part.update(filename=f"part_{part['part_index']:02d}.m4a",
                    duration_seconds=part["global_end_seconds"] - part["global_start_seconds"])
    return session


class ManifestTests(unittest.TestCase):
    def test_no_images(self):
        manifest = build_manifest(manifest_session())
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["visual_count"], 0)
        self.assertEqual(manifest["part_count"], 1)
        self.assertEqual(manifest["parts"][0]["included_visuals"], [])
        self.assertEqual(manifest["unassigned_visuals"], [])
        self.assertIn("### Visuals\n\nNone.", render_manifest_md(manifest))

    def test_several_visuals_order_original_names_and_metadata_warnings(self):
        session = manifest_session([9, 1, 1])
        session["image_metadata"][1].update(original_filename="Original photo.HEIC",
                                             warnings=["EXIF warning."])
        manifest = build_manifest(session)
        visuals = manifest["parts"][0]["included_visuals"]
        self.assertEqual([v["visual_id"] for v in visuals], ["img_002", "img_003", "img_001"])
        self.assertEqual(visuals[0]["original_filename"], "Original photo.HEIC")
        self.assertEqual(visuals[0]["stored_filename"], "img_002.HEIC")
        self.assertIn("EXIF warning.", visuals[0]["warnings"])
        self.assertIn("img_002: EXIF warning.", manifest["warnings"])

    def test_overlap_has_single_primary_and_package_local_times(self):
        session = manifest_session([1502], duration=1510)
        manifest = build_manifest(session)
        one, two = [p["included_visuals"][0] for p in manifest["parts"]]
        self.assertEqual((one["local_seconds"], two["local_seconds"]), (1502, 2))
        self.assertEqual((one["inclusion"], two["inclusion"]), ("overlap-context", "primary"))
        self.assertFalse(one["is_primary"])
        self.assertTrue(two["is_primary"])
        self.assertEqual(one["primary_part_index"], two["primary_part_index"])
        self.assertEqual(manifest["visual_count"], 1)
        scoped = build_manifest(session, 2)
        self.assertEqual(scoped["parts"], [manifest["parts"][1]])
        self.assertEqual(scoped["part_count"], 2)
        self.assertEqual(scoped["scope"], {"kind": "part", "part_index": 2})

    def test_unaligned_visual_retains_negative_or_missing_time_and_warnings(self):
        manifest = build_manifest(manifest_session([None, -1, 20, 3]))
        self.assertEqual(len(manifest["parts"][0]["included_visuals"]), 1)
        self.assertEqual(manifest["visual_count"], 4)
        self.assertEqual([v["global_seconds"] for v in manifest["unassigned_visuals"]], [None, -1, 20])
        for visual in manifest["unassigned_visuals"]:
            self.assertIsNone(visual["local_seconds"])
            self.assertIsNone(visual["primary_part_index"])
            self.assertIsNone(visual["inclusion"])
            self.assertTrue(visual["warnings"])
        self.assertIn("## Unassigned visuals", render_manifest_md(manifest))

    def test_timestamps_and_fields_match_session_and_no_input_mutation(self):
        session = manifest_session([1.123456], duration=10.75)
        session["visual_clock_offset_seconds"] = 3
        session["audio_exports"]["parts"][0]["duration_seconds"] += 0.02
        before = deepcopy(session)
        current = with_visual_part_mapping(session)
        manifest = build_manifest(session)
        self.assertEqual(session, before)
        mapped = current["visual_part_mapping"]["visuals"][0]
        visual = manifest["parts"][0]["included_visuals"][0]
        for field in ("raw_capture_time", "adjusted_capture_time", "global_seconds", "global_time", "primary_part_index"):
            self.assertEqual(visual[field], mapped[field])
        for field in ("local_seconds", "local_time", "is_primary"):
            self.assertEqual(visual[field], mapped["included_in_parts"][0][field])
        self.assertEqual(manifest["master_duration_seconds"], 10.75)
        self.assertEqual(manifest["audio_start_time"]["aware_datetime"], session["audio_start_time"]["aware_datetime"])
        self.assertEqual(manifest["visual_clock_offset_seconds"], 3)
        part = manifest["parts"][0]
        for field in ("global_start_seconds", "global_end_seconds", "duration_seconds", "overlap_before_seconds", "overlap_after_seconds"):
            self.assertEqual(part[field], session["audio_exports"]["parts"][0][field])
        self.assertNotEqual(part["duration_seconds"], part["timeline_duration_seconds"])

    def test_master_duration_uses_original_probe_not_working_duration(self):
        session = manifest_session([10], duration=10)
        session["audio_probe"]["media_metadata"]["duration_seconds"] = 10.01
        self.assertEqual(build_manifest(session)["master_duration_seconds"], 10.01)

    def test_skipped_and_normalized_audio_paths_are_copied(self):
        for kind, status, filename in (("original", "not_needed", "original/audio/lecture.wav"),
                                       ("derived", "success", "processed/" + "a" * 32 + "/normalized.m4a")):
            session = manifest_session()
            session["audio_processing"].update(output_source=kind, status=status, output_filename=filename)
            session["audio_segmentation"]["source"].update(kind=kind, filename=filename)
            session["audio_exports"]["source"] = deepcopy(session["audio_segmentation"]["source"])
            manifest = build_manifest(session)
            self.assertEqual(manifest["processed_audio_filename"], filename)
            self.assertEqual(manifest["processed_audio_source"], kind)

    def test_unconfirmed_start_is_not_promoted_and_diagnostics_are_retained(self):
        session = manifest_session([2])
        session["audio_start_time"].update(status="metadata_candidate", source="media_metadata",
                                           local_datetime=None, aware_datetime=None)
        session["audio_probe"]["media_metadata"]["warnings"] = ["Probe note."]
        session["audio_processing"]["warnings"] = ["Gain note."]
        session["warnings"] = ["Session note."]
        session["errors"] = ["Stored diagnostic."]
        manifest = build_manifest(session)
        self.assertIsNone(manifest["audio_start_time"]["local_datetime"])
        self.assertEqual(manifest["audio_start_time"]["status"], "metadata_candidate")
        self.assertEqual(manifest["errors"], ["Stored diagnostic."])
        for note in ("Session note.", "audio_probe: Probe note.", "audio_processing: Gain note."):
            self.assertIn(note, manifest["warnings"])
        self.assertEqual(len(manifest["unassigned_visuals"]), 1)

    def test_missing_stale_failed_and_invalid_exports_are_refused(self):
        for edit in (lambda s: s.pop("audio_exports"),
                     lambda s: s["audio_exports"].update(success=False, status="running"),
                     lambda s: s["audio_segmentation"].update(run_id="e" * 32),
                     lambda s: s["audio_exports"]["parts"][0].update(global_end_seconds=9),
                     lambda s: s["audio_exports"]["parts"][0].update(filename="../audio.m4a"),
                     lambda s: s["audio_exports"]["parts"][0].update(duration_seconds=float("nan")),
                     lambda s: s["audio_processing"].update(output_filename="wrong.m4a"),
                     lambda s: s["audio_probe"].update(success=False)):
            session = manifest_session()
            edit(session)
            with self.assertRaises(UploadError) as error:
                build_manifest(session)
            self.assertEqual(error.exception.status_code, 409)

    def test_part_index_validation(self):
        for index in (0, -1, 2, True, "1"):
            with self.assertRaises(UploadError):
                build_manifest(manifest_session(), index)

    def test_serialization_deterministic_and_json_markdown_agree(self):
        session = manifest_session([0, 1502.123456, None], duration=1510.5)
        first = build_manifest(session)
        second = build_manifest(deepcopy(session))
        self.assertEqual(serialize_manifest(first), serialize_manifest(second))
        self.assertEqual(serialize_manifest(first), serialize_manifest(dict(reversed(list(first.items())))))
        decoded = json.loads(serialize_manifest(first))
        md = render_manifest_md(decoded)
        self.assertEqual(md, render_manifest_md(second))
        for expected in ("Course: Physics", "Date: 2026-09-28", "Master duration: 00:25:10.5",
                         "Part count: 2", "Visual count: 3", "source: user; status: user\\_confirmed",
                         "Overlap after: 00:00:05", "Local: 00:00:02.123456", "Global: 00:25:02.123456",
                         "inclusion: overlap-context", "Primary: yes; inclusion: primary"):
            self.assertIn(expected, md)
        for part in decoded["parts"]:
            self.assertIn(f"## Part {part['part_index']:02d}", md)
            for visual in part["included_visuals"]:
                self.assertIn(f"Global: {visual['global_time']}", md)
                self.assertIn(f"Local: {visual['local_time']}", md)
        self.assertIn("immutable master audio timeline", md)
        self.assertIn("more than one package", md)

    def test_markdown_user_text_is_literal(self):
        session = manifest_session([1])
        session["course_name"] = "Course\n## Fake heading <img> [link](url)"
        md = render_manifest_md(build_manifest(session))
        self.assertNotIn("\n## Fake heading", md)
        self.assertIn("\\<img\\>", md)
        self.assertIn("\\[link\\]", md)

    def test_snapshot_determinism_immutability_and_part_scopes(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory))
            session = manifest_session([1502, None], duration=1510)
            before = deepcopy(session)
            result = generate_manifests(settings, session)
            root = settings.data_root / "lectures" / session["lecture_id"]
            facts = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
            self.assertEqual(result, generate_manifests(settings, session))
            for path, value in facts.items():
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), value)
            self.assertEqual(session, before)
            self.assertEqual(len(result["files"]), 6)
            self.assertEqual({p.suffix for p in facts}, {".json", ".md"})
            for index in (None, 1, 2):
                scope = root / result["directory"]
                if index:
                    scope /= f"part_{index:02d}"
                decoded = json.loads((scope / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(decoded, build_manifest(session, index))
                self.assertEqual((scope / "manifest.md").read_text(encoding="utf-8"), render_manifest_md(decoded))
            session["visual_clock_offset_seconds"] = 1
            changed = generate_manifests(settings, session)
            self.assertNotEqual(changed["snapshot_id"], result["snapshot_id"])
            for path, value in facts.items():
                self.assertEqual(path.read_bytes(), value[0])

    def test_incomplete_write_is_unpublished_and_corruption_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory))
            session = manifest_session()
            with patch("app.manifests.render_manifest_md", side_effect=OSError("failure")):
                with self.assertRaises(OSError):
                    generate_manifests(settings, session)
            self.assertFalse((settings.data_root / "lectures").exists())
            result = generate_manifests(settings, session)
            final = settings.data_root / "lectures" / session["lecture_id"] / result["directory"]
            (final / "manifest.md").write_text("changed", encoding="utf-8")
            with self.assertRaises(UploadError):
                generate_manifests(settings, session)
            self.assertEqual((final / "manifest.md").read_text(encoding="utf-8"), "changed")

    def test_partial_file_write_never_publishes_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory))
            session = manifest_session()
            original_open = Path.open

            def interrupted_open(path, *args, **kwargs):
                if path.name == "manifest.md":
                    raise OSError("disk failure during Markdown write")
                return original_open(path, *args, **kwargs)

            with patch.object(Path, "open", interrupted_open):
                with self.assertRaises(OSError):
                    generate_manifests(settings, session)
            parent = settings.data_root / "lectures" / session["lecture_id"] / "generated" / "manifests"
            self.assertTrue(list(parent.iterdir()))
            self.assertTrue(all(p.name.startswith("pending_") for p in parent.iterdir()))
            result = generate_manifests(settings, session)
            self.assertTrue((parent / result["snapshot_id"] / "manifest.md").exists())

    def test_checked_in_example_is_generated_from_the_same_contract(self):
        root = Path(__file__).resolve().parents[1] / "docs" / "examples"
        decoded = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(decoded, build_manifest(manifest_session([3])))
        self.assertEqual((root / "manifest.md").read_text(encoding="utf-8"), render_manifest_md(decoded))


class ManifestAPITests(unittest.TestCase):
    def setUp(self):
        self.harness = test_visual_parts.VisualPartAPITests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.client, self.settings = self.harness.client, self.harness.settings

    def exported_lecture(self):
        session, root = self.harness.exported_lecture()
        # The Step 3.5 test helper omits this real normalization-result field.
        processing = {**session["audio_processing"],
                      "output_filename": session["audio_exports"]["source"]["filename"]}
        return save_processing(self.settings, session, processing), root

    def test_generation_preserves_session_originals_and_audio_exports(self):
        session, root = self.exported_lecture()
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
        url = f"/api/lectures/{session['lecture_id']}/generate-manifests"
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), self.client.post(url).json())
        self.assertEqual(self.client.get(f"/api/lectures/{session['lecture_id']}").json()["processing_status"],
                         "manifests_ready")
        for path, facts in before.items():
            if path.name != "session.json":
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), facts)
        md = root / response.json()["directory"] / "manifest.md"
        self.assertTrue(md.is_file())
        self.assertIn("inclusion: overlap-context", md.read_text(encoding="utf-8"))

    def test_busy_missing_storage_failure_and_stale_exports(self):
        session, root = self.exported_lecture()
        url = f"/api/lectures/{session['lecture_id']}/generate-manifests"
        self.client.app.state.processing_lock.acquire()
        try:
            self.assertEqual(self.client.post(url).status_code, 409)
        finally:
            self.client.app.state.processing_lock.release()
        self.assertEqual(self.client.post("/api/lectures/" + "0" * 32 + "/generate-manifests").status_code, 404)
        with patch("app.main.generate_manifests", side_effect=OSError("disk failure")):
            self.assertEqual(self.client.post(url).status_code, 503)
        self.assertEqual(self.client.post(url).status_code, 200)
        session["audio_segmentation"]["run_id"] = "f" * 32
        (root / "session.json").write_text(json.dumps(session), encoding="utf-8")
        self.assertEqual(self.client.post(url).status_code, 409)


if __name__ == "__main__":
    unittest.main()
