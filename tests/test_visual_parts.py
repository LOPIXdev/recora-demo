from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.segmentation import export_ranges, plan_boundaries
from app.storage import save_processing, save_segmentation, save_exports, read_session
from app.visual_parts import with_visual_part_mapping
from app.visual_timeline import with_visual_timeline
import test_exports
from test_images import image_bytes
from test_uploads import AUDIO, FIELDS
from test_visual_timeline import image, lecture


def export_metadata(session, duration=3660, overlap=5):
    processing = {"success": True, "status": "not_needed", "run_id": "a" * 32,
                  "output_source": "original", "output_duration_seconds": duration,
                  "output_sha256": session.get("uploaded_files", {}).get("audio", {}).get("sha256", "0" * 64)}
    source = {"kind": "original", "filename": "original/audio/lecture.wav",
              "processing_run_id": processing["run_id"], "sha256": processing["output_sha256"],
              "duration_seconds": duration, "selected_audio_stream_index": 0}
    plan = plan_boundaries(duration, [], Settings())
    analysis = {"status": "success", "success": True, "run_id": "b" * 32,
                "source": source, "plan": plan}
    exports = {"status": "success", "success": True, "run_id": "c" * 32,
               "lecture_id": session["lecture_id"], "plan_run_id": analysis["run_id"],
               "source": deepcopy(source), "plan": deepcopy(plan), "total_duration_seconds": duration,
               "overlap_seconds": overlap, "overlap_convention": "extend_nominal_end_only",
               "coverage_verified": True, "original_integrity_verified": True, "source_integrity_verified": True,
               "parts": [{**part, "status": "success", "success": True, "verification": {"passed": True}}
                         for part in export_ranges(plan, overlap)]}
    exports["part_count"] = len(exports["parts"])
    return processing, analysis, exports


def fixture(seconds, duration=3660, overlap=5):
    base = datetime.fromisoformat("2026-09-28T10:01:00+03:00")
    images = [image((base + timedelta(seconds=value)).isoformat() if value is not None else None,
                    f"img_{index:03d}") for index, value in enumerate(seconds, 1)]
    session = lecture(images, duration=duration)
    session["lecture_id"] = "d" * 32
    session["audio_processing"], session["audio_segmentation"], session["audio_exports"] = export_metadata(session, duration, overlap)
    return session


