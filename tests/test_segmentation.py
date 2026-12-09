import array
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient

from app.audio import analyze_segmentation, detect_quiet_regions, parse_quiet_regions, probe_audio
from app.config import Settings, load_settings
from app.main import create_app
from app.normalization import file_hash, normalize_audio
from app.segmentation import plan_boundaries
from app.storage import SessionWriter, read_session, save_probe, save_processing, save_segmentation

FFMPEG = os.environ.get("RECORA_TEST_FFMPEG") or shutil.which("ffmpeg")
FFPROBE = os.environ.get("RECORA_TEST_FFPROBE") or shutil.which("ffprobe")


def regions(*pairs):
    return [{"start_seconds": start, "end_seconds": end} for start, end in pairs]


def synthetic_audio(duration, quiet=(), *, channels=1, active_second_channel=False, amplitude=0.3):
    """Generated PCM tone, low background noise in pauses, no external media."""
    rate = 16000
    samples = array.array("h")
    for frame in range(round(duration * rate)):
        t = frame / rate
        is_quiet = any(start <= t < end for start, end in quiet)
        tone = math.sin(2 * math.pi * 440 * t)
        value = round(32767 * (0.001 if is_quiet else amplitude) * tone)
        samples.append(value)
        if channels == 2:
            samples.append(round(32767 * amplitude * tone) if active_second_channel else value)
    if __import__("sys").byteorder != "little":
        samples.byteswap()
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(samples.tobytes())
    return output.getvalue()


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()

    def test_default_61_minute_plan_and_full_contiguous_coverage(self):
        plan = plan_boundaries(3660, regions((1498, 1502), (2997, 3001)), self.settings)
        self.assertEqual([b["global_timestamp_seconds"] for b in plan["boundaries"]], [1500, 2999])
        self.assertEqual([b["distance_from_ideal_seconds"] for b in plan["boundaries"]], [0, 1])
        self.assertEqual(plan["segments"][0]["global_start_seconds"], 0)
        self.assertEqual(plan["segments"][-1]["global_end_seconds"], 3660)
        self.assertEqual(sum(s["duration_seconds"] for s in plan["segments"]), 3660)
        for left, right in zip(plan["segments"], plan["segments"][1:]):
            self.assertEqual(left["global_end_seconds"], right["global_start_seconds"])
        self.assertFalse(plan["audio_split"])
        self.assertFalse(plan["silence_removed"])

    def test_fallbacks_ignore_tiny_and_outside_window_pauses(self):
        plan = plan_boundaries(3660, regions((1499.9, 1500.1), (900, 903), (3300, 3302)), self.settings)
        self.assertEqual([b["global_timestamp_seconds"] for b in plan["boundaries"]], [1500, 3000])
        self.assertTrue(all(b["reason"] == "fallback_target" and b["quiet_interval"] is None
                            and b["distance_from_ideal_seconds"] == 0 for b in plan["boundaries"]))

    def test_ranking_nearest_then_longest_then_earliest_and_input_order(self):
        for candidates, expected in [(((1494, 1496), (1501, 1503)), 1502),
                                     (((1488, 1492), (1509, 1511)), 1490),
                                     (((1489, 1491), (1509, 1511)), 1490)]:
            with self.subTest(candidates=candidates):
                first = plan_boundaries(2000, regions(*candidates), self.settings)
                second = plan_boundaries(2000, regions(*reversed(candidates)), self.settings)
                self.assertEqual(first, second)
                self.assertEqual(first["boundaries"][0]["global_timestamp_seconds"], expected)

    def test_short_at_target_and_subsecond_files_are_one_segment(self):
        for duration in (0.02, 10, 1499.9, 1500):
            with self.subTest(duration=duration):
                plan = plan_boundaries(duration, [], self.settings)
                self.assertEqual(plan["boundaries"], [])
                self.assertEqual(plan["segments"][0]["duration_seconds"], duration)

    def test_later_than_target_candidate_and_relative_next_target(self):
        plan = plan_boundaries(4000, regions((1518, 1522), (3018, 3022)), self.settings)
        self.assertEqual([b["global_timestamp_seconds"] for b in plan["boundaries"]], [1520, 3020])
        self.assertEqual(plan["boundaries"][1]["ideal_target_seconds"], 3020)

    def test_endpoints_and_window_edges_never_create_empty_segments(self):
        for quiet in (regions((1199, 1201)), regions((1499, 1501)), regions((0, 1501))):
            plan = plan_boundaries(1501, quiet, self.settings)
            self.assertTrue(all(s["duration_seconds"] > 0 for s in plan["segments"]))
            self.assertEqual(plan["timeline_end_seconds"], 1501)
        self.assertEqual(plan_boundaries(2000, regions((1619, 1621)), self.settings)
                         ["boundaries"][0]["global_timestamp_seconds"], 1620)

    def test_long_quiet_region_crossing_window_still_supplies_a_candidate(self):
        plan = plan_boundaries(3660, regions((0, 3660)), self.settings)
        self.assertEqual(plan["boundaries"][0]["reason"], "quiet_region")
        self.assertEqual(plan["boundaries"][0]["global_timestamp_seconds"], 1410)
        self.assertEqual(plan["boundaries"][0]["quiet_interval"], regions((0, 3660))[0])

    def test_invalid_intervals_and_durations_refused(self):
        for duration in (0, -1, math.nan, math.inf, True):
            with self.assertRaises(ValueError):
                plan_boundaries(duration, [], self.settings)
        for interval in ((-1, 1), (1, 1), (2, 1), (1, 2001), (1, math.inf)):
            with self.assertRaises(ValueError):
                plan_boundaries(2000, regions(interval), self.settings)

    def test_configurable_validated_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"quiet_threshold_db": -45, "minimum_quiet_seconds": 1.5,
                      "target_segment_seconds": 25, "segment_window_min_seconds": 20,
                      "segment_window_max_seconds": 27}
            (root / "config.local.json").write_text(json.dumps(config))
            settings = load_settings(root)
            self.assertEqual(settings.quiet_threshold_db, -45)
            self.assertEqual(plan_boundaries(61, [], settings)["boundaries"][0]["global_timestamp_seconds"], 25)
            for key, value in (("quiet_threshold_db", "-40;bad"), ("quiet_threshold_db", 0),
                               ("minimum_quiet_seconds", 0), ("minimum_quiet_seconds", True),
                               ("target_segment_seconds", 10), ("segment_window_max_seconds", math.nan)):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    (root / "config.local.json").write_text(json.dumps({**config, key: value}))
                    load_settings(root)


