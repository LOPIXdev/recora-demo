"""Verified part exports from an existing plan; immutable sources and run outputs."""

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

from app.audio import probe_local_media
from app.config import Settings
from app.normalization import AAC_RATES, _executable, _input_args, _run, file_hash
from app.segmentation import export_ranges
from app.storage import LECTURE_ID, UploadError, safe_path

POLICY = "aac_m4a_sample_trim_v1"


def human_time(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    whole, fraction = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{whole:02}.{fraction:03}"


def read_export(settings: Settings, lecture_id: str, run_id: str) -> dict:
    if not LECTURE_ID.fullmatch(lecture_id) or not LECTURE_ID.fullmatch(run_id):
        raise UploadError(404, "Audio export not found.")
    path = safe_path(settings.data_root, "lectures", lecture_id, "generated", run_id, "segmentation.json")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise UploadError(404, "Audio export not found.") from exc
    except (ValueError, OSError) as exc:
        raise UploadError(503, "Audio export metadata is unavailable.") from exc
    if (not isinstance(result, dict) or result.get("run_id") != run_id
            or result.get("lecture_id") != lecture_id or result.get("policy") != POLICY):
        raise UploadError(503, "Audio export metadata is invalid.")
    return result


def part_download(settings: Settings, lecture_id: str, run_id: str, part_index: int) -> tuple[Path, str]:
    result = read_export(settings, lecture_id, run_id)
    if result.get("status") != "success" or result.get("success") is not True:
        raise UploadError(404, "No completed audio export is available.")
    parts = result.get("parts")
    if not isinstance(parts, list) or not 1 <= part_index <= len(parts):
        raise UploadError(404, "Audio part not found.")
    part = parts[part_index - 1]
    if not isinstance(part, dict) or part.get("success") is not True or part.get("part_index") != part_index:
        raise UploadError(404, "No verified audio part is available.")
    filename = part.get("filename")
    if filename not in {f"part_{part_index:02}.m4a", f"part_{part_index:02}.mp3"}:
        raise UploadError(503, "Audio part metadata is invalid.")
    path = safe_path(settings.data_root, "lectures", lecture_id, "generated", run_id, "audio_parts", filename)
    try:
        if path.stat().st_size != part.get("size_bytes") or file_hash(path) != part.get("sha256"):
            raise UploadError(503, "Audio part integrity check failed. Download refused.")
    except OSError as exc:
        raise UploadError(404, "Audio part is unavailable.") from exc
    return path, "audio/mp4" if filename.endswith(".m4a") else "audio/mpeg"


def _source(settings: Settings, session: dict) -> tuple[Path, Path, dict, dict, dict]:
    lecture_id = session["lecture_id"]
    analysis, processing = session.get("audio_segmentation"), session.get("audio_processing")
    if (not isinstance(analysis, dict) or analysis.get("success") is not True
            or analysis.get("status") != "success" or not isinstance(processing, dict)
            or processing.get("success") is not True):
        raise ValueError("A successful current segmentation plan and processed source are required.")
    plan_run, source_run = analysis.get("run_id"), processing.get("run_id")
    if any(not isinstance(value, str) or not LECTURE_ID.fullmatch(value) for value in (plan_run, source_run)):
        raise ValueError("Plan/source run identifiers are invalid.")
    source = analysis.get("source")
    if (not isinstance(source, dict) or source.get("processing_run_id") != source_run
            or source.get("sha256") != processing.get("output_sha256")
            or source.get("duration_seconds") != processing.get("output_duration_seconds")):
        raise ValueError("The segmentation plan belongs to an earlier or different source. Plan again.")
    plan_path = safe_path(settings.data_root, "lectures", lecture_id, "generated", plan_run, "segmentation.json")
    saved = json.loads(plan_path.read_text(encoding="utf-8"))
    if saved != analysis:
        raise ValueError("Saved segmentation metadata differs from lecture status. Export refused.")
    original = safe_path(settings.data_root, "lectures", lecture_id, "original", "audio",
                         session["original_audio_filename"])
    if file_hash(original) != session["uploaded_files"]["audio"]["sha256"]:
        raise ValueError("Original integrity check failed. Export refused.")
    if processing.get("output_source") == "original" and processing.get("status") == "not_needed":
        path = original
        filename = f"original/audio/{session['original_audio_filename']}"
    elif processing.get("output_source") == "derived" and processing.get("status") == "success":
        path = safe_path(settings.data_root, "lectures", lecture_id, "processed", source_run, "normalized.m4a")
        filename = f"processed/{source_run}/normalized.m4a"
    else:
        raise ValueError("The verified processed source is invalid.")
    if source.get("filename") != filename or source.get("kind") != processing.get("output_source"):
        raise ValueError("The plan source does not match verified processed audio.")
    if file_hash(path) != source["sha256"]:
        raise ValueError("Processed source integrity check failed. Export refused.")
    media = probe_local_media(settings, path)
    if (media["duration_seconds"] != source["duration_seconds"]
            or media["selected_audio_stream_index"] != source.get("selected_audio_stream_index")
            or media["sample_rate"] is None or not 7350 <= media["sample_rate"] <= 192000
            or media["channels"] not in {1, 2}
            or any("disagree" in warning for warning in media["warnings"])):
        raise ValueError("Processed source timeline/format could not be verified.")
    return original, path, source, media, analysis


def export_audio_parts(settings: Settings, session: dict) -> dict:
    lecture_id = session["lecture_id"]
    if not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    run_id = uuid4().hex
    result = {"schema_version": 1, "lecture_id": lecture_id, "run_id": run_id, "policy": POLICY,
              "status": "failed", "success": False, "created_at": datetime.now(timezone.utc).isoformat(),
              "completed_at": None, "plan_run_id": None, "source": None, "plan": None,
              "overlap_seconds": settings.overlap_seconds, "overlap_convention": "extend_nominal_end_only",
              "parts": [], "total_duration_seconds": None, "part_count": 0,
              "coverage_verified": False, "original_integrity_verified": False,
              "source_integrity_verified": False, "silence_removed": False, "error": None}
    run_path = None
    active_part = None
    try:
        original, path, source, media, analysis = _source(settings, session)
        ranges = export_ranges(analysis["plan"], settings.overlap_seconds)
        if analysis["plan"]["timeline_end_seconds"] != source["duration_seconds"]:
            raise ValueError("Plan endpoint differs from the verified source duration.")
        # Reuse a completed identical export after checking the actual files.
        previous = session.get("audio_exports")
        if (isinstance(previous, dict) and previous.get("success") is True
                and previous.get("plan_run_id") == analysis["run_id"] and previous.get("source") == source
                and previous.get("policy") == POLICY and previous.get("overlap_seconds") == settings.overlap_seconds):
            try:
                if read_export(settings, lecture_id, previous["run_id"]) == previous:
                    for part in previous["parts"]:
                        part_download(settings, lecture_id, previous["run_id"], part["part_index"])
                    if (file_hash(path) != source["sha256"]
                            or file_hash(original) != session["uploaded_files"]["audio"]["sha256"]):
                        raise ValueError("Audio changed during export verification. Export refused.")
                    return previous
            except (UploadError, OSError, KeyError, TypeError):
                pass  # Missing/corrupt derivatives get a new owned run, never an overwrite.
        executable = _executable(settings.ffmpeg_path)
        rate, channels = media["sample_rate"], media["channels"]
        output_rate = rate if rate in AAC_RATES else 48000
        bitrate = 128000 if channels == 1 else 192000
        timeout = min(21600, max(120, math.ceil(source["duration_seconds"] * 2 + 60)))
        # A complete one-part AAC/M4A or MP3 source needs no cut or new encoding.
        copy_suffix = None
        if len(ranges) == 1 and media.get("stream_count") == 1:
            if media["audio_codec"] == "aac" and Path(source["filename"]).suffix.lower() == ".m4a":
                copy_suffix = ".m4a"
            elif media["audio_codec"] == "mp3" and Path(source["filename"]).suffix.lower() == ".mp3":
                copy_suffix = ".mp3"
        result.update(plan_run_id=analysis["run_id"], source=source, plan=analysis["plan"],
                      total_duration_seconds=source["duration_seconds"], part_count=len(ranges))
        safe_path(settings.data_root, "lectures", lecture_id, "generated").mkdir(exist_ok=True)
        candidate = safe_path(settings.data_root, "lectures", lecture_id, "generated", run_id)
        candidate.mkdir(exist_ok=False)
        run_path = candidate  # Ownership begins only after exclusive creation.
        parts_path = safe_path(run_path, "audio_parts")
        parts_path.mkdir()
        base = [executable, "-hide_banner", "-nostdin", "-nostats", "-v", "error", "-xerror", "-n"]
        for interval in ranges:
            index = interval["part_index"]
            filename = f"part_{index:02}{copy_suffix or '.m4a'}"
            part = {**interval, "filename": filename, "source_processed_file": source["filename"],
                    "global_start_human": human_time(interval["global_start_seconds"]),
                    "global_end_human": human_time(interval["global_end_seconds"]),
                    "requested_duration_seconds": interval["global_end_seconds"] - interval["global_start_seconds"],
                    "duration_seconds": None, "status": "pending", "success": False, "error": None,
                    "size_bytes": 0, "sha256": None, "reencoded": copy_suffix is None,
                    "method": "byte_copy" if copy_suffix else "decode_sample_trim_aac",
                    "verification": None}
            result["parts"].append(part)
        for part in result["parts"]:
            active_part = part
            index = part["part_index"]
            pending = safe_path(parts_path, f"part_{index:02}.pending{copy_suffix or '.m4a'}")
            final = safe_path(parts_path, part["filename"])
            if copy_suffix:
                with path.open("rb") as input_stream, pending.open("xb") as output_stream:
                    shutil.copyfileobj(input_stream, output_stream, length=1024 * 1024)
            else:
                start_sample = round(part["global_start_seconds"] * rate)
                end_sample = round(part["global_end_seconds"] * rate)
                if end_sample <= start_sample:
                    raise ValueError("Planned part has no samples at the source sample rate.")
                part["source_start_sample"], part["source_end_sample"] = start_sample, end_sample
                # Each cut uses the same verified source, never a previous part.
                # Sample counters avoid packet seeks and nonzero container PTS.
                _run(base + _input_args(path, media) + ["-map_metadata", "-1", "-map_chapters", "-1",
                     "-af", f"atrim=start_sample={start_sample}:end_sample={end_sample},asetpts=PTS-STARTPTS",
                     "-ar", str(output_rate), "-c:a", "aac", "-profile:a", "aac_low", "-b:a", str(bitrate),
                     "-movflags", "+faststart", "-f", "ipod", str(pending)], run_path, f"part_{index:02}_encode", timeout)
            output = probe_local_media(settings, pending)
            actual = output["duration_seconds"]
            tolerance = 0.0 if copy_suffix else max(0.05, 2048 / min(rate, output_rate))
            delta = abs(actual - part["requested_duration_seconds"]) if actual is not None else None
            size = pending.stat().st_size
            if (not size or actual is None or actual <= 0 or delta > tolerance
                    or output["channels"] != channels or (not copy_suffix and (
                        output["audio_codec"] != "aac" or output["sample_rate"] != output_rate
                        or output["stream_start_seconds"] is None or abs(output["stream_start_seconds"]) > tolerance))):
                raise ValueError(f"Part {index} failed its size, format, or duration/start integrity check.")
            _run(base + _input_args(pending, output) + ["-f", "null", "-"], run_path, f"part_{index:02}_decode", timeout)
            digest = file_hash(pending)
            if copy_suffix and digest != source["sha256"]:
                raise ValueError("Full-length part differs from its verified source.")
            pending.rename(final)
            part.update(status="success", success=True, size_bytes=size, sha256=digest, duration_seconds=actual,
                        verification={"passed": True, "duration_delta_seconds": delta,
                                      "tolerance_seconds": tolerance, "full_decode_passed": True,
                                      "codec": output["audio_codec"], "sample_rate": output["sample_rate"],
                                      "channels": channels, "bitrate": None if copy_suffix else bitrate,
                                      "sample_rounding_max_seconds": 0.0 if copy_suffix else 0.5 / rate})
        if (file_hash(path) != source["sha256"]
                or file_hash(original) != session["uploaded_files"]["audio"]["sha256"]):
            raise ValueError("Audio changed during export. Parts were not accepted.")
        result.update(status="success", success=True, coverage_verified=True,
                      original_integrity_verified=True, source_integrity_verified=True)
    except subprocess.TimeoutExpired:
        result["error"] = "Audio part export timed out. Source audio retained."
    except ValueError as exc:
        result["error"] = str(exc)
    except (OSError, UploadError, KeyError, TypeError):
        result["error"] = "Audio part export could not safely access verified metadata, storage, or tools. Source retained."
    if result["error"] and active_part is not None and not active_part["success"]:
        active_part.update(status="failed", error=result["error"])
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    if run_path is not None:
        pending = safe_path(run_path, "segmentation.pending.json")
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        pending.rename(safe_path(run_path, "segmentation.json"))
    return result
