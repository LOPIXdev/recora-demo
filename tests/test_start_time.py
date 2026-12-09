import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.start_time import HISTORY_LIMIT, with_candidates
from app.storage import read_session, save_probe, save_segmentation, save_exports
from test_uploads import AUDIO, FIELDS


def probe_result(container=None, stream=None):
    return {"status": "success", "success": True, "media_metadata": {
        "creation_time": {"container": container, "audio_stream": stream, "trusted": False}}}


class StartTimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.app = create_app(self.settings)
        self.client = self.enterContext(TestClient(self.app))

    def lecture(self, probe=None):
        with patch("app.uploads.probe_audio", return_value=probe or probe_result()):
            response = self.client.post("/api/lectures", data=FIELDS,
                                        files={"audio": ("lecture.wav", AUDIO, "audio/wav")})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def update(self, session, payload):
        return self.client.patch(f'/api/lectures/{session["lecture_id"]}/audio-start-time', json=payload)

    def test_unknown_then_user_time_only_seconds_and_round_trip(self):
        session = self.lecture()
        self.assertEqual(session["audio_start_time"]["status"], "unknown")
        response = self.update(session, {"time": "10:01:07"})
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        state = saved["audio_start_time"]
        self.assertEqual(state["local_datetime"], "2026-09-28T10:01:07")
        self.assertEqual(state["status"], "user_confirmed")
        self.assertEqual(state["source"], "user")
        self.assertEqual(state["confidence"], "user_confirmed")
        self.assertEqual(state["date_source"], "lecture_date")
        self.assertFalse(state["timezone_known"])
        self.assertIsNone(state["aware_datetime"])
        self.assertIsNone(state["timezone_offset"])
        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["history"][0]["previous"]["status"], "unknown")
        self.assertEqual(read_session(self.settings, session["lecture_id"]), saved)
        self.assertEqual(self.client.get(f'/api/lectures/{session["lecture_id"]}').json(), saved)
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), saved)

    def test_candidates_do_not_become_effective_or_change_lecture_date(self):
        session = self.lecture(probe_result("2026-09-27T10:00:58Z", "2026-09-28T13:00:58+03:00"))
        state = session["audio_start_time"]
        self.assertEqual(state["status"], "metadata_candidate")
        self.assertEqual(state["confidence"], "unverified")
        self.assertIsNone(state["local_datetime"])
        self.assertIsNone(state["aware_datetime"])
        self.assertEqual(len(state["metadata_candidates"]), 2)
        self.assertEqual(state["metadata_candidates"][0]["local_datetime"], "2026-09-27T10:00:58")
        self.assertEqual(state["metadata_candidates"][0]["timezone_offset"], "+00:00")
        response = self.update(session, {"time": "10:01:00"})
        self.assertEqual(response.status_code, 200)
        saved = response.json()
        self.assertEqual(saved["audio_start_time"]["local_datetime"], "2026-09-28T10:01:00")
        self.assertFalse(saved["audio_start_time"]["timezone_known"])
        self.assertEqual(saved["audio_probe"], session["audio_probe"])
        self.assertEqual(saved["audio_start_time"]["metadata_candidates"], state["metadata_candidates"])

    def test_invalid_and_timezone_unknown_candidates_are_labelled(self):
        session = self.lecture(probe_result("not a date", "2026-09-28T10:00:58"))
        first, second = session["audio_start_time"]["metadata_candidates"]
        self.assertEqual(first["status"], "invalid")
        self.assertEqual(first["raw_value"], "not a date")
        self.assertIsNone(first["local_datetime"])
        self.assertFalse(second["timezone_known"])
        self.assertEqual(second["status"], "parsed")
        self.assertIsNone(session["audio_start_time"]["local_datetime"])
        session = self.lecture(probe_result("2026-09-28T10:00:58+03:60"))
        self.assertEqual(session["audio_start_time"]["metadata_candidates"][0]["status"], "invalid")

    def test_explicit_date_and_offset_and_minute_only(self):
        session = self.lecture()
        response = self.update(session, {"time": "23:59:59", "date": "2026-09-27", "timezone_offset": "+03:00"})
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        self.assertEqual(saved["lecture_date"], FIELDS["lecture_date"])
        state = saved["audio_start_time"]
        self.assertEqual(state["local_datetime"], "2026-09-27T23:59:59")
        self.assertEqual(state["aware_datetime"], "2026-09-27T23:59:59+03:00")
        self.assertEqual(state["date_source"], "user_selected_date")
        self.assertTrue(state["timezone_known"])
        state = self.update(saved, {"time": "00:00", "timezone_offset": "-04:30"}).json()["audio_start_time"]
        self.assertEqual(state["aware_datetime"], "2026-09-28T00:00:00-04:30")
        self.assertEqual(state["revision"], 2)

    def test_invalid_user_inputs_leave_metadata_unchanged(self):
        session = self.lecture()
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        before = path.read_bytes()
        for payload in ({"time": "24:00:00"}, {"time": "10:01:60"}, {"time": "10:99"},
                        {"time": "10:01:07.5"}, {"time": "10:01Z"}, {"time": ""},
                        {"time": "10:01:00", "date": "2026-02-30"},
                        {"time": "10:01:00", "date": "20260928"},
                        {"time": "10:01:00", "timezone_offset": "+24:00"},
                        {"time": "10:01:00", "timezone_offset": "+03:60"},
                        {"time": "10:01:00", "timezone_offset": "local"},
                        {"time": "10:01:00", "timezone_offset": ""},
                        {"time": 123}, {}, {"time": None, "date": FIELDS["lecture_date"]},
                        {"time": "10:01:00", "source": "derived_estimate"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.update(session, payload).status_code, 422)
                self.assertEqual(path.read_bytes(), before)

    def test_overrides_history_idempotence_and_clear(self):
        session = self.lecture(probe_result("2026-09-28T10:00:58Z"))
        first = self.update(session, {"time": "10:01:00"}).json()
        repeat = self.update(first, {"time": "10:01:00"}).json()
        self.assertEqual(first, repeat)
        second = self.update(first, {"time": "10:02:03"}).json()
        history = second["audio_start_time"]["history"]
        self.assertEqual(history[-1]["previous"]["local_datetime"], "2026-09-28T10:01:00")
        self.assertEqual(history[-1]["current"]["local_datetime"], "2026-09-28T10:02:03")
        cleared = self.update(second, {"time": None}).json()["audio_start_time"]
        self.assertEqual(cleared["status"], "metadata_candidate")
        self.assertIsNone(cleared["local_datetime"])
        self.assertEqual(cleared["revision"], 3)
        self.assertTrue(cleared["metadata_candidates"])
        session = self.lecture()
        confirmed = self.update(session, {"time": "10:01:00"}).json()
        self.assertEqual(self.update(confirmed, {"time": None}).json()["audio_start_time"]["status"], "unknown")

    def test_history_is_bounded(self):
        session = self.lecture()
        for second in range(HISTORY_LIMIT + 3):
            session = self.update(session, {"time": f"10:01:{second:02d}"}).json()
        self.assertEqual(len(session["audio_start_time"]["history"]), HISTORY_LIMIT)
        self.assertEqual(session["audio_start_time"]["revision"], HISTORY_LIMIT + 3)

    def test_start_edits_preserve_audio_and_every_other_session_field(self):
        session = self.lecture()
        plan = {"status": "success", "success": True, "plan": {
            "segments": [{"global_start_seconds": 0, "global_end_seconds": .025}]}}
        exports = {"status": "success", "success": True, "parts": [
            {"global_start_seconds": 0, "global_end_seconds": .025, "overlap_after_seconds": 0}]}
        session = save_segmentation(self.settings, session, plan)
        session = save_exports(self.settings, session, exports)
        root = self.settings.data_root / "lectures" / session["lecture_id"]
        original = root / "original/audio/lecture.wav"
        before = original.read_bytes(), original.stat().st_mtime_ns
        response = self.update(session, {"time": "10:01:07", "timezone_offset": "+03:00"})
        self.assertEqual(response.status_code, 200)
        saved = response.json()
        changed = {"audio_start_time", "visual_timeline", "visual_part_mapping"}
        self.assertEqual({key: value for key, value in saved.items() if key not in changed},
                         {key: value for key, value in session.items() if key not in changed})
        self.assertEqual((original.read_bytes(), original.stat().st_mtime_ns), before)
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), session["uploaded_files"]["audio"]["sha256"])
        self.assertEqual(list(root.glob("processed/*")), [])
        self.assertEqual(list(root.glob("generated/*")), [])

    def test_late_probe_publication_keeps_user_confirmation(self):
        session = self.lecture()
        confirmed = self.update(session, {"time": "10:01:07"}).json()
        saved = save_probe(self.settings, session, probe_result("2026-09-28T10:00:58Z"))
        self.assertEqual(saved["audio_start_time"]["local_datetime"], "2026-09-28T10:01:07")
        self.assertEqual(saved["audio_start_time"]["history"], confirmed["audio_start_time"]["history"])
        self.assertEqual(saved["audio_start_time"]["revision"], 1)
        self.assertTrue(saved["audio_start_time"]["metadata_candidates"])

    def test_busy_audio_processing_refuses_metadata_write(self):
        session = self.lecture()
        self.app.state.processing_lock.acquire()
        try:
            self.assertEqual(self.update(session, {"time": "10:01:00"}).status_code, 409)
        finally:
            self.app.state.processing_lock.release()
        self.assertEqual(read_session(self.settings, session["lecture_id"]), session)

    def test_legacy_sessions_have_nonwriting_view_and_can_be_edited(self):
        session = self.lecture(probe_result("2026-09-28T10:00:58Z"))
        del session["audio_start_time"]
        path = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        path.write_text(json.dumps(session), encoding="utf-8")
        before = path.read_bytes()
        loaded = self.client.get(f'/api/lectures/{session["lecture_id"]}').json()
        self.assertEqual(loaded["audio_start_time"]["status"], "metadata_candidate")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.update(loaded, {"time": "10:01:00"}).status_code, 200)

    def test_estimated_state_stays_separate_from_media_candidates(self):
        session = self.lecture()
        estimated = copy.deepcopy(session["audio_start_time"])
        estimated.update(local_datetime="2026-09-28T10:01:00", source="derived_estimate",
                         status="estimated", confidence="estimated")
        session["audio_start_time"] = estimated
        session["audio_probe"] = probe_result("2026-09-28T10:00:58Z")
        state = with_candidates(session)
        self.assertEqual(state["status"], "estimated")
        self.assertEqual(state["source"], "derived_estimate")
        self.assertEqual(state["local_datetime"], "2026-09-28T10:01:00")


if __name__ == "__main__":
    unittest.main()
