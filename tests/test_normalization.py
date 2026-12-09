import array
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient

from app.audio import probe_audio
from app.config import Settings
from app.main import create_app
from app.normalization import choose_gain, normalize_audio, parse_loudness, file_hash
from app.storage import SessionWriter, save_probe, save_processing, read_session

FFMPEG = os.environ.get("RECORA_TEST_FFMPEG") or shutil.which("ffmpeg")
FFPROBE = os.environ.get("RECORA_TEST_FFPROBE") or shutil.which("ffprobe")


def fixture(amplitude=0.01, channels=1, rate=16000):
    """8-second modulated tone with leading, middle, and trailing silence."""
    samples = array.array("h")
    for frame in range(rate * 8):
        t = frame / rate
        active = 0.5 <= t < 2.5 or 3.5 <= t < 5.5
        envelope = 0.7 + 0.3 * math.sin(2 * math.pi * 3 * t)
        value = round(32767 * amplitude * envelope * math.sin(2 * math.pi * 440 * t)) if active else 0
        samples.extend([value] * channels)
    if __import__("sys").byteorder != "little":
        samples.byteswap()
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(samples.tobytes())
    return output.getvalue()


def levels(lufs="-38.0", peak="-30.0"):
    return json.dumps({"input_i": lufs, "input_tp": peak, "input_lra": "3.0", "input_thresh": "-48.0"})


def media(codec="pcm_s16le", duration=8.0):
    return {"container_format": "wav" if codec != "aac" else "mov,mp4,m4a,3gp,3g2,mj2",
            "duration_seconds": duration, "sample_rate": 16000, "channels": 1,
            "selected_audio_stream_index": 0, "stream_start_seconds": 0.0,
            "audio_codec": codec, "warnings": []}


