import array
from copy import deepcopy
from dataclasses import replace
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient

from app.audio import analyze_segmentation, probe_audio
from app.config import Settings, load_settings
from app.exports import export_audio_parts, human_time, part_download
from app.main import create_app
from app.normalization import file_hash, normalize_audio
from app.segmentation import export_ranges, plan_boundaries
from app.storage import SessionWriter, save_probe, save_processing, save_segmentation, save_exports
from test_segmentation import synthetic_audio

FFMPEG = os.environ.get("RECORA_TEST_FFMPEG") or shutil.which("ffmpeg")
FFPROBE = os.environ.get("RECORA_TEST_FFPROBE") or shutil.which("ffprobe")


class RangeTests(unittest.TestCase):
    def test_near_90_minute_no_silence_keeps_final_source_end(self):
        duration = 90 * 60 + 37
        plan = plan_boundaries(duration, [], Settings())
        self.assertTrue(all(boundary["reason"] == "fallback_target"
                            for boundary in plan["boundaries"]))
        self.assertEqual([segment["global_end_seconds"] for segment in plan["segments"]],
                         [1500.0, 3000.0, 4500.0, duration])
        parts = export_ranges(plan, 5)
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0]["global_start_seconds"], 0)
        self.assertEqual(parts[-1]["global_end_seconds"], duration)
        self.assertTrue(all(left["nominal_end_seconds"] == right["nominal_start_seconds"]
                            for left, right in zip(parts, parts[1:])))

    def test_61_minute_plan_overlap_and_coverage(self):
        plan = plan_boundaries(3660, [], Settings())
        original = deepcopy(plan)
        parts = export_ranges(plan, 5)
        self.assertEqual([(p["global_start_seconds"], p["global_end_seconds"]) for p in parts],
                         [(0, 1505), (1500, 3005), (3000, 3660)])
        self.assertEqual([p["overlap_before_seconds"] for p in parts], [0, 5, 5])
        self.assertEqual([p["overlap_after_seconds"] for p in parts], [5, 5, 0])
        self.assertEqual(plan, original)

    def test_zero_overlap_short_final_and_no_negative_or_excess_ranges(self):
        for duration in (0.02, 10, 1500, 1500.1, 3002, 3660):
            plan = plan_boundaries(duration, [], Settings())
            for overlap in (0, 5, 60):
                with self.subTest(duration=duration, overlap=overlap):
                    parts = export_ranges(plan, overlap)
                    self.assertEqual(parts[0]["global_start_seconds"], 0)
                    self.assertEqual(parts[-1]["global_end_seconds"], duration)
                    for part in parts:
                        self.assertTrue(0 <= part["global_start_seconds"] < part["global_end_seconds"] <= duration)
                    for left, right in zip(parts, parts[1:]):
                        self.assertGreaterEqual(left["global_end_seconds"], right["global_start_seconds"])
            if duration <= 1500:
                self.assertEqual(len(parts), 1)
                self.assertEqual(parts[0]["overlap_after_seconds"], 0)

    def test_invalid_or_gapped_plans_refused(self):
        plan = plan_boundaries(3660, [], Settings())
        bad = []
        for edit in (lambda p: p["segments"][1].update(global_start_seconds=1501),
                     lambda p: p["segments"][-1].update(global_end_seconds=3659),
                     lambda p: p["boundaries"][0].update(global_timestamp_seconds=1499),
                     lambda p: p["segments"][0].update(global_start_seconds=-1),
                     lambda p: p["segments"][0].update(duration_seconds=math.inf),
                     lambda p: p.update(silence_removed=True)):
            broken = deepcopy(plan)
            edit(broken)
            bad.append(broken)
        for broken in bad:
            with self.assertRaises(ValueError):
                export_ranges(broken, 5)

    def test_overlap_configuration_and_human_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for overlap in (0, 2.5, 60):
                (root / "config.local.json").write_text(json.dumps({"overlap_seconds": overlap}))
                self.assertEqual(load_settings(root).overlap_seconds, overlap)
            for value in (-1, 61, True, "5", math.inf):
                with self.assertRaises(ValueError):
                    Settings(overlap_seconds=value)
        self.assertEqual(human_time(3660.125), "01:01:00.125")
        self.assertEqual(human_time(59.9999), "00:01:00.000")


class ExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.make_session()

    def make_session(self, duration=3660, filename="lecture.wav", codec="pcm_s16le", derived=False):
        writer = SessionWriter(self.settings)
        writer.begin_file("audio", filename, "audio/wav")
        writer.write_file(b"original audio")
        writer.end_file()
        session = writer.commit("Fixture", "2026-09-28")
        self.root = writer.path
        self.original = self.root / "original/audio" / filename
        self.source_path = self.original
        source_filename = f"original/audio/{filename}"
        source_run = "a" * 32
        if derived:
            self.source_path = self.root / "processed" / source_run / "normalized.m4a"
            self.source_path.parent.mkdir(parents=True)
            self.source_path.write_bytes(b"processed audio")
            source_filename = f"processed/{source_run}/normalized.m4a"
            codec = "aac"
        processing = {"success": True, "status": "success" if derived else "not_needed",
                      "output_source": "derived" if derived else "original", "run_id": source_run,
                      "output_sha256": file_hash(self.source_path), "output_duration_seconds": duration}
        session = save_processing(self.settings, session, processing)
        analysis = {"success": True, "status": "success", "run_id": "b" * 32,
                    "source": {"kind": processing["output_source"], "processing_run_id": source_run,
                               "filename": source_filename, "sha256": processing["output_sha256"],
                               "duration_seconds": duration, "selected_audio_stream_index": 0},
                    "plan": plan_boundaries(duration, [], self.settings)}
        plan_path = self.root / "generated" / analysis["run_id"] / "segmentation.json"
        plan_path.parent.mkdir(parents=True)
        plan_path.write_text(json.dumps(analysis))
        self.session = save_segmentation(self.settings, session, analysis)
        self.media = {"audio_codec": codec, "duration_seconds": duration, "sample_rate": 16000,
                      "channels": 1, "selected_audio_stream_index": 0, "stream_start_seconds": 0.0,
                      "stream_count": 1, "warnings": [], "container_format": "wav" if codec == "pcm_s16le" else "mov"}
        self.output_durations = {}

    def fake_run(self, args, path, phase, timeout):
        if phase.endswith("_encode"):
            output = Path(args[-1])
            output.write_bytes(phase.encode())
            cut = re.search(r"atrim=start_sample=(\d+):end_sample=(\d+)", args[args.index("-af") + 1])
            self.output_durations[output.name] = (int(cut[2]) - int(cut[1])) / 16000
        return ""

    def fake_probe(self, settings, path):
        if path == self.source_path:
            return self.media
        return {**self.media, "audio_codec": "aac", "container_format": "mov",
                "duration_seconds": self.output_durations.get(path.name, self.media["duration_seconds"])}

    def export(self, session=None, run=None, probe=None, settings=None):
        with patch("app.exports._executable", return_value="ffmpeg.exe"), \
             patch("app.exports.probe_local_media", side_effect=probe or self.fake_probe), \
             patch("app.exports._run", side_effect=run or self.fake_run) as runner:
            result = export_audio_parts(settings or self.settings, session or self.session)
        return result, runner

    def test_export_metadata_coverage_and_direct_safe_cuts(self):
        result, runner = self.export()
        self.assertTrue(result["success"], result)
        self.assertTrue(result["original_integrity_verified"])
        self.assertTrue(result["coverage_verified"])
        self.assertEqual(result["part_count"], 3)
        self.assertEqual([part["duration_seconds"] for part in result["parts"]], [1505, 1505, 660])
        self.assertEqual(result["plan"], self.session["audio_segmentation"]["plan"])
        for part in result["parts"]:
            path, mime = part_download(self.settings, self.session["lecture_id"], result["run_id"], part["part_index"])
            self.assertEqual(path.name, part["filename"])
            self.assertTrue(path.stat().st_size)
            self.assertEqual(mime, "audio/mp4")
            self.assertTrue(part["verification"]["full_decode_passed"])
            self.assertEqual(part["source_processed_file"], "original/audio/lecture.wav")
        stored = self.root / "generated" / result["run_id"] / "segmentation.json"
        self.assertEqual(json.loads(stored.read_text()), result)
        for call in runner.call_args_list:
            args = call.args[0]
            if "-af" in args:
                self.assertEqual(args[args.index("-i") + 1], str(self.source_path))
                self.assertEqual(args[args.index("-b:a") + 1], "128000")
                self.assertIn("-n", args)
                for forbidden in ("-ss", "-t", "silenceremove", "loudnorm", "volume"):
                    self.assertNotIn(forbidden, args)
        self.assertEqual(self.original.read_bytes(), b"original audio")
        self.assertNotIn(str(self.settings.data_root), json.dumps(result))

    def test_repeat_reuses_verified_export_and_settings_change_gets_new_run(self):
        first, _ = self.export()
        session = {**self.session, "audio_exports": first}
        second, runner = self.export(session)
        self.assertEqual(second, first)
        runner.assert_not_called()
        third, _ = self.export(session, settings=replace(self.settings, overlap_seconds=2))
        self.assertTrue(third["success"], third)
        self.assertNotEqual(first["run_id"], third["run_id"])
        self.assertTrue((self.root / "generated" / first["run_id"] / "audio_parts/part_01.m4a").exists())

    def test_full_length_aac_copy_does_not_encode(self):
        self.make_session(duration=10, filename="lecture.m4a", codec="aac")
        result, runner = self.export()
        self.assertTrue(result["success"], result)
        self.assertFalse(result["parts"][0]["reencoded"])
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(runner.call_args.args[2], "part_01_decode")
        path, _ = part_download(self.settings, self.session["lecture_id"], result["run_id"], 1)
        self.assertEqual(path.read_bytes(), self.original.read_bytes())

    def test_run_id_collision_does_not_write_existing_export(self):
        first, _ = self.export()
        metadata = self.root / "generated" / first["run_id"] / "segmentation.json"
        before = metadata.read_bytes()
        with patch("app.exports.uuid4", return_value=type("Run", (), {"hex": first["run_id"]})()):
            result, runner = self.export()
        self.assertFalse(result["success"])
        runner.assert_not_called()
        self.assertEqual(metadata.read_bytes(), before)

    def test_derived_processed_source_is_used(self):
        self.make_session(derived=True)
        result, _ = self.export()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["source"]["kind"], "derived")
        self.assertTrue(all(p["source_processed_file"].startswith("processed/") for p in result["parts"]))
        self.assertEqual(self.source_path.read_bytes(), b"processed audio")

    def test_failure_and_partial_outputs_are_not_downloadable(self):
        def fail(args, path, phase, timeout):
            if phase == "part_02_encode":
                raise ValueError("decode failed")
            return self.fake_run(args, path, phase, timeout)
        result, _ = self.export(run=fail)
        self.assertFalse(result["success"])
        self.assertEqual(result["parts"][1]["status"], "failed")
        with self.assertRaises(Exception) as failure:
            part_download(self.settings, self.session["lecture_id"], result["run_id"], 1)
        self.assertEqual(failure.exception.status_code, 404)
        self.assertEqual(self.original.read_bytes(), b"original audio")

    def test_mismatched_output_empty_output_and_timeout_refused(self):
        def bad_probe(settings, path):
            output = self.fake_probe(settings, path)
            return output if path == self.source_path else {**output, "duration_seconds": output["duration_seconds"] - 2}
        result, _ = self.export(probe=bad_probe)
        self.assertFalse(result["success"])
        result, _ = self.export(run=lambda *args: (_ for _ in ()).throw(subprocess.TimeoutExpired("ffmpeg", 120)))
        self.assertIn("timed out", result["error"])
        def empty(args, path, phase, timeout):
            self.fake_run(args, path, phase, timeout)
            if phase.endswith("_encode"):
                Path(args[-1]).write_bytes(b"")
        result, _ = self.export(run=empty)
        self.assertFalse(result["success"])

    def test_stale_missing_tampered_source_or_changed_plan_refused_before_encoding(self):
        stale = {**self.session, "audio_processing": {**self.session["audio_processing"], "run_id": "c" * 32}}
        for session in (stale, {**self.session, "audio_segmentation": None}):
            result, runner = self.export(session)
            self.assertFalse(result["success"])
            runner.assert_not_called()
        plan_path = self.root / "generated" / ("b" * 32) / "segmentation.json"
        plan_path.write_text("{}")
        result, runner = self.export()
        self.assertIn("differs", result["error"])
        runner.assert_not_called()

    def test_external_source_change_during_export_invalidates_run(self):
        def change(args, path, phase, timeout):
            self.fake_run(args, path, phase, timeout)
            if phase == "part_03_decode":
                self.original.write_bytes(b"external edit")
        result, _ = self.export(run=change)
        self.assertFalse(result["success"])
        self.assertIn("changed during export", result["error"])

    def test_tampered_source_refused_before_tools_and_corrupt_part_not_reused(self):
        self.original.write_bytes(b"external edit")
        result, runner = self.export()
        self.assertFalse(result["success"])
        runner.assert_not_called()
        self.original.write_bytes(b"original audio")
        first, _ = self.export()
        path = self.root / "generated" / first["run_id"] / "audio_parts/part_01.m4a"
        path.write_bytes(b"external part edit")
        second, runner = self.export({**self.session, "audio_exports": first})
        self.assertTrue(second["success"], second)
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertTrue(runner.called)
        self.assertEqual(path.read_bytes(), b"external part edit")

    def test_route_lock_download_integrity_and_restart(self):
        app = create_app(self.settings)
        url = f'/api/lectures/{self.session["lecture_id"]}'
        with TestClient(app) as client:
            app.state.processing_lock.acquire()
            try:
                self.assertEqual(client.post(url + "/export-parts").status_code, 409)
                self.assertEqual(client.get(url).status_code, 200)
            finally:
                app.state.processing_lock.release()
            with patch("app.exports._executable", return_value="ffmpeg.exe"), \
                 patch("app.exports.probe_local_media", side_effect=self.fake_probe), \
                 patch("app.exports._run", side_effect=self.fake_run):
                response = client.post(url + "/export-parts")
            self.assertEqual(response.status_code, 200, response.text)
            session = response.json()
            result = session["audio_exports"]
            self.assertTrue(result["success"], result)
            self.assertEqual(session["audio_processing"], self.session["audio_processing"])
            self.assertEqual(session["audio_segmentation"], self.session["audio_segmentation"])
            download_url = url + f'/audio-parts/{result["run_id"]}/1'
            self.assertEqual(client.get(download_url).status_code, 200)
            self.assertEqual(client.get(url + f'/audio-parts/{result["run_id"]}/0').status_code, 404)
            self.assertEqual(client.get(url + '/audio-parts/invalid/1').status_code, 404)
            output = self.root / "generated" / result["run_id"] / "audio_parts/part_01.m4a"
            output.write_bytes(b"tampered")
            self.assertEqual(client.get(download_url).status_code, 503)
            self.assertEqual(client.post('/api/lectures/invalid/export-parts').status_code, 404)
        save_exports(self.settings, session, {"status": "running", "success": False, "error": None})
        with TestClient(create_app(self.settings)) as client:
            status = client.get(url).json()
            self.assertEqual(status["audio_exports"]["status"], "interrupted")
            self.assertEqual(status["audio_segmentation"], self.session["audio_segmentation"])