class VisualPartCalculationTests(unittest.TestCase):
    def calculate(self, session):
        before = deepcopy(session)
        result = with_visual_part_mapping(session)
        self.assertEqual(session, before)
        self.assertEqual(result["visual_timeline"], with_visual_timeline(session)["visual_timeline"])
        for visual, mapped in zip(result["visual_timeline"]["visuals"], result["visual_part_mapping"]["visuals"]):
            self.assertEqual(mapped["global_seconds"], visual["global_seconds"])
            self.assertEqual(mapped["global_time"], visual["global_time"])
            self.assertEqual(mapped["raw_capture_time"], visual["raw_capture_time"])
            self.assertEqual(mapped["adjusted_capture_time"], visual["adjusted_capture_time"])
        return result["visual_part_mapping"]

    def test_normal_part_one_and_part_two_arithmetic(self):
        mapping = self.calculate(fixture([240, 1876]))
        self.assertEqual(mapping["status"], "ready")
        one, two = mapping["visuals"]
        self.assertEqual(one["primary_part_index"], 1)
        self.assertEqual(one["included_in_parts"], [{"part_index": 1, "local_seconds": 240, "local_time": "00:04:00", "is_primary": True}])
        self.assertEqual(two["primary_part_index"], 2)
        self.assertEqual(two["included_in_parts"], [{"part_index": 2, "local_seconds": 376, "local_time": "00:06:16", "is_primary": True}])

    def test_exact_boundary_and_near_boundary_ownership(self):
        mapping = self.calculate(fixture([1499.999, 1500, 1500.001]))
        before, exact, after = mapping["visuals"]
        self.assertEqual(before["primary_part_index"], 1)
        self.assertEqual([p["part_index"] for p in before["included_in_parts"]], [1])
        for row in (exact, after):
            self.assertEqual(row["primary_part_index"], 2)
            self.assertEqual([p["part_index"] for p in row["included_in_parts"]], [1, 2])
            self.assertEqual(sum(p["is_primary"] for p in row["included_in_parts"]), 1)
        self.assertEqual(exact["included_in_parts"][1]["local_seconds"], 0)
        self.assertEqual(exact["included_in_parts"][1]["local_time"], "00:00:00")

    def test_overlap_and_its_exclusive_end(self):
        overlap, end = self.calculate(fixture([1502, 1505]))["visuals"]
        self.assertEqual(overlap["primary_part_index"], 2)
        self.assertEqual(overlap["included_in_parts"], [
            {"part_index": 1, "local_seconds": 1502, "local_time": "00:25:02", "is_primary": False},
            {"part_index": 2, "local_seconds": 2, "local_time": "00:00:02", "is_primary": True},
        ])
        self.assertTrue(overlap["notes"])
        self.assertEqual([p["part_index"] for p in end["included_in_parts"]], [2])
        self.assertEqual(end["included_in_parts"][0]["local_seconds"], 5)

    def test_zero_final_second_and_final_endpoint(self):
        zero, final_second, endpoint = self.calculate(fixture([0, 3659, 3660]))["visuals"]
        self.assertEqual(zero["primary_part_index"], 1)
        self.assertEqual(zero["included_in_parts"][0]["local_time"], "00:00:00")
        self.assertEqual(final_second["primary_part_index"], 3)
        self.assertEqual(final_second["included_in_parts"][0]["local_seconds"], 659)
        self.assertEqual(endpoint["primary_part_index"], 3)
        self.assertEqual(endpoint["included_in_parts"][0]["local_time"], "00:11:00")

    def test_zero_overlap_boundary_has_only_following_part(self):
        row = self.calculate(fixture([1500], overlap=0))["visuals"][0]
        self.assertEqual(row["primary_part_index"], 2)
        self.assertEqual([p["part_index"] for p in row["included_in_parts"]], [2])

    def test_short_file_and_clipped_final_overlap(self):
        row = self.calculate(fixture([10], duration=10))["visuals"][0]
        self.assertEqual(row["primary_part_index"], 1)
        self.assertEqual(row["included_in_parts"][0]["local_seconds"], 10)
        row = self.calculate(fixture([1502], duration=1502))["visuals"][0]
        self.assertEqual(row["primary_part_index"], 2)
        self.assertEqual([p["part_index"] for p in row["included_in_parts"]], [1, 2])

    def test_unaligned_images_have_no_assignments_and_do_not_block_valid(self):
        mapping = self.calculate(fixture([None, -1, 3661, 240]))
        self.assertEqual(mapping["mapped_count"], 1)
        self.assertEqual(mapping["visuals"][0]["status"], "mapped")
        for row in mapping["visuals"][1:]:
            self.assertEqual(row["status"], "unaligned")
            self.assertIsNone(row["primary_part_index"])
            self.assertEqual(row["included_in_parts"], [])
            self.assertTrue(row["notes"])

    def test_missing_failed_running_exports_are_not_used(self):
        for state in (None, "failed", "running", "interrupted"):
            session = fixture([240])
            if state is None:
                del session["audio_exports"]
            else:
                session["audio_exports"].update(status=state, success=False)
            mapping = self.calculate(session)
            self.assertNotEqual(mapping["status"], "ready")
            self.assertIsNone(mapping["visuals"][0]["primary_part_index"])
            self.assertEqual(mapping["visuals"][0]["included_in_parts"], [])

    def test_stale_plan_or_processed_source_is_explicit(self):
        for edit in (lambda s: s["audio_segmentation"].update(run_id="e" * 32),
                     lambda s: s["audio_processing"].update(run_id="f" * 32),
                     lambda s: s["audio_processing"].update(output_sha256="1" * 64),
                     lambda s: s["audio_segmentation"]["plan"].update(target_segment_seconds=1400)):
            session = fixture([1502])
            edit(session)
            mapping = self.calculate(session)
            self.assertEqual(mapping["status"], "stale_exports")
            self.assertEqual(mapping["visuals"][0]["included_in_parts"], [])

    def test_corrupt_geometry_and_incomplete_verification_are_refused(self):
        for edit in (lambda e: e["parts"][0].update(global_end_seconds=1506),
                     lambda e: e["parts"][0].update(nominal_end_seconds=1499),
                     lambda e: e["parts"][1].update(overlap_before_seconds=6),
                     lambda e: e["parts"][0].update(success=False),
                     lambda e: e["parts"][0]["verification"].update(passed=False),
                     lambda e: e.update(coverage_verified=False),
                     lambda e: e.update(part_count="3"),
                     lambda e: e["parts"].reverse(),
                     lambda e: e.update(total_duration_seconds=3661)):
            session = fixture([1502])
            edit(session["audio_exports"])
            mapping = self.calculate(session)
            self.assertEqual(mapping["status"], "invalid_exports")
            self.assertEqual(mapping["visuals"][0]["included_in_parts"], [])

    def test_uncovered_aligned_time_is_not_clamped_to_shorter_export(self):
        session = fixture([3660])
        session["audio_processing"], session["audio_segmentation"], session["audio_exports"] = export_metadata(session, duration=3659)
        row = self.calculate(session)["visuals"][0]
        self.assertEqual(row["alignment_status"], "aligned")
        self.assertEqual(row["global_seconds"], 3660)
        self.assertEqual(row["status"], "not_covered")
        self.assertIsNone(row["primary_part_index"])

    def test_repeated_mapping_is_deterministic(self):
        session = fixture([3002, 1502, 240, 1502])
        first, second = self.calculate(session), self.calculate(session)
        self.assertEqual(first, second)
        self.assertEqual([row["image_id"] for row in first["visuals"]], ["img_003", "img_002", "img_004", "img_001"])
        for row in first["visuals"]:
            self.assertEqual(sum(part["is_primary"] for part in row["included_in_parts"]), 1)


class VisualPartAPITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.client = self.enterContext(TestClient(create_app(self.settings)))

    def exported_lecture(self):
        with patch("app.uploads.probe_audio", return_value=lecture([], duration=3660)["audio_probe"]):
            response = self.client.post("/api/lectures", data=FIELDS, files=[
                ("audio", ("lecture.wav", AUDIO, "audio/wav")),
                ("images", ("normal.jpg", image_bytes(tags={36867: "2026:09:28 10:05:00", 36881: "+03:00"}), "image/jpeg")),
                ("images", ("overlap.jpg", image_bytes(tags={36867: "2026:09:28 10:26:02", 36881: "+03:00"}), "image/jpeg")),
            ])
        self.assertEqual(response.status_code, 201)
        session = response.json()
        url = f'/api/lectures/{session["lecture_id"]}'
        session = self.client.patch(url + "/audio-start-time", json={"time": "10:01:00", "timezone_offset": "+03:00"}).json()
        processing, analysis, _ = export_metadata(session)
        session = save_processing(self.settings, session, processing)
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        saved_plan = root / "generated" / analysis["run_id"] / "segmentation.json"
        saved_plan.parent.mkdir(parents=True)
        saved_plan.write_text(json.dumps(analysis), encoding="utf-8")
        session = save_segmentation(self.settings, session, analysis)
        # Exercise actual export orchestration/storage with the existing fake FFmpeg harness.
        harness = test_exports.ExportTests()
        harness.settings, harness.root, harness.session = self.settings, root, session
        harness.original = root / "original/audio/lecture.wav"
        harness.source_path = harness.original
        harness.media = {"audio_codec": "pcm_s16le", "duration_seconds": 3660, "sample_rate": 16000,
                         "channels": 1, "selected_audio_stream_index": 0, "stream_start_seconds": 0.0,
                         "stream_count": 1, "warnings": [], "container_format": "wav"}
        harness.output_durations = {}
        exports, _ = harness.export()
        self.assertTrue(exports["success"], exports.get("error"))
        return save_exports(self.settings, session, exports), root

    def test_export_publication_edit_recalculation_and_media_unchanged(self):
        session, root = self.exported_lecture()
        mapping = session["visual_part_mapping"]
        self.assertEqual(mapping["mapped_count"], 2)
        self.assertEqual(mapping["visuals"][0]["primary_part_index"], 1)
        self.assertEqual(mapping["visuals"][1]["primary_part_index"], 2)
        self.assertEqual([p["part_index"] for p in mapping["visuals"][1]["included_in_parts"]], [1, 2])
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in root.rglob("*")
                  if path.is_file() and path.name != "session.json"}
        url = f'/api/lectures/{session["lecture_id"]}'
        self.assertEqual(self.client.get(url).json(), session)
        self.assertEqual(json.loads((root / "session.json").read_text(encoding="utf-8")), session)
        saved = self.client.patch(url + "/visual-clock-offset", json={"visual_clock_offset_seconds": 3}).json()
        overlap = saved["visual_part_mapping"]["visuals"][1]
        self.assertEqual(overlap["global_seconds"], 1505)
        self.assertEqual([p["part_index"] for p in overlap["included_in_parts"]], [2])
        self.assertEqual(overlap["included_in_parts"][0]["local_seconds"], 5)
        self.assertEqual(saved["audio_exports"], session["audio_exports"])
        self.assertEqual(saved["audio_segmentation"], session["audio_segmentation"])
        self.assertEqual(saved["image_metadata"], session["image_metadata"])
        for path, facts in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), facts)
        self.assertEqual(json.loads((root / "session.json").read_text(encoding="utf-8")), saved)

    def test_processing_or_replanning_invalidates_part_mapping(self):
        session, _ = self.exported_lecture()
        processing = {**session["audio_processing"], "run_id": "e" * 32}
        changed = save_processing(self.settings, session, processing)
        self.assertEqual(changed["visual_part_mapping"]["status"], "stale_exports")
        self.assertEqual(changed["visual_part_mapping"]["mapped_count"], 0)
        self.assertEqual(changed["visual_timeline"], session["visual_timeline"])
        changed = save_segmentation(self.settings, session, {**session["audio_segmentation"], "run_id": "f" * 32})
        self.assertEqual(changed["visual_part_mapping"]["status"], "stale_exports")

    def test_legacy_mapping_view_rebuilds_without_writing(self):
        session, root = self.exported_lecture()
        expected = deepcopy(session["visual_part_mapping"])
        del session["visual_part_mapping"]
        path = root / "session.json"
        path.write_text(json.dumps(session), encoding="utf-8")
        before = path.read_bytes()
        loaded = read_session(self.settings, session["lecture_id"])
        self.assertEqual(loaded["visual_part_mapping"], expected)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