class GainTests(unittest.TestCase):
    def test_quiet_loud_usable_and_peak_limited_inputs(self):
        for lufs, peak, expected in ((-38, -30, 3), (-10, -2, 0), (-20.5, -7, 0), (-35, -4, 1),
                                     (-27.7, -1.39, 0), (-40, -2, 0), (-30, -20, 0),
                                     (-30.001, -20, 3), (-35, -3.49, 0), (-35, -3.5, 0.5)):
            with self.subTest(lufs=lufs):
                gain, _ = choose_gain(parse_loudness(levels(str(lufs), str(peak))))
                self.assertEqual(gain, expected)
                self.assertGreaterEqual(gain, 0)
                if gain:
                    self.assertLessEqual(peak + gain, -3)

    def test_silence_and_below_gate_do_not_receive_boost(self):
        gain, warnings = choose_gain(parse_loudness(levels("-inf", "-inf")))
        self.assertEqual(gain, 0)
        self.assertTrue(warnings)
        gain, _ = choose_gain(parse_loudness(levels("-inf", "-2")))
        self.assertEqual(gain, 0)

    def test_defensive_json_and_nonfinite_levels(self):
        result = parse_loudness("C:/private/input.wav\n" + levels() + "\nend")
        self.assertEqual(result["integrated_lufs"], -38)
        self.assertNotIn("private", json.dumps(result))
        for log in ("bad json", "{}", levels("NaN"), levels("Infinity"), levels("-200"), levels("0", "-inf")):
            with self.subTest(log=log), self.assertRaises(ValueError):
                parse_loudness(log)


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.original_bytes = fixture()
        writer = SessionWriter(self.settings)
        writer.begin_file("audio", "lecture.wav", "audio/wav")
        writer.write_file(self.original_bytes)
        writer.end_file()
        self.session = save_probe(self.settings, writer.commit("Physics", "2026-09-28"), {"success": True})
        self.root = writer.path
        self.original = self.root / "original/audio/lecture.wav"
        self.original_hash = file_hash(self.original)

    def fake_run(self, args, path, phase, timeout):
        if phase == "encoding":
            Path(args[-1]).write_bytes(b"derived audio")
        return levels() if phase == "input_analysis" else levels("-26", "-18")

    def process(self, output=None, run=None):
        with patch("app.normalization._executable", return_value="ffmpeg.exe"), \
             patch("app.normalization.probe_local_media", side_effect=[media(), output or media("aac")]), \
             patch("app.normalization._run", side_effect=run or self.fake_run) as mock_run:
            result = normalize_audio(self.settings, self.session)
        self.assertEqual(file_hash(self.original), self.original_hash)
        return result, mock_run

    def test_output_metadata_and_safe_single_gain_transform(self):
        result, run = self.process()
        self.assertTrue(result["success"], result)
        self.assertTrue((self.root / result["output_filename"]).exists())
        self.assertTrue(result["original_integrity_verified"])
        self.assertEqual(result["output_size_bytes"], len(b"derived audio"))
        self.assertTrue(result["duration_integrity"]["passed"])
        self.assertEqual(result["parameters"]["gain_filter"]["gain_db"], 3)
        encoding = run.call_args_list[1].args[0]
        self.assertEqual(encoding[encoding.index("-af") + 1], "volume=3.000dB:precision=double")
        self.assertIn("-n", encoding)
        for forbidden in ("-ss", "-t", "-to", "-shortest", "silenceremove", "atempo", "asetrate", "acompressor", "equalizer"):
            self.assertNotIn(forbidden, encoding)
        self.assertNotIn(str(self.settings.data_root), json.dumps(result))
        stored = json.loads((self.root / "processed" / result["run_id"] / "processing.json").read_text())
        self.assertEqual(stored, result)

    def test_reruns_keep_previous_outputs(self):
        first, _ = self.process()
        second, _ = self.process()
        self.assertNotEqual(first["run_id"], second["run_id"])
        for result in (first, second):
            self.assertEqual((self.root / result["output_filename"]).read_bytes(), b"derived audio")

    def test_real_lecture_levels_skip_gain_and_reencoding(self):
        with patch("app.normalization._executable", return_value="ffmpeg.exe"), \
             patch("app.normalization.probe_local_media", return_value=media()) as probe, \
             patch("app.normalization._run", return_value=levels("-27.7", "-1.39")) as run:
            result = normalize_audio(self.settings, self.session)
        self.assertEqual(result["status"], "not_needed")
        self.assertTrue(result["success"])
        self.assertEqual(result["decision"], "already_usable_level")
        self.assertEqual(result["output_source"], "original")
        self.assertFalse(result["normalization_applied"])
        self.assertEqual(result["parameters"]["gain_filter"]["gain_db"], 0)
        self.assertEqual(result["input_duration_seconds"], result["output_duration_seconds"])
        self.assertEqual(result["duration_integrity"]["tolerance_seconds"], 0)
        self.assertEqual(result["output_sha256"], self.original_hash)
        self.assertEqual((self.root / result["output_filename"]).read_bytes(), self.original_bytes)
        probe.assert_called_once()
        run.assert_called_once()
        self.assertFalse((self.root / "processed" / result["run_id"] / "normalized.m4a").exists())
        session = save_processing(self.settings, self.session, result)
        self.assertEqual(session["processing_status"], "normalization_not_needed")
        with TestClient(create_app(self.settings)) as client:
            response = client.get(f'/api/lectures/{session["lecture_id"]}/processed-audio')
            self.assertEqual(response.content, self.original_bytes)
            self.original.write_bytes(b"external change")
            self.assertEqual(client.get(f'/api/lectures/{session["lecture_id"]}/processed-audio').status_code, 503)

    def test_long_lecture_duration_tolerance_never_scales_with_length(self):
        for output_duration in (3691.787029, 3692.787029):
            with self.subTest(output_duration=output_duration), \
                 patch("app.normalization._executable", return_value="ffmpeg.exe"), \
                 patch("app.normalization.probe_local_media", side_effect=[media(duration=3691.787029), media("aac", output_duration)]), \
                 patch("app.normalization._run", side_effect=self.fake_run):
                result = normalize_audio(self.settings, self.session)
            self.assertEqual(result["success"], output_duration == 3691.787029)
            self.assertEqual(result["duration_integrity"]["tolerance_seconds"], 0.128)
            self.assertEqual(file_hash(self.original), self.original_hash)

    def test_timing_mismatch_and_offset_never_publish_output(self):
        for output in (media("aac", 7.0), {**media("aac"), "stream_start_seconds": 1.0},
                       {**media("aac"), "duration_seconds": None}):
            with self.subTest(output=output):
                result, _ = self.process(output)
                self.assertFalse(result["success"])
                self.assertIsNone(result["output_filename"])
                self.assertFalse(result["duration_integrity"]["passed"])
                self.assertFalse((self.root / "processed" / result["run_id"] / "normalized.m4a").exists())

    def test_encoded_clipping_is_rejected(self):
        def clipped(args, path, phase, timeout):
            return levels("-15", "0.2") if phase == "output_analysis" else self.fake_run(args, path, phase, timeout)
        result, _ = self.process(run=clipped)
        self.assertFalse(result["success"])
        self.assertIn("true peak", result["error"])

    def test_missing_ffmpeg_invalid_probe_and_changed_original(self):
        with patch("app.normalization.shutil.which", return_value=None):
            self.assertFalse(normalize_audio(self.settings, self.session)["success"])
        result = normalize_audio(self.settings, {**self.session, "audio_probe": {"success": False}})
        self.assertIn("successful audio probe", result["error"])
        self.original.write_bytes(b"externally changed")
        with patch("app.normalization._executable", return_value="ffmpeg.exe"), patch("app.normalization._run") as run:
            result = normalize_audio(self.settings, self.session)
        run.assert_not_called()
        self.assertIn("hash differs", result["error"])
        self.assertEqual(self.original.read_bytes(), b"externally changed")

    def test_timeout_and_decode_failure_preserve_original(self):
        for failure in (subprocess.TimeoutExpired("ffmpeg", 120), ValueError("FFmpeg input_analysis failed. Original retained.")):
            with self.subTest(failure=failure):
                result, _ = self.process(run=lambda *args: (_ for _ in ()).throw(failure))
                self.assertFalse(result["success"])
                self.assertIsNone(result["output_filename"])

    def test_unsupported_rate_refuses_processing_before_encoding(self):
        with patch("app.normalization._executable", return_value="ffmpeg.exe"), \
             patch("app.normalization.probe_local_media", return_value={**media(), "sample_rate": 1}), \
             patch("app.normalization._run") as run:
            result = normalize_audio(self.settings, self.session)
        self.assertFalse(result["success"])
        run.assert_not_called()
        self.assertEqual(file_hash(self.original), self.original_hash)

    @unittest.skipUnless(os.name == "nt", "Windows native executable policy")
    def test_windows_ffmpeg_script_is_refused(self):
        with patch("app.normalization.shutil.which", return_value="ffmpeg.cmd"), \
             patch("app.normalization._run") as run:
            result = normalize_audio(self.settings, self.session)
        self.assertIn("native .exe", result["error"])
        run.assert_not_called()

    def test_incomplete_session_metadata_fails_safely(self):
        with patch("app.normalization._executable", return_value="ffmpeg.exe"):
            for override in ({"audio_probe": None}, {"uploaded_files": None}, {"original_audio_filename": None}):
                with self.subTest(override=override):
                    result = normalize_audio(self.settings, {**self.session, **override})
                    self.assertFalse(result["success"])
                    self.assertIsInstance(result["error"], str)
        self.assertEqual(file_hash(self.original), self.original_hash)

    def test_storage_scan_failure_keeps_health_reachable(self):
        with patch("pathlib.Path.iterdir", side_effect=PermissionError("private path")):
            with TestClient(create_app(self.settings)) as client:
                self.assertEqual(client.get("/health").status_code, 200)

    def test_route_busy_status_download_and_restart(self):
        app = create_app(self.settings)
        with TestClient(app) as client:
            app.state.processing_lock.acquire()
            try:
                self.assertEqual(client.post(f'/api/lectures/{self.session["lecture_id"]}/normalize').status_code, 409)
                self.assertEqual(client.get(f'/api/lectures/{self.session["lecture_id"]}').status_code, 200)
            finally:
                app.state.processing_lock.release()
            self.assertEqual(client.post('/api/lectures/invalid/normalize').status_code, 404)
            with patch("app.normalization._executable", return_value="ffmpeg.exe"), \
                 patch("app.normalization.probe_local_media", side_effect=[media(), media("aac")]), \
                 patch("app.normalization._run", side_effect=self.fake_run):
                response = client.post(f'/api/lectures/{self.session["lecture_id"]}/normalize')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["processing_status"], "processed")
            download = client.get(f'/api/lectures/{self.session["lecture_id"]}/processed-audio')
            self.assertEqual(download.content, b"derived audio")
            self.assertEqual(download.headers["content-type"], "audio/mp4")
        save_processing(self.settings, read_session(self.settings, self.session["lecture_id"]),
                        {"status": "running", "success": False, "error": None})
        with TestClient(create_app(self.settings)) as client:
            status = client.get(f'/api/lectures/{self.session["lecture_id"]}').json()
            self.assertEqual(status["audio_processing"]["status"], "interrupted")
            self.assertEqual(client.get(f'/api/lectures/{self.session["lecture_id"]}/processed-audio').status_code, 404)

    def test_low_level_subprocess_args_and_private_diagnostics(self):
        from app.normalization import _run
        self.root.mkdir(exist_ok=True)
        def run(args, **kwargs):
            self.assertIsInstance(args, list)
            self.assertFalse(kwargs["shell"])
            self.assertEqual(kwargs["timeout"], 120)
            kwargs["stderr"].write(b"C:/private/path.wav\n" + levels().encode())
            return __import__("types").SimpleNamespace(returncode=0)
        with patch("app.normalization.subprocess.run", side_effect=run):
            parsed = parse_loudness(_run(["ffmpeg.exe", "-version"], self.root, "test", 120))
        self.assertEqual(parsed["true_peak_dbtp"], -30)
        self.assertIn("private", (self.root / "test.stderr.txt").read_text())