@unittest.skipUnless(FFMPEG and FFPROBE, "set RECORA_TEST_FFMPEG/RECORA_TEST_FFPROBE or install tools on PATH")
class RealExportTests(unittest.TestCase):
    def accepted(self, settings, payload, filename="fixture.wav", mime="audio/wav"):
        writer = SessionWriter(settings)
        writer.begin_file("audio", filename, mime)
        writer.write_file(payload)
        writer.end_file()
        session = writer.commit("Export fixture", "2026-09-28")
        session = save_probe(settings, session, probe_audio(settings, session))
        session = save_processing(settings, session, {"success": True, "status": "not_needed",
            "run_id": "a" * 32, "output_source": "original", "output_sha256": writer.audio["sha256"],
            "output_duration_seconds": session["audio_probe"]["media_metadata"]["duration_seconds"]})
        analysis = analyze_segmentation(settings, session)
        self.assertTrue(analysis["success"], analysis)
        return writer.path, save_segmentation(settings, session, analysis)

    def assert_playable(self, path):
        result = subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-i", str(path), "-f", "null", "-"],
                                capture_output=True, shell=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_short_files_and_untrimmed_compatible_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = Settings(data_root=root / "data", ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE)
            for duration in (0.2, 19):
                payload = synthetic_audio(duration, ((5, 7),))
                folder, session = self.accepted(settings, payload)
                result = export_audio_parts(settings, session)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["part_count"], 1)
                self.assertEqual(result["parts"][0]["global_end_seconds"], duration)
                self.assertTrue(result["parts"][0]["reencoded"])
                path, _ = part_download(settings, session["lecture_id"], result["run_id"], 1)
                self.assert_playable(path)
                self.assertEqual((folder / "original/audio/fixture.wav").read_bytes(), payload)
            source = root / "source.wav"
            source.write_bytes(synthetic_audio(10))
            for codec, suffix, mime in (("aac", ".m4a", "audio/mp4"), ("libmp3lame", ".mp3", "audio/mpeg")):
                encoded = root / ("source" + suffix)
                subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-i", str(source), "-c:a", codec,
                                "-b:a", "128000", str(encoded)], check=True, capture_output=True, timeout=30)
                payload = encoded.read_bytes()
                _, session = self.accepted(settings, payload, encoded.name, mime)
                result = export_audio_parts(settings, session)
                self.assertTrue(result["success"], result)
                self.assertFalse(result["parts"][0]["reencoded"])
                path, _ = part_download(settings, session["lecture_id"], result["run_id"], 1)
                self.assertEqual(path.read_bytes(), payload)
                self.assert_playable(path)

    def test_sample_boundaries_preserve_tones_pauses_and_stereo(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory) / "data", ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE,
                                target_segment_seconds=25, segment_window_min_seconds=20, segment_window_max_seconds=27)
            payload = synthetic_audio(61, ((24, 26), (49, 51)), channels=2)
            folder, session = self.accepted(settings, payload)
            result = export_audio_parts(settings, session)
            self.assertTrue(result["success"], result)
            self.assertEqual(result["part_count"], 3)
            for part in result["parts"]:
                self.assertEqual(part["verification"]["bitrate"], 192000)
                path, _ = part_download(settings, session["lecture_id"], result["run_id"], part["part_index"])
                decoded = subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-i", str(path),
                    "-f", "s16le", "-c:a", "pcm_s16le", "-"], capture_output=True, check=True, timeout=30).stdout
                samples = array.array("h")
                samples.frombytes(decoded)
                if __import__("sys").byteorder != "little":
                    samples.byteswap()
                # Master pauses map to the same local offsets in each part.
                start = part["global_start_seconds"]
                for quiet_start, quiet_end in ((24.2, 25.8), (49.2, 50.8)):
                    left, right = max(start + 0.2, quiet_start), min(part["global_end_seconds"] - 0.2, quiet_end)
                    if left < right:
                        sample_slice = samples[round((left - start) * 32000):round((right - start) * 32000)]
                        self.assertTrue(sample_slice)
                        self.assertLess(max(abs(value) for value in sample_slice), 150)
                local_length = len(samples) / 32000
                self.assertLessEqual(abs(local_length - part["requested_duration_seconds"]), part["verification"]["tolerance_seconds"])
            self.assertEqual((folder / "original/audio/fixture.wav").read_bytes(), payload)

    def test_boosted_aac_source_and_mp3_cuts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = Settings(data_root=root / "data", ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE,
                                target_segment_seconds=25, segment_window_min_seconds=20, segment_window_max_seconds=27)
            payload = synthetic_audio(40, ((24, 26),), amplitude=0.01)
            folder, session = self.accepted(settings, payload)
            processing = normalize_audio(settings, session)
            self.assertTrue(processing["success"], processing)
            self.assertEqual(processing["output_source"], "derived")
            session = save_processing(settings, session, processing)
            session = save_segmentation(settings, session, analyze_segmentation(settings, session))
            result = export_audio_parts(settings, session)
            self.assertTrue(result["success"], result)
            self.assertEqual(result["source"]["kind"], "derived")
            self.assertEqual(result["part_count"], 2)
            self.assertEqual(result["source"]["sha256"], processing["output_sha256"])
            self.assertEqual(result["parts"][-1]["global_end_seconds"], processing["output_duration_seconds"])
            self.assertEqual((folder / "original/audio/fixture.wav").read_bytes(), payload)
            source = root / "tone.wav"
            source.write_bytes(synthetic_audio(40, ((24, 26),)))
            mp3 = root / "source.mp3"
            subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-i", str(source), "-c:a", "libmp3lame",
                            "-b:a", "128000", str(mp3)], check=True, capture_output=True, timeout=30)
            folder, session = self.accepted(settings, mp3.read_bytes(), mp3.name, "audio/mpeg")
            result = export_audio_parts(settings, session)
            self.assertTrue(result["success"], result)
            self.assertEqual(result["part_count"], 2)
            for part in result["parts"]:
                self.assertTrue(part["reencoded"])
                path, _ = part_download(settings, session["lecture_id"], result["run_id"], part["part_index"])
                self.assert_playable(path)

    def test_real_61_minute_fixture_exports_three_playable_parts(self):
        rate = 8000
        tone = array.array("h", [round(10000 * math.sin(2 * math.pi * 440 * n / rate)) for n in range(rate)])
        if __import__("sys").byteorder != "little":
            tone.byteswap()
        block = tone.tobytes()
        output = io.BytesIO()
        with wave.open(output, "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            for second in range(3660):
                stream.writeframesraw(bytes(rate * 2) if 1498 <= second < 1502 or 2998 <= second < 3002 else block)
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory) / "data", ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE)
            payload = output.getvalue()
            folder, session = self.accepted(settings, payload)
            result = export_audio_parts(settings, session)
            self.assertTrue(result["success"], result)
            self.assertEqual(result["part_count"], 3)
            self.assertEqual(result["parts"][0]["global_start_seconds"], 0)
            self.assertEqual(result["parts"][-1]["global_end_seconds"], 3660)
            for part in result["parts"]:
                path, _ = part_download(settings, session["lecture_id"], result["run_id"], part["part_index"])
                self.assert_playable(path)
                self.assertTrue(part["size_bytes"])
            self.assertEqual((folder / "original/audio/fixture.wav").read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
