import copy
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.storage import read_session, save_probe
from app.visual_timeline import with_visual_timeline
from test_images import image_bytes
from test_uploads import AUDIO, FIELDS


def image(value, image_id="img_001"):
    parsed = datetime.fromisoformat(value) if value else None
    aware = parsed is not None and parsed.tzinfo is not None
    return {"image_id": image_id, "filename": image_id + ".HEIC", "capture_time": value,
            "capture_time_local": parsed.replace(tzinfo=None).isoformat() if parsed else None,
            "capture_time_aware": parsed.isoformat() if aware else None,
            "timezone_known": aware, "metadata_status": "ok" if value else "missing"}


def lecture(images, start="2026-09-28T10:01:00+03:00", duration=3600, offset=0):
    parsed = datetime.fromisoformat(start) if start else None
    aware = parsed is not None and parsed.tzinfo is not None
    return {"image_metadata": images, "audio_start_time": {
        "status": "user_confirmed" if start else "unknown", "revision": 1 if start else 0,
        "local_datetime": parsed.replace(tzinfo=None).isoformat() if parsed else None,
        "aware_datetime": parsed.isoformat() if aware else None, "timezone_known": aware},
        "visual_clock_offset_seconds": offset,
        "audio_probe": {"success": True, "media_metadata": {
            "duration_seconds": duration, "duration_source": "stream", "stream_start_seconds": 99}},
    }