@unittest.skipUnless(FFMPEG and FFPROBE, "set RECORA_TEST_FFMPEG/RECORA_TEST_FFPROBE or install tools on PATH")
class RealAudioTests(unittest.TestCase):
    def test_aac_and_mp3_source_timelines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "tone.wav"
            source.write_bytes(fixture(0.025, rate=44100))
            settings = Settings(data_root=root / "data", ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE)
            for codec, suffix, mime in (("aac", ".m4a", "audio/mp4"), ("libmp3lame", ".mp3", "audio/mpeg")):
                with self.subTest(codec=codec):
                    encoded = root / ("source" + suffix)
                    subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-i", str(source), "-c:a", codec,
                                    "-b:a", "128000", str(encoded)], shell=False, capture_output=True, timeout=30, check=True)
                    original_bytes = encoded.read_bytes()
                    writer = SessionWriter(settings)
                    writer.begin_file("audio", encoded.name, mime)
                    writer.write_file(original_bytes)
                    writer.end_file()
                    session = writer.commit("Compressed fixture", "2026-09-28")
                    session = save_probe(settings, session, probe_audio(settings, session))
                    result = normalize_audio(settings, session)
                    self.assertTrue(result["success"], result)
                    self.assertEqual((writer.path / "original/audio" / encoded.name).read_bytes(), original_bytes)
                    self.assertLessEqual(result["duration_integrity"]["delta_seconds"], result["duration_integrity"]["tolerance_seconds"])

    def test_quiet_loud_silent_stereo_and_invalid_media(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_root=Path(directory) / "data", ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE)
            for amplitude, channels in ((0.01, 1), (0.7, 1), (0, 1), (0.02, 2)):
                with self.subTest(amplitude=amplitude, channels=channels):
                    original_bytes = fixture(amplitude, channels)
                    writer = SessionWriter(settings)
                    writer.begin_file("audio", "tone.wav", "audio/wav")
                    writer.write_file(original_bytes)
                    writer.end_file()
                    session = writer.commit("Fixture", "2026-09-28")
                    session = save_probe(settings, session, probe_audio(settings, session))
                    result = normalize_audio(settings, session)
                    self.assertTrue(result["success"], result)
                    output = writer.path / result["output_filename"]
                    self.assertTrue(output.is_file())
                    self.assertEqual((writer.path / "original/audio/tone.wav").read_bytes(), original_bytes)
                    self.assertEqual(file_hash(writer.path / "original/audio/tone.wav"), hashlib.sha256(original_bytes).hexdigest())
                    self.assertLessEqual(result["duration_integrity"]["delta_seconds"], result["duration_integrity"]["tolerance_seconds"])
                    if amplitude == 0.01:
                        self.assertGreater(result["parameters"]["gain_filter"]["gain_db"], 0)
                    elif amplitude == 0.7:
                        self.assertEqual(result["parameters"]["gain_filter"]["gain_db"], 0)
                        self.assertEqual(result["status"], "not_needed")
                        self.assertEqual(output.read_bytes(), original_bytes)
                    elif amplitude == 0:
                        self.assertEqual(result["parameters"]["gain_filter"]["gain_db"], 0)
                        self.assertEqual(output.read_bytes(), original_bytes)
                    decoded = subprocess.run([FFMPEG, "-v", "error", "-i", str(output), "-f", "s16le", "-c:a", "pcm_s16le", "-"],
                                             shell=False, capture_output=True, timeout=30, check=True).stdout
                    samples = array.array("h")
                    samples.frombytes(decoded)
                    if __import__("sys").byteorder != "little":
                        samples.byteswap()
                    # Compare quiet intervals away from lossy codec transition
                    # ringing. All positions remain on the original 8s timeline.
                    for left, right in ((0.1, 0.4), (2.7, 3.3), (6.0, 7.5)):
                        segment = samples[round(left * 16000 * channels):round(right * 16000 * channels)]
                        self.assertTrue(segment)
                        self.assertLessEqual(max(abs(value) for value in segment), 4)
                    self.assertLessEqual(abs(len(samples) / channels / 16000 - 8.0), result["duration_integrity"]["tolerance_seconds"])
            writer = SessionWriter(settings)
            writer.begin_file("audio", "invalid.wav", "audio/wav")
            writer.write_file(b"not media")
            writer.end_file()
            session = writer.commit("Invalid", "2026-09-28")
            session = save_probe(settings, session, probe_audio(settings, session))
            result = normalize_audio(settings, session)
            self.assertFalse(result["success"])
            self.assertEqual((writer.path / "original/audio/invalid.wav").read_bytes(), b"not media")


if __name__ == "__main__":
    unittest.main()