class DetectionTests(unittest.TestCase):
    def test_leading_trailing_and_short_intervals(self):
        log = ["[silencedetect @ 123] silence_start: 0",
               "[silencedetect @ 123] silence_end: 2 | silence_duration: 2",
               "[silencedetect @ 123] silence_start: 5",
               "[silencedetect @ 123] silence_end: 5.2 | silence_duration: 0.2",
               "[silencedetect @ 123] silence_start: 9"]
        self.assertEqual(parse_quiet_regions(log, 10, 1), regions((0, 2), (9, 10)))
        self.assertEqual(parse_quiet_regions(["private text"], 10, 1), [])

    def test_invalid_and_unordered_events_fail_closed(self):
        for log in (["silence_start: NaN"], ["silence_start: 20"],
                    ["silence_end: 2"], ["silence_start: 2", "silence_start: 3"],
                    ["silence_start: 4", "silence_end: 3"]):
            with self.subTest(log=log), self.assertRaises(ValueError):
                parse_quiet_regions([f"[silencedetect @ 123] {line}" for line in log], 10, 1)

    def test_full_log_not_tail_and_safe_discarded_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = {"duration_seconds": 2000, "sample_rate": 16000, "container_format": "wav",
                     "selected_audio_stream_index": 0}
            def run(args, **kwargs):
                self.assertFalse(kwargs["shell"])
                self.assertEqual(args[-3:], ["-f", "null", "-"])
                self.assertIn("file", args)
                self.assertEqual(args[args.index("-map") + 1], "0:0")
                self.assertIn("asetpts=PTS-STARTPTS,silencedetect=noise=-40dB:duration=1:mono=0", args)
                for option in ("-ss", "-to", "-t", "-shortest", "silenceremove"):
                    self.assertNotIn(option, args)
                kwargs["stderr"].write(b"[Parsed_silencedetect_1 @ 123] silence_start: 1498\n"
                                       b"[Parsed_silencedetect_1 @ 123] silence_end: 1502 | silence_duration: 4\n"
                                       + b"private diagnostic line\n" * 5000)
                return SimpleNamespace(returncode=0)
            with patch("app.normalization._executable", return_value="ffmpeg.exe"), \
                 patch("app.audio.subprocess.run", side_effect=run):
                detected = detect_quiet_regions(Settings(data_root=root), root / "source.wav", media, root)
            self.assertEqual(detected, regions((1498, 1502)))
            self.assertLessEqual(len((root / "quiet.stderr.txt").read_text()), 4096)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        writer = SessionWriter(self.settings)
        writer.begin_file("audio", "lecture.wav", "audio/wav")
        writer.write_file(b"original audio")
        writer.end_file()
        self.session = writer.commit("Fixture", "2026-09-28")
        self.root = writer.path
        self.original = self.root / "original/audio/lecture.wav"
        self.processing = {"success": True, "status": "not_needed", "output_source": "original",
                           "run_id": "a" * 32, "output_sha256": file_hash(self.original),
                           "output_duration_seconds": 3660}
        self.session = save_processing(self.settings, self.session, self.processing)
        self.media = {"duration_seconds": 3660, "sample_rate": 16000,
                      "selected_audio_stream_index": 0, "warnings": []}

    def analyze(self, session=None, failure=None):
        with patch("app.audio.probe_local_media", return_value=self.media), \
             patch("app.audio.detect_quiet_regions", return_value=regions((1498, 1502), (2998, 3002)),
                   side_effect=failure) as detection:
            result = analyze_segmentation(self.settings, session or self.session)
        return result, detection

    def test_original_skip_source_plan_json_and_rerun_preservation(self):
        first, detection = self.analyze()
        second, _ = self.analyze()
        self.assertTrue(first["success"], first)
        self.assertEqual(detection.call_args.args[1], self.original)
        self.assertEqual(first["source"]["kind"], "original")
        self.assertNotEqual(first["run_id"], second["run_id"])
        for result in (first, second):
            self.assertEqual(json.loads((self.root / result["plan_filename"]).read_text()), result)
        self.assertEqual(self.original.read_bytes(), b"original audio")
        self.assertFalse((self.root / "processed").exists())
        self.assertFalse(list((self.root / "generated").rglob("*.wav")))
        self.assertNotIn(str(self.settings.data_root), json.dumps(first))

    def test_derived_source_used_and_hash_checked(self):
        path = self.root / "processed" / self.processing["run_id"] / "normalized.m4a"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"processed audio")
        session = {**self.session, "audio_processing": {**self.processing, "status": "success",
                   "output_source": "derived", "output_sha256": file_hash(path)}}
        result, detection = self.analyze(session)
        self.assertTrue(result["success"], result)
        self.assertEqual(detection.call_args.args[1], path)
        path.write_bytes(b"tampered processed audio")
        result, detection = self.analyze(session)
        self.assertFalse(result["success"])
        detection.assert_not_called()

    def test_failures_do_not_publish_plan_or_modify_audio(self):
        for failure in (subprocess.TimeoutExpired("ffmpeg", 120), ValueError("decode failed"), OSError()):
            result, _ = self.analyze(failure=failure)
            self.assertFalse(result["success"])
            self.assertIsNone(result["plan"])
            self.assertIsNone(result["plan_filename"])
        self.original.write_bytes(b"externally modified")
        result, detection = self.analyze()
        self.assertIn("Original integrity", result["error"])
        detection.assert_not_called()
        self.assertEqual(self.original.read_bytes(), b"externally modified")

    def test_source_changes_during_analysis_are_refused(self):
        def change(*args):
            self.original.write_bytes(b"external edit")
            return regions((1498, 1502))
        result, _ = self.analyze(failure=change)
        self.assertFalse(result["success"])
        self.assertIsNone(result["plan"])

    def test_missing_processing_and_duration_mismatch_refused(self):
        for processing in (None, {"success": False}, {**self.processing, "output_duration_seconds": 4000}):
            result, detection = self.analyze({**self.session, "audio_processing": processing})
            self.assertFalse(result["success"])
            detection.assert_not_called()

    def test_route_status_lock_restart_and_normalization_preserved(self):
        app = create_app(self.settings)
        url = f'/api/lectures/{self.session["lecture_id"]}'
        with TestClient(app) as client:
            app.state.processing_lock.acquire()
            try:
                self.assertEqual(client.post(url + "/plan-segments").status_code, 409)
                self.assertEqual(client.get(url).status_code, 200)
                self.assertEqual(client.post(url + "/normalize").status_code, 409)
            finally:
                app.state.processing_lock.release()
            with patch("app.audio.probe_local_media", return_value=self.media), \
                 patch("app.audio.detect_quiet_regions", return_value=regions((1498, 1502))):
                response = client.post(url + "/plan-segments")
            self.assertEqual(response.status_code, 200, response.text)
            session = response.json()
            self.assertTrue(session["audio_segmentation"]["success"])
            self.assertEqual(session["audio_processing"], self.processing)
            self.assertEqual(session["processing_status"], "segments_planned")
            self.assertEqual(client.get(url).json(), session)
            self.assertEqual(client.get(url + "/processed-audio").content, b"original audio")
            self.assertEqual(client.post("/api/lectures/invalid/plan-segments").status_code, 404)
        save_segmentation(self.settings, read_session(self.settings, self.session["lecture_id"]),
                          {"status": "running", "success": False, "error": None})
        with TestClient(create_app(self.settings)) as client:
            session = client.get(url).json()
            self.assertEqual(session["audio_segmentation"]["status"], "interrupted")
            self.assertEqual(session["audio_processing"], self.processing)


