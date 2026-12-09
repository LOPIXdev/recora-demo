"""Opt-in EBU loudness measurement and bounded constant gain; no timeline edits."""

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from uuid import uuid4

from app.audio import probe_local_media
from app.config import Settings
from app.demo_media import run_media
from app.storage import LECTURE_ID, UploadError, safe_path

TARGET_LUFS = -26.0
LOW_LEVEL_THRESHOLD_LUFS = -30.0
PEAK_CEILING_DBTP = -3.0
MAX_BOOST_DB = 3.0
MIN_USEFUL_BOOST_DB = 0.5
MEASUREMENT_FILTER = "loudnorm=I=-26:TP=-3:LRA=50:print_format=json"
AAC_RATES = {7350, 8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 64000, 88200, 96000}
METHOD = "ebu_r128_low_level_boost_v2"


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def parse_loudness(log: str) -> dict:
    # FFmpeg surrounds the final JSON with logs; ignore all uncontrolled text.
    matches = list(re.finditer(r'\{[^{}]{0,8192}\}', log))
    for match in reversed(matches):
        try:
            values = json.loads(match.group())
        except ValueError:
            continue
        if "input_i" not in values or "input_tp" not in values:
            continue
        result = {}
        for source, target in (("input_i", "integrated_lufs"), ("input_tp", "true_peak_dbtp"),
                               ("input_lra", "loudness_range_lu"), ("input_thresh", "threshold_lufs")):
            value = values.get(source)
            if value == "-inf" and source in {"input_i", "input_tp", "input_thresh"}:
                result[target] = None
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                raise ValueError("FFmpeg returned invalid level measurements.")
            try:
                value = float(value)
            except (ValueError, OverflowError) as exc:
                raise ValueError("FFmpeg returned invalid level measurements.") from exc
            if not math.isfinite(value) or not -120 <= value <= 100 or (source == "input_lra" and value < 0):
                raise ValueError("FFmpeg returned invalid level measurements.")
            result[target] = value
        if result["integrated_lufs"] is not None and result["true_peak_dbtp"] is None:
            raise ValueError("FFmpeg returned inconsistent level measurements.")
        return result
    raise ValueError("FFmpeg did not return usable level measurements.")


def choose_gain(levels: dict) -> tuple[float, list[str]]:
    loudness, peak = levels["integrated_lufs"], levels["true_peak_dbtp"]
    warnings = []
    if peak is not None and peak >= 0:
        warnings.append("Original has full-scale peaks; clipping may already exist. No extra peak gain is permitted.")
    if loudness is None:
        warnings.append("Loudness is below the measurement gate; no boost applied.")
        return 0.0, warnings
    if loudness >= LOW_LEVEL_THRESHOLD_LUFS:
        return 0.0, warnings
    desired = TARGET_LUFS - loudness
    headroom = max(0.0, PEAK_CEILING_DBTP - peak) if peak is not None else 0.0
    gain = max(0.0, min(desired, MAX_BOOST_DB, headroom))
    # Round downward: formatting must not increase gain beyond the peak limit.
    gain = math.floor(gain * 1000) / 1000
    if gain < MIN_USEFUL_BOOST_DB:
        warnings.append("Insufficient safe headroom for a useful boost; original left unchanged.")
        return 0.0, warnings
    if desired > gain + 0.01:
        warnings.append("Boost limited by peak headroom or the 3 dB cap; target loudness may remain unmet.")
    if gain > 0:
        warnings.append("Constant gain raises existing background noise along with speech.")
    return gain, warnings


def _executable(configured_path: str) -> str:
    executable = shutil.which(configured_path)
    if not executable:
        raise ValueError("FFmpeg was not found. Check its installation or configured path.")
    if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
        raise ValueError("FFmpeg must be a native .exe executable.")
    return executable


def _input_args(path: Path, media: dict) -> list[str]:
    args = ["-protocol_whitelist", "file", "-format_whitelist", "mov,mp3,wav,aac"]
    if "mov" in (media.get("container_format") or "").split(","):
        args += ["-enable_drefs", "0", "-use_absolute_path", "0"]
    return args + ["-err_detect", "explode", "-i", str(path),
                   "-map", f"0:{media['selected_audio_stream_index']}", "-vn", "-sn", "-dn"]