class TimelineCalculationTests(unittest.TestCase):
    def calculate(self, session):
        before = copy.deepcopy(session)
        timeline = with_visual_timeline(session)["visual_timeline"]
        self.assertEqual(session, before)
        return timeline

    def test_normal_photo_offset_applied_and_raw_preserved(self):
        session = lecture([image("2026-09-28T10:13:31+03:00")], offset=3)
        timeline = self.calculate(session)
        visual = timeline["visuals"][0]
        self.assertEqual(visual["raw_capture_time"], "2026-09-28T10:13:31+03:00")
        self.assertEqual(visual["adjusted_capture_time"], "2026-09-28T10:13:34+03:00")
        self.assertEqual(visual["global_seconds"], 754)
        self.assertEqual(visual["global_time"], "00:12:34")
        self.assertEqual(visual["status"], "aligned")
        self.assertEqual(visual["time_basis"], "absolute_instant")
        self.assertEqual(timeline["aligned_count"], 1)

    def test_before_after_and_endpoints_are_not_clamped(self):
        images = [image("2026-09-28T10:00:59+03:00", "before"),
                  image("2026-09-28T11:01:01+03:00", "after"),
                  image("2026-09-28T10:01:00+03:00", "first"),
                  image("2026-09-28T11:01:00+03:00", "end")]
        timeline = self.calculate(lecture(images))
        rows = {row["image_id"]: row for row in timeline["visuals"]}
        self.assertEqual(rows["before"]["status"], "before_audio")
        self.assertEqual(rows["before"]["global_seconds"], -1)
        self.assertEqual(rows["before"]["global_time"], "-00:00:01")
        self.assertEqual(rows["after"]["status"], "after_audio")
        self.assertEqual(rows["after"]["global_seconds"], 3601)
        self.assertEqual(rows["after"]["global_time"], "01:00:01")
        self.assertEqual(rows["first"]["status"], "aligned")
        self.assertEqual(rows["end"]["status"], "aligned")

    def test_missing_photo_and_unconfirmed_start(self):
        row = self.calculate(lecture([image(None)]))["visuals"][0]
        self.assertEqual(row["status"], "missing_capture_time")
        self.assertIsNone(row["global_seconds"])
        for state in ("unknown", "metadata_candidate", "estimated"):
            session = lecture([image("2026-09-28T10:13:34+03:00")])
            session["audio_start_time"]["status"] = state
            row = self.calculate(session)["visuals"][0]
            self.assertEqual(row["status"], "missing_audio_start")
            self.assertIsNone(row["global_seconds"])

    def test_valid_photos_sorted_stably_with_failures_retained(self):
        session = lecture([image("2026-09-28T10:14:00+03:00", "late"), image(None, "missing"),
            image("2026-09-28T10:13:34+03:00", "early"), image("2026-09-28T10:13:34+03:00", "tie"),
            image("2026-09-28T10:00:59+03:00", "before")])
        timeline = self.calculate(session)
        self.assertEqual([row["image_id"] for row in timeline["visuals"]], ["early", "tie", "late", "missing", "before"])
        self.assertEqual(timeline["aligned_count"], 3)
        self.assertEqual(timeline["status_counts"], {"aligned": 3, "missing_capture_time": 1, "before_audio": 1})

    def test_midnight_rollover_and_offset_rollover(self):
        session = lecture([image("2026-09-29T00:00:10+03:00")], start="2026-09-28T23:59:50+03:00")
        row = self.calculate(session)["visuals"][0]
        self.assertEqual(row["global_seconds"], 20)
        self.assertEqual(row["status"], "aligned")
        session = lecture([image("2026-09-28T23:59:59+03:00")], start="2026-09-28T23:59:50+03:00", offset=3)
        row = self.calculate(session)["visuals"][0]
        self.assertEqual(row["adjusted_capture_time"], "2026-09-29T00:00:02+03:00")
        self.assertEqual(row["global_seconds"], 12)

    def test_different_known_offsets_compare_absolute_instants(self):
        row = self.calculate(lecture([image("2026-09-28T07:13:34+00:00")]))["visuals"][0]
        self.assertEqual(row["global_seconds"], 754)
        self.assertEqual(row["status"], "aligned")

    def test_both_unknown_use_explicit_local_clock_assumption(self):
        row = self.calculate(lecture([image("2026-09-28T10:13:34")], start="2026-09-28T10:01:00"))["visuals"][0]
        self.assertEqual(row["status"], "aligned")
        self.assertEqual(row["global_seconds"], 754)
        self.assertEqual(row["time_basis"], "local_wall_clock")
        self.assertIn("assumption", " ".join(row["warnings"]))

    def test_mixed_known_unknown_timezones_are_ambiguous(self):
        for photo, start in (("2026-09-28T10:13:34", "2026-09-28T10:01:00+03:00"),
                             ("2026-09-28T10:13:34+03:00", "2026-09-28T10:01:00")):
            row = self.calculate(lecture([image(photo)], start=start))["visuals"][0]
            self.assertEqual(row["status"], "ambiguous_time")
            self.assertIsNone(row["global_seconds"])

    def test_missing_duration_never_uses_processed_or_part_duration(self):
        for duration in (None, 0, -1, True, "3600", float("nan"), float("inf")):
            session = lecture([image("2026-09-28T10:13:34+03:00")], duration=duration)
            session["audio_processing"] = {"output_duration_seconds": 3600}
            session["audio_exports"] = {"total_duration_seconds": 3600}
            row = self.calculate(session)["visuals"][0]
            self.assertEqual(row["status"], "missing_audio_duration")
            self.assertEqual(row["global_seconds"], 754)
        session = lecture([image("2026-09-28T10:13:34+03:00")])
        session["audio_probe"]["success"] = False
        self.assertEqual(self.calculate(session)["visuals"][0]["status"], "missing_audio_duration")

    def test_subseconds_negative_fraction_and_hours_beyond_24(self):
        row = self.calculate(lecture([image("2026-09-28T10:13:34.125000+03:00")]))["visuals"][0]
        self.assertEqual(row["global_seconds"], 754.125)
        self.assertEqual(row["global_time"], "00:12:34.125")
        row = self.calculate(lecture([image("2026-09-28T10:00:59.500000+03:00")]))["visuals"][0]
        self.assertEqual(row["status"], "before_audio")
        self.assertEqual(row["global_time"], "-00:00:00.5")
        row = self.calculate(lecture([image("2026-09-29T11:01:00+03:00")], duration=100000))["visuals"][0]
        self.assertEqual(row["global_time"], "25:00:00")

    def test_invalid_one_photo_does_not_block_valid_photo(self):
        broken = image("2026-09-28T10:13:34+03:00", "broken")
        broken["capture_time"] = "broken timestamp"
        timeline = self.calculate(lecture([broken, image("2026-09-28T10:13:34+03:00", "valid")]))
        self.assertEqual(timeline["visuals"][0]["image_id"], "valid")
        self.assertEqual(timeline["visuals"][1]["status"], "ambiguous_time")
        self.assertIsNone(timeline["visuals"][1]["global_seconds"])


class TimelineAPITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.client = self.enterContext(TestClient(create_app(self.settings)))

    def upload(self):
        # Tiny media fixture; original-duration probe is mocked for a one-hour lecture.
        probe = lecture([])["audio_probe"]
        with patch("app.uploads.probe_audio", return_value=probe):
            response = self.client.post("/api/lectures", data=FIELDS, files=[
                ("audio", ("lecture.wav", AUDIO, "audio/wav")),
                ("images", ("board.jpg", image_bytes(tags={36867: "2026:09:28 10:13:31", 36881: "+03:00"}), "image/jpeg")),
                ("images", ("missing.png", image_bytes("PNG"), "image/png")),
            ])
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_edit_recalculation_round_trip_and_unchanged_media(self):
        session = self.upload()
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        files = list((root / "original").rglob("*"))
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files if path.is_file()}
        raw = copy.deepcopy(session["image_metadata"])
        url = f'/api/lectures/{session["lecture_id"]}'
        session = self.client.patch(url + "/audio-start-time", json={"time": "10:01:00", "timezone_offset": "+03:00"}).json()
        self.assertEqual(session["visual_timeline"]["visuals"][0]["global_seconds"], 751)
        session = self.client.patch(url + "/visual-clock-offset", json={"visual_clock_offset_seconds": 3}).json()
        self.assertEqual(session["visual_timeline"]["visuals"][0]["global_seconds"], 754)
        self.assertEqual(session["visual_timeline"]["aligned_count"], 1)
        self.assertEqual(session["visual_timeline"]["visuals"][1]["status"], "missing_capture_time")
        self.assertEqual(session["visual_timeline"]["inputs"]["visual_clock_offset_revision"], 1)
        session = self.client.patch(url + "/audio-start-time", json={"time": "10:02:00", "timezone_offset": "+03:00"}).json()
        self.assertEqual(session["visual_timeline"]["visuals"][0]["global_seconds"], 694)
        self.assertEqual(session["visual_timeline"]["inputs"]["audio_start_time_revision"], 2)
        self.assertEqual(self.client.get(url).json(), session)
        self.assertEqual(json.loads((root / "session.json").read_text(encoding="utf-8")), session)
        self.assertEqual(session["image_metadata"], raw)
        for path, facts in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), facts)
        self.assertFalse((root / "generated").exists())
        self.assertFalse((root / "processed").exists())

    def test_clear_start_and_late_probe_recompute_range_without_losing_edits(self):
        original = self.upload()
        url = f'/api/lectures/{original["lecture_id"]}'
        saved = self.client.patch(url + "/audio-start-time", json={"time": "10:01:00", "timezone_offset": "+03:00"}).json()
        probe = lecture([], duration=10)["audio_probe"]
        saved = save_probe(self.settings, original, probe)
        self.assertEqual(saved["visual_timeline"]["visuals"][0]["status"], "after_audio")
        self.assertEqual(saved["visual_timeline"]["visuals"][0]["global_seconds"], 751)
        cleared = self.client.patch(url + "/audio-start-time", json={"time": None}).json()
        self.assertEqual(cleared["visual_timeline"]["visuals"][0]["status"], "missing_audio_start")
        self.assertIsNone(cleared["visual_timeline"]["visuals"][0]["global_seconds"])

    def test_get_rebuilds_legacy_or_stale_timeline_without_writing(self):
        session = self.upload()
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        path = root / "session.json"
        session["audio_start_time"] = lecture([])["audio_start_time"]
        del session["visual_timeline"]
        path.write_text(json.dumps(session), encoding="utf-8")
        before = path.read_bytes()
        loaded = read_session(self.settings, session["lecture_id"])
        self.assertEqual(loaded["visual_timeline"]["visuals"][0]["status"], "aligned")
        self.assertEqual(path.read_bytes(), before)
        session["visual_timeline"] = {"visuals": [{"global_seconds": -999}]}
        path.write_text(json.dumps(session), encoding="utf-8")
        before = path.read_bytes()
        loaded = read_session(self.settings, session["lecture_id"])
        self.assertEqual(loaded["visual_timeline"]["visuals"][0]["global_seconds"], 751)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
