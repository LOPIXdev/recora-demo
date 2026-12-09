import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.clock_offset import MAX_OFFSET_SECONDS, with_clock_correction
from app.config import Settings
from app.main import create_app
from app.storage import read_session, save_probe, save_segmentation, save_exports
from test_images import image_bytes
from test_start_time import probe_result
from test_uploads import AUDIO, FIELDS


class ClockOffsetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.app = create_app(self.settings)
        self.client = self.enterContext(TestClient(self.app))

    def lecture(self, tags=None):
        image = image_bytes(tags={36867: "2026:09:28 10:13:34", 36881: "+03:00"} if tags is None else tags)
        with patch("app.uploads.probe_audio", return_value=probe_result()):
            response = self.client.post("/api/lectures", data=FIELDS, files=[
                ("audio", ("lecture.wav", AUDIO, "audio/wav")),
                ("images", ("board.jpg", image, "image/jpeg")),
            ])
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def update(self, session, seconds):
        return self.client.patch(f'/api/lectures/{session["lecture_id"]}/visual-clock-offset',
                                 json={"visual_clock_offset_seconds": seconds})

    def test_default_zero_is_persisted_and_adjusted_equals_raw(self):
        session = self.lecture()
        self.assertEqual(session["visual_clock_offset_seconds"], 0)
        self.assertEqual(session["clock_offset_source"], "default_zero")
        self.assertEqual(session["visual_clock_offset_revision"], 0)
        correction = session["image_clock_corrections"][0]
        self.assertEqual(correction["raw_capture_time"], "2026-09-28T10:13:34+03:00")
        self.assertEqual(correction["adjusted_capture_time"], correction["raw_capture_time"])
        self.assertEqual(correction["adjustment_status"], "ok")
        self.assertEqual(correction["offset_seconds"], 0)
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), session)

    def test_plus_three_minus_five_and_zero_always_use_raw_time(self):
        original = self.lecture()
        raw = copy.deepcopy(original["image_metadata"])
        session = original
        for seconds, expected, revision in ((3, "10:13:37", 1), (-5, "10:13:29", 2), (0, "10:13:34", 3)):
            with self.subTest(seconds=seconds):
                response = self.update(session, seconds)
                self.assertEqual(response.status_code, 200, response.text)
                session = response.json()
                self.assertEqual(session["visual_clock_offset_seconds"], seconds)
                self.assertEqual(session["clock_offset_source"], "manual")
                self.assertEqual(session["visual_clock_offset_revision"], revision)
                correction = session["image_clock_corrections"][0]
                self.assertEqual(correction["adjusted_capture_time"], f"2026-09-28T{expected}+03:00")
                self.assertEqual(correction["adjusted_capture_time_local"], f"2026-09-28T{expected}")
                self.assertEqual(correction["raw_capture_time"], raw[0]["capture_time"])
                self.assertEqual(session["image_metadata"], raw)
                self.assertEqual(read_session(self.settings, session["lecture_id"]), session)
                self.assertEqual(self.client.get(f'/api/lectures/{session["lecture_id"]}').json(), session)
                path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), session)

    def test_timezone_unknown_and_subseconds_stay_explicit(self):
        session = self.lecture({36867: "2026:09:28 10:13:34", 37521: "123"})
        correction = self.update(session, 3).json()["image_clock_corrections"][0]
        self.assertEqual(correction["adjusted_capture_time"], "2026-09-28T10:13:37.123000")
        self.assertFalse(correction["timezone_known"])
        self.assertIsNone(correction["adjusted_capture_time_aware"])

    def test_midnight_rollover_in_both_directions(self):
        for value, seconds, expected in (("2026:09:28 23:59:59", 3, "2026-09-29T00:00:02"),
                                         ("2026:09:28 00:00:02", -5, "2026-09-27T23:59:57")):
            session = self.lecture({36867: value})
            saved = self.update(session, seconds).json()
            self.assertEqual(saved["image_clock_corrections"][0]["adjusted_capture_time"], expected)
            self.assertEqual(saved["lecture_date"], FIELDS["lecture_date"])

    def test_missing_capture_time_is_never_guessed_from_mtime(self):
        session = self.lecture({})
        saved = self.update(session, 3).json()
        correction = saved["image_clock_corrections"][0]
        self.assertIsNone(correction["raw_capture_time"])
        self.assertIsNone(correction["adjusted_capture_time"])
        self.assertEqual(correction["adjustment_status"], "missing")
        self.assertEqual(saved["image_metadata"], session["image_metadata"])

    def test_invalid_offset_inputs_do_not_write(self):
        session = self.lecture()
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        before = path.read_bytes()
        for value in (3.0, 3.5, -5.1, True, False, "3", None, [], {}, MAX_OFFSET_SECONDS + 1):
            with self.subTest(value=value):
                self.assertEqual(self.update(session, value).status_code, 422)
                self.assertEqual(path.read_bytes(), before)
        url = f'/api/lectures/{session["lecture_id"]}/visual-clock-offset'
        for payload in ({}, {"visual_clock_offset_seconds": 3, "clock_offset_source": "calibrated"}):
            self.assertEqual(self.client.patch(url, json=payload).status_code, 422)
            self.assertEqual(path.read_bytes(), before)

    def test_manual_zero_source_and_repeated_save_is_noop(self):
        session = self.lecture()
        saved = self.update(session, 0).json()
        self.assertEqual(saved["clock_offset_source"], "manual")
        self.assertEqual(saved["visual_clock_offset_revision"], 0)
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        before = path.stat().st_mtime_ns, path.read_bytes()
        self.assertEqual(self.update(saved, 0).json(), saved)
        self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), before)

    def test_media_exif_start_time_and_segment_exports_are_unchanged(self):
        session = self.lecture()
        session = self.client.patch(f'/api/lectures/{session["lecture_id"]}/audio-start-time',
                                    json={"time": "10:01:07", "timezone_offset": "+03:00"}).json()
        session = save_segmentation(self.settings, session, {"status": "success", "success": True,
            "plan": {"segments": [{"global_start_seconds": 0, "global_end_seconds": .025}]}})
        session = save_exports(self.settings, session, {"status": "success", "success": True,
            "parts": [{"global_start_seconds": 0, "global_end_seconds": .025, "overlap_after_seconds": 0}]})
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        (root / "generated" / "existing").mkdir(parents=True)
        derived = root / "generated" / "existing" / "segmentation.json"
        derived.write_text(json.dumps(session["audio_segmentation"]), encoding="utf-8")
        paths = [root / "original/audio/lecture.wav", root / "original/images/board.jpg", derived]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        saved = self.update(session, 3).json()
        changed = {"visual_clock_offset_seconds", "clock_offset_source", "visual_clock_offset_revision", "image_clock_corrections", "visual_timeline", "visual_part_mapping"}
        self.assertEqual({key: value for key, value in saved.items() if key not in changed},
                         {key: value for key, value in session.items() if key not in changed})
        for path in paths:
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before[path])
        for media in (session["uploaded_files"]["audio"], *session["uploaded_files"]["images"]):
            folder = "audio" if media is session["uploaded_files"]["audio"] else "images"
            self.assertEqual(hashlib.sha256((root / "original" / folder / media["filename"]).read_bytes()).hexdigest(), media["sha256"])

    def test_late_probe_and_start_edit_keep_clock_correction(self):
        original = self.lecture()
        corrected = self.update(original, 3).json()
        saved = save_probe(self.settings, original, probe_result("2026-09-28T10:00:58Z"))
        self.assertEqual(saved["visual_clock_offset_seconds"], 3)
        self.assertEqual(saved["image_clock_corrections"], corrected["image_clock_corrections"])
        response = self.client.patch(f'/api/lectures/{saved["lecture_id"]}/audio-start-time', json={"time": "10:01:00"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["visual_clock_offset_revision"], 1)
        self.assertEqual(response.json()["image_clock_corrections"], corrected["image_clock_corrections"])

    def test_legacy_default_view_does_not_write_and_can_be_corrected(self):
        session = self.lecture()
        for key in ("visual_clock_offset_seconds", "clock_offset_source", "visual_clock_offset_revision", "image_clock_corrections"):
            del session[key]
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        path.write_text(json.dumps(session), encoding="utf-8")
        before = path.read_bytes()
        loaded = self.client.get(f'/api/lectures/{session["lecture_id"]}').json()
        self.assertEqual(loaded["visual_clock_offset_seconds"], 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.update(loaded, -5).status_code, 200)

    def test_busy_requests_do_not_change_correction(self):
        session = self.lecture()
        self.app.state.processing_lock.acquire()
        try:
            self.assertEqual(self.update(session, 3).status_code, 409)
        finally:
            self.app.state.processing_lock.release()
        self.assertEqual(read_session(self.settings, session["lecture_id"]), session)

    def test_out_of_range_or_invalid_timestamps_are_isolated(self):
        for raw in ("9999-12-31T23:59:59", "bad timestamp"):
            session = {"image_metadata": [{"image_id": "img_001", "capture_time": raw,
                "capture_time_local": raw, "capture_time_aware": None, "timezone_known": False}],
                "visual_clock_offset_seconds": 3}
            before = copy.deepcopy(session)
            correction = with_clock_correction(session)["image_clock_corrections"][0]
            self.assertEqual(correction["adjustment_status"], "failed")
            self.assertIsNone(correction["adjusted_capture_time"])
            self.assertEqual(session, before)


if __name__ == "__main__":
    unittest.main()