def _run(args: list[str], run_path: Path, phase: str, timeout: int) -> str:
    # Spool potentially verbose stderr under Recora storage, then retain a small
    # private diagnostic tail. It never becomes session/API/UI text.
    with tempfile.TemporaryFile(dir=run_path) as diagnostics:
        try:
            completed = run_media(
                args, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=diagnostics, timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        finally:
            diagnostics.seek(0, 2)
            diagnostics.seek(max(0, diagnostics.tell() - 65536))
            log = diagnostics.read().decode("utf-8", errors="replace")
            diagnostic_path = safe_path(run_path, f"{phase}.stderr.txt")
            diagnostic_path.write_text(log[-4096:], encoding="utf-8")
    if completed.returncode != 0:
        raise ValueError(f"FFmpeg {phase} failed. Original retained.")
    return log


def normalize_audio(settings: Settings, session: dict) -> dict:
    lecture_id = session["lecture_id"]
    if not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    run_id = uuid4().hex
    result = {"status": "failed", "success": False, "method": METHOD, "run_id": run_id,
              "policy_version": 2, "normalization_applied": False, "output_source": None, "decision": None,
              "created_at": datetime.now(timezone.utc).isoformat(), "completed_at": None,
              "input_duration_seconds": None, "output_duration_seconds": None,
              "output_filename": None, "output_size_bytes": None, "output_sha256": None,
              "parameters": None, "input_levels": None, "output_levels": None,
              "duration_integrity": None, "original_integrity_verified": False,
              "warnings": [], "error": None}
    run_path = None
    original = None
    try:
        probe = session.get("audio_probe")
        if not isinstance(probe, dict) or not probe.get("success"):
            raise ValueError("A successful audio probe is required before normalization.")
        executable = _executable(settings.ffmpeg_path)
        uploads = session.get("uploaded_files")
        audio_record = uploads.get("audio") if isinstance(uploads, dict) else None
        expected_hash = audio_record.get("sha256") if isinstance(audio_record, dict) else None
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise ValueError("Accepted audio integrity metadata is unavailable. Processing refused.")
        if not isinstance(session.get("original_audio_filename"), str):
            raise ValueError("Accepted audio filename metadata is unavailable. Processing refused.")
        original = safe_path(settings.data_root, "lectures", lecture_id, "original", "audio",
                             session["original_audio_filename"])
        if file_hash(original) != expected_hash:
            raise ValueError("Original hash differs from its upload record. Processing refused.")
        media = probe_local_media(settings, original)
        duration = media["duration_seconds"]
        rate, channels, stream_index = media["sample_rate"], media["channels"], media["selected_audio_stream_index"]
        if duration is None or rate is None or not 7350 <= rate <= 192000 or stream_index is None or channels not in {1, 2}:
            raise ValueError("Normalization requires a known duration, a 7350–192000 Hz sample rate, and mono/stereo audio.")
        # Do not base processing on a known contradictory source timeline.
        if any("disagree" in warning for warning in media["warnings"]):
            raise ValueError("Input duration estimates disagree. Verify the recording before processing.")
        result["input_duration_seconds"] = duration
        output_rate = rate if rate in AAC_RATES else 48000
        bitrate = 128000 if channels == 1 else 192000
        timeout = min(21600, max(120, math.ceil(duration * 2 + 60)))
        parent = safe_path(settings.data_root, "lectures", lecture_id, "processed")
        parent.mkdir(exist_ok=True)
        run_path = safe_path(settings.data_root, "lectures", lecture_id, "processed", run_id)
        run_path.mkdir(exist_ok=False)
        pending = safe_path(settings.data_root, "lectures", lecture_id, "processed", run_id, "normalized.pending.m4a")
        final = safe_path(settings.data_root, "lectures", lecture_id, "processed", run_id, "normalized.m4a")
        base = [executable, "-hide_banner", "-nostdin", "-nostats", "-v", "info", "-xerror"]
        input_args = _input_args(original, media)
        measurement = _run(base + input_args + ["-af", MEASUREMENT_FILTER, "-f", "null", "-"],
                           run_path, "input_analysis", timeout)
        levels = parse_loudness(measurement)
        result["input_levels"] = levels
        gain, warnings = choose_gain(levels)
        result["decision"] = ("low_level_safe_boost" if gain > 0 else
                              "below_measurement_gate" if levels["integrated_lufs"] is None else
                              "already_usable_level" if levels["integrated_lufs"] >= LOW_LEVEL_THRESHOLD_LUFS else
                              "insufficient_safe_gain")
        result["warnings"].extend(warnings)
        result["parameters"] = {
            "measurement_filter": {"name": "loudnorm", "I": TARGET_LUFS, "TP": PEAK_CEILING_DBTP,
                                   "LRA": 50, "print_format": "json", "output": "discarded"},
            "gain_filter": {"name": "volume" if gain else None, "gain_db": gain,
                            "precision": "double" if gain else None, "applied": gain > 0},
            "target_lufs": TARGET_LUFS, "peak_ceiling_dbtp": PEAK_CEILING_DBTP, "max_boost_db": MAX_BOOST_DB,
            "low_level_threshold_lufs": LOW_LEVEL_THRESHOLD_LUFS, "min_useful_boost_db": MIN_USEFUL_BOOST_DB,
            "selected_audio_stream_index": stream_index, "codec": "aac" if gain else None,
            "profile": "aac_low" if gain else None, "container": "m4a" if gain else None,
            "bitrate": bitrate if gain else None, "sample_rate": output_rate if gain else rate, "channels": channels,
            "movflags": "+faststart" if gain else None, "map_metadata": -1 if gain else None,
            "map_chapters": -1 if gain else None, "encoding_applied": gain > 0,
            "input_protocols": ["file"], "input_formats": ["mov", "mp3", "wav", "aac"],
            "external_tracks": False, "overwrite": False, "decode_errors": "fail",
            "excluded_stream_types": ["video", "subtitle", "data"] if gain else [], "muxer": "ipod" if gain else None,
            "timeout_seconds_per_pass": timeout, "shell": False,
        }
        if gain == 0:
            if file_hash(original) != expected_hash:
                raise ValueError("Original changed during analysis. Decision was not accepted.")
            result.update(status="not_needed", success=True, output_source="original",
                          output_filename=f"original/audio/{session['original_audio_filename']}",
                          output_sha256=expected_hash, output_size_bytes=original.stat().st_size,
                          output_duration_seconds=duration, output_levels=levels,
                          original_integrity_verified=True,
                          duration_integrity={"passed": True, "delta_seconds": 0.0, "tolerance_seconds": 0.0,
                                              "output_start_seconds": media["stream_start_seconds"],
                                              "verification": "original_bytes_unchanged"})
        else:
            _generate_boosted_copy(settings, result, executable, original, expected_hash, media,
                                   output_rate, bitrate, timeout, run_path, pending, final, base, input_args, gain)
    except subprocess.TimeoutExpired:
        result["error"] = "Audio processing timed out. Original retained."
    except ValueError as exc:
        result["error"] = str(exc)
    except (OSError, UploadError):
        result["error"] = "Audio processing could not safely access local storage or tools. Original retained."
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    if run_path is not None:
        metadata_path = safe_path(settings.data_root, "lectures", lecture_id, "processed", run_id, "processing.json")
        with metadata_path.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
    return result


def _generate_boosted_copy(settings, result, executable, original, expected_hash, media,
                           output_rate, bitrate, timeout, run_path, pending, final, base, input_args, gain):
    duration, rate, channels = media["duration_seconds"], media["sample_rate"], media["channels"]
    if output_rate != rate:
        result["warnings"].append("Source rate resampled to 48000 Hz for AAC compatibility; playback speed unchanged.")
    _run(base + ["-n"] + input_args + ["-map_metadata", "-1", "-map_chapters", "-1",
         "-af", f"volume={gain:.3f}dB:precision=double", "-ar", str(output_rate),
         "-c:a", "aac", "-profile:a", "aac_low", "-b:a", str(bitrate), "-movflags", "+faststart", "-f", "ipod", str(pending)],
         run_path, "encoding", timeout)
    output = probe_local_media(settings, pending)
    output_duration = output["duration_seconds"]
    result["output_duration_seconds"] = output_duration
    result["output_size_bytes"] = pending.stat().st_size
    # Fixed codec-frame allowance, never a percentage of a long lecture.
    tolerance = max(0.05, 2048 / min(rate, output_rate))
    delta = abs(output_duration - duration) if output_duration is not None else None
    start = output["stream_start_seconds"]
    matched = delta is not None and delta <= tolerance and (start is not None and abs(start) <= tolerance)
    result["duration_integrity"] = {"passed": matched, "delta_seconds": delta,
                                    "tolerance_seconds": tolerance, "output_start_seconds": start}
    if not matched:
        result["warnings"].append("Unexpected timing mismatch; processed audio was not accepted.")
        raise ValueError("Processed audio failed the duration/start-time integrity check.")
    if output["audio_codec"] != "aac" or output["channels"] != channels or output["sample_rate"] != output_rate:
        raise ValueError("Processed audio format does not match the requested output.")
    if not result["output_size_bytes"]:
        raise ValueError("Processed audio is empty.")
    verified = parse_loudness(_run(base + _input_args(pending, output) +
                        ["-af", MEASUREMENT_FILTER, "-f", "null", "-"], run_path, "output_analysis", timeout))
    result["output_levels"] = verified
    peak = verified["true_peak_dbtp"]
    if peak is not None and peak > -1.0:
        raise ValueError("Encoded true peak exceeds the safety margin; output was not accepted.")
    if peak is not None and peak > PEAK_CEILING_DBTP + 0.1:
        result["warnings"].append("AAC encoding raised the measured peak above -3 dBTP; it remains below -1 dBTP.")
    if file_hash(original) != expected_hash:
        raise ValueError("Original changed during processing. Output was not accepted.")
    result["original_integrity_verified"] = True
    if final.exists():
        raise ValueError("Processed output already exists. Overwrite refused.")
    result["output_sha256"] = file_hash(pending)
    pending.rename(final)
    result.update(status="success", success=True, normalization_applied=True, output_source="derived",
                  output_filename=f"processed/{result['run_id']}/normalized.m4a")