@unittest.skipUnless(FFMPEG and FFPROBE, "set RECORA_TEST_FFMPEG/RECORA_TEST_FFPROBE or install tools on PATH")
class RealAudioTests(unittest.TestCase):
    def test_synthetic_detection_and_deterministic_planning(self):
        cases = [("near_target", 61, ((24, 26), (49, 51)), [25, 50]),
                 ("no_candidate", 61, ((5, 7), (24.9, 25.1)), [25, 50]),
                 ("multiple", 40, ((21, 23), (25.5, 26.5)), [26]),
                 ("very_short", 0.2, (), []), ("shorter_than_target", 19, ((5, 7),), [])]
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory) / "data", ffmpeg_path=FFMPEG,
                                ffprobe_path=FFPROBE, target_segment_seconds=25,
                                segment_window_min_seconds=20, segment_window_max_seconds=27)
            for name, duration, quiet, expected in cases:
                with self.subTest(name=name):
                    payload = synthetic_audio(duration, quiet)
                    writer = SessionWriter(settings)
                    writer.begin_file("audio", name + ".wav", "audio/wav")
                    writer.write_file(payload)
                    writer.end_file()
                    session = writer.commit(name, "2026-09-28")
                    session = save_probe(settings, session, probe_audio(settings, session))
                    source = writer.path / "original/audio" / (name + ".wav")
                    # Step 2.2 original-as-processed decision, without running
                    # unrelated loudness passes for every short detector case.
                    session = save_processing(settings, session, {"status": "not_needed", "success": True,
                        "run_id": "b" * 32, "output_source": "original", "output_sha256": file_hash(source),
                        "output_duration_seconds": session["audio_probe"]["media_metadata"]["duration_seconds"]})
                    first = analyze_segmentation(settings, session)
                    second = analyze_segmentation(settings, session)
                    self.assertTrue(first["success"], first)
                    self.assertEqual(first["plan"], second["plan"])
                    boundaries = first["plan"]["boundaries"]
                    self.assertEqual(len(boundaries), len(expected))
                    for boundary, timestamp in zip(boundaries, expected):
                        self.assertAlmostEqual(boundary["global_timestamp_seconds"], timestamp, places=2)
                        self.assertEqual(boundary["reason"], "fallback_target" if name == "no_candidate" else "quiet_region")
                    self.assertEqual(source.read_bytes(), payload)
                    self.assertEqual(first["plan"]["timeline_end_seconds"], duration)

    def test_verified_boosted_source_and_stereo_active_channel(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory) / "data", ffmpeg_path=FFMPEG,
                                ffprobe_path=FFPROBE, target_segment_seconds=25,
                                segment_window_min_seconds=20, segment_window_max_seconds=27)
            for amplitude, channels, active_second in ((0.01, 1, False), (0.3, 2, True)):
                payload = synthetic_audio(40, ((24, 26),), amplitude=amplitude,
                                          channels=channels, active_second_channel=active_second)
                writer = SessionWriter(settings)
                writer.begin_file("audio", "source.wav", "audio/wav")
                writer.write_file(payload)
                writer.end_file()
                session = writer.commit("processed source", "2026-09-28")
                session = save_probe(settings, session, probe_audio(settings, session))
                processing = normalize_audio(settings, session)
                self.assertTrue(processing["success"], processing)
                session = save_processing(settings, session, processing)
                result = analyze_segmentation(settings, session)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["source"]["sha256"], processing["output_sha256"])
                self.assertEqual(result["source"]["duration_seconds"], processing["output_duration_seconds"])
                if active_second:
                    self.assertEqual(result["plan"]["boundaries"][0]["reason"], "fallback_target")
                else:
                    self.assertEqual(result["source"]["kind"], "derived")
                    self.assertEqual(result["plan"]["boundaries"][0]["reason"], "quiet_region")
                self.assertEqual((writer.path / "original/audio/source.wav").read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
