"""Read-only technical probing and quiet analysis; no audio transforms."""

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import re
import tempfile
from uuid import uuid4

from app.config import Settings
from app.demo_media import run_media
from app.storage import LECTURE_ID, UploadError, safe_path

PROBE_TIMEOUT_SECONDS = 30
ENTRIES = (
    "format=format_name,duration,size,bit_rate,start_time:format_tags=creation_time:"
    "stream=index,codec_type,codec_name,sample_rate,channels,channel_layout,bit_rate,"
    "duration,duration_ts,time_base,start_time:stream_tags=creation_time"
)


def probe_local_media(settings: Settings, path: Path) -> dict:
    """Probe an already validated Recora path, including derived audio."""
    if not path.resolve().is_relative_to(settings.data_root.resolve()):
        raise ValueError("Audio probe path must remain in Recora storage.")
    executable = shutil.which(settings.ffprobe_path)
    if not executable:
        raise ValueError("ffprobe was not found. Check its installation or configured path.")
    if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
        raise ValueError("ffprobe must be a native .exe executable.")
    completed = run_media(
        [executable, "-v", "error", "-protocol_whitelist", "file",
         "-format_whitelist", "mov,mp3,wav,aac", "-enable_drefs", "0",
         "-use_absolute_path", "0", "-show_entries", ENTRIES, "-of", "json", "-i", str(path)],
        shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=PROBE_TIMEOUT_SECONDS,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if completed.returncode != 0:
        raise ValueError("ffprobe could not read the audio file.")
    return parse_probe(completed.stdout)


def number(value, *, integer=False, minimum=0):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        result = float(value)
        if not math.isfinite(result) or result < minimum or result > 2**53:
            return None
        if integer:
            return int(result) if result.is_integer() else None
        return result
    except (ValueError, OverflowError):
        return None


def text(value):
    if not isinstance(value, str) or not value or len(value) > 200:
        return None
    return value if all(ord(char) >= 32 and ord(char) != 127 for char in value) else None


def creation_time(section):
    tags = section.get("tags")
    return text(tags.get("creation_time")) if isinstance(tags, dict) else None


def parse_probe(payload: str) -> dict:
    """Whitelist fields; missing optional values remain null, never fabricated."""
    if len(payload) > 1024 * 1024:
        raise ValueError("ffprobe returned excessive metadata.")
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise ValueError("ffprobe returned invalid JSON.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("streams"), list):
        raise ValueError("ffprobe returned invalid stream metadata.")
    streams = data["streams"]
    if any(not isinstance(stream, dict) for stream in streams):
        raise ValueError("ffprobe returned invalid stream metadata.")
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"
                  and text(stream.get("codec_name")) not in {None, "unknown"}), None)
    if audio is None:
        raise ValueError("No recognized audio stream was found.")
    format_info = data.get("format", {})
    if not isinstance(format_info, dict):
        raise ValueError("ffprobe returned invalid format metadata.")
    warnings = []
    container_duration = number(format_info.get("duration"), minimum=0.000001)
    stream_duration = number(audio.get("duration"), minimum=0.000001)
    ticks = number(audio.get("duration_ts"), integer=True, minimum=1)
    time_base = text(audio.get("time_base"))
    tick_duration = None
    if ticks and time_base:
        pieces = time_base.split("/")
        if len(pieces) == 2:
            numerator = number(pieces[0], integer=True, minimum=1)
            denominator = number(pieces[1], integer=True, minimum=1)
            if numerator and denominator:
                tick_duration = number(ticks * numerator / denominator, minimum=0.000001)
    # Container duration is useful context, but the selected audio stream defines
    # the audio timeline. Do not use video duration or shift by wall-clock tags.
    duration = stream_duration or tick_duration or container_duration
    source = "stream" if stream_duration else "stream_time_base" if tick_duration else "container" if container_duration else None
    estimates = [value for value in (container_duration, stream_duration, tick_duration) if value]
    if duration and any(abs(value - duration) > max(1.0, duration * 0.01) for value in estimates):
        warnings.append("Duration estimates disagree; verify before future processing.")
    if duration is None:
        warnings.append("No usable positive duration is available.")
    elif len(estimates) < 2:
        warnings.append("Duration has no independent metadata cross-check.")
    human = None
    if duration is not None:
        centiseconds = round(duration * 100)
        hours, remainder = divmod(centiseconds, 360000)
        minutes, remainder = divmod(remainder, 6000)
        seconds, fraction = divmod(remainder, 100)
        human = f"{hours:02}:{minutes:02}:{seconds:02}.{fraction:02}"
    return {
        "container_format": text(format_info.get("format_name")),
        "duration_seconds": duration, "duration_human": human,
        "duration_source": source, "container_duration_seconds": container_duration,
        "stream_duration_seconds": stream_duration, "time_base_duration_seconds": tick_duration,
        "size_bytes": number(format_info.get("size"), integer=True),
        "audio_codec": text(audio.get("codec_name")),
        "sample_rate": number(audio.get("sample_rate"), integer=True, minimum=1),
        "channels": number(audio.get("channels"), integer=True, minimum=1),
        "channel_layout": text(audio.get("channel_layout")),
        "bitrate": number(audio.get("bit_rate"), integer=True, minimum=1),
        "container_bitrate": number(format_info.get("bit_rate"), integer=True, minimum=1),
        "stream_count": len(streams), "selected_audio_stream_index": number(audio.get("index"), integer=True),
        "container_start_seconds": number(format_info.get("start_time"), minimum=-2**53),
        "stream_start_seconds": number(audio.get("start_time"), minimum=-2**53),
        "time_base": time_base,
        "creation_time": {"container": creation_time(format_info), "audio_stream": creation_time(audio),
                          "trusted": False},
        "warnings": warnings,
    }


def probe_audio(settings: Settings, session: dict) -> dict:
    lecture_id = session["lecture_id"]
    if not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    filename = session["original_audio_filename"]
    result = {"status": "failed", "success": False,
              "probed_at": datetime.now(timezone.utc).isoformat(),
              "original_filename": filename, "media_metadata": None, "error": None}
    diagnostics = ""
    try:
        path = safe_path(settings.data_root, "lectures", lecture_id, "original", "audio", filename)
        before = path.stat()
        executable = shutil.which(settings.ffprobe_path)
        if not executable:
            raise ValueError("ffprobe was not found. Check its installation or configured path.")
        if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
            raise ValueError("ffprobe must be a native .exe executable.")
        completed = run_media(
            [executable, "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "mov,mp3,wav,aac", "-enable_drefs", "0",
             "-use_absolute_path", "0", "-show_entries", ENTRIES, "-of", "json", "-i", str(path)],
            shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=PROBE_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        diagnostics = completed.stderr
        if completed.returncode != 0:
            raise ValueError("ffprobe could not read the audio file.")
        media = parse_probe(completed.stdout)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("Original audio changed during probing. Inspect local storage.")
        if media["size_bytes"] is not None and media["size_bytes"] != before.st_size:
            media["warnings"].append("Media-reported size differs from the stored original size.")
        result.update(status="success", success=True, media_metadata=media)
    except subprocess.TimeoutExpired as exc:
        diagnostics = exc.stderr or ""
        result["error"] = "Audio probe timed out after 30 seconds. Original retained."
    except ValueError as exc:
        result["error"] = str(exc)
    except (OSError, UploadError):
        result["error"] = "Audio probe could not access the local file or executable. Original retained."
    # Private, bounded diagnostics are never included in the API or rendered UI.
    if diagnostics:
        if isinstance(diagnostics, bytes):
            diagnostics = diagnostics.decode("utf-8", errors="replace")
        try:
            diagnostic_path = safe_path(settings.data_root, "lectures", lecture_id, "probe.stderr.txt")
            with diagnostic_path.open("x", encoding="utf-8") as stream:
                stream.write(diagnostics[:4096])
        except (OSError, UploadError):
            pass  # Diagnostics must not turn a readable probe into a failed upload.
    return result


def parse_quiet_regions(lines, duration: float, minimum: float, tolerance: float = 0.05) -> list[dict]:
    """Read the complete detection log, including leading/trailing quiet regions."""
    regions = []
    pending = None
    previous_end = 0.0
    event = re.compile(r"\[(?:Parsed_)?silencedetect(?:_\d+)? @ [^\]]+\]\s+silence_(start|end):\s*(\S+)")
    for line in lines:
        match = event.search(line)
        if not match:
            continue
        value = number(match[2], minimum=-tolerance)
        if value is None or value > duration + tolerance:
            raise ValueError("Quiet detection returned invalid timeline timestamps.")
        value = min(duration, max(0.0, value))
        if match[1] == "start":
            if pending is not None or value < previous_end:
                raise ValueError("Quiet detection returned unordered intervals.")
            pending = value
        else:
            if pending is None or value <= pending:
                raise ValueError("Quiet detection returned an unmatched interval.")
            if value - pending + 1e-5 >= minimum:
                regions.append({"start_seconds": pending, "end_seconds": value})
            pending, previous_end = None, value
        if len(regions) > 100000:
            raise ValueError("Quiet detection returned too many intervals.")
    # This is only called after successful full decoding, so an open final
    # silence extends to the probed source end, never an arbitrary log cutoff.
    if pending is not None and duration - pending + 1e-5 >= minimum:
        regions.append({"start_seconds": pending, "end_seconds": duration})
    return regions


def detect_quiet_regions(settings: Settings, path: Path, media: dict, run_path: Path) -> list[dict]:
    # Reuse existing restricted inputs and native executable validation. Unlike
    # loudness analysis, every detection event matters: never parse a log tail.
    from app.normalization import _executable, _input_args

    duration = media["duration_seconds"]
    timeout = min(21600, max(120, math.ceil(duration * 2 + 60)))
    args = [_executable(settings.ffmpeg_path), "-hide_banner", "-nostdin", "-nostats", "-v", "info", "-xerror"]
    args += _input_args(path, media)
    # Rebase timestamps only on the discarded analysis stream. This retains
    # timestamp spacing and samples, including silence and nonzero input starts.
    args += ["-af", f"asetpts=PTS-STARTPTS,silencedetect=noise={settings.quiet_threshold_db:g}dB:"
             f"duration={settings.minimum_quiet_seconds:g}:mono=0", "-f", "null", "-"]
    with tempfile.TemporaryFile(dir=run_path) as diagnostics:
        try:
            completed = run_media(
                args, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=diagnostics, timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if completed.returncode != 0:
                raise ValueError("FFmpeg quiet detection failed. Audio retained.")
            diagnostics.seek(0)
            return parse_quiet_regions(
                (line.decode("utf-8", errors="replace") for line in diagnostics), duration,
                settings.minimum_quiet_seconds, max(0.05, 2048 / media["sample_rate"]))
        finally:
            diagnostics.seek(0, 2)
            diagnostics.seek(max(0, diagnostics.tell() - 4096))
            safe_path(run_path, "quiet.stderr.txt").write_text(
                diagnostics.read().decode("utf-8", errors="replace"), encoding="utf-8")


def analyze_segmentation(settings: Settings, session: dict) -> dict:
    """Analyze the verified Step 2.2 source, saving metadata in a new run."""
    from app.normalization import file_hash
    from app.segmentation import plan_boundaries

    lecture_id = session["lecture_id"]
    if not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    run_id = uuid4().hex
    result = {"status": "failed", "success": False, "run_id": run_id,
              "created_at": datetime.now(timezone.utc).isoformat(), "completed_at": None,
              "source": None, "detection": {"method": "ffmpeg_silencedetect",
                  "quiet_threshold_db": settings.quiet_threshold_db,
                  "minimum_quiet_seconds": settings.minimum_quiet_seconds,
                  "channels": "combined", "timestamps": "PTS-STARTPTS"},
              "quiet_regions": [], "plan": None, "plan_filename": None, "error": None}
    run_path = None
    try:
        processing = session.get("audio_processing")
        if (not isinstance(processing, dict) or not processing.get("success")
                or processing.get("status") not in {"success", "not_needed"}):
            raise ValueError("Run the optional normalization check successfully before planning segments.")
        source_run = processing.get("run_id")
        if not isinstance(source_run, str) or not LECTURE_ID.fullmatch(source_run):
            raise ValueError("Verified processing source metadata is unavailable.")
        original = safe_path(settings.data_root, "lectures", lecture_id, "original", "audio",
                             session["original_audio_filename"])
        expected_original_hash = session["uploaded_files"]["audio"]["sha256"]
        if file_hash(original) != expected_original_hash:
            raise ValueError("Original integrity check failed. Planning refused.")
        source_kind = processing.get("output_source")
        if source_kind == "original" and processing["status"] == "not_needed":
            path = original
            filename = f"original/audio/{session['original_audio_filename']}"
        elif source_kind == "derived" and processing["status"] == "success":
            path = safe_path(settings.data_root, "lectures", lecture_id, "processed", source_run, "normalized.m4a")
            filename = f"processed/{source_run}/normalized.m4a"
        else:
            raise ValueError("Verified processing source is invalid.")
        expected_hash = processing.get("output_sha256")
        if file_hash(path) != expected_hash:
            raise ValueError("Analysis source integrity check failed. Planning refused.")
        media = probe_local_media(settings, path)
        duration, rate = media["duration_seconds"], media["sample_rate"]
        if (duration is None or rate is None or media["selected_audio_stream_index"] is None
                or any("disagree" in warning for warning in media["warnings"])):
            raise ValueError("Analysis requires a verified duration, sample rate, and audio stream.")
        recorded_duration = number(processing.get("output_duration_seconds"), minimum=0.000001)
        if recorded_duration is None or abs(duration - recorded_duration) > 1e-6:
            raise ValueError("Analysis source duration differs from its processing record.")
        result["source"] = {"kind": source_kind, "processing_run_id": source_run,
                            "filename": filename, "sha256": expected_hash, "duration_seconds": duration,
                            "selected_audio_stream_index": media["selected_audio_stream_index"]}
        safe_path(settings.data_root, "lectures", lecture_id, "generated").mkdir(exist_ok=True)
        run_path = safe_path(settings.data_root, "lectures", lecture_id, "generated", run_id)
        run_path.mkdir(exist_ok=False)
        regions = detect_quiet_regions(settings, path, media, run_path)
        plan = plan_boundaries(duration, regions, settings)
        if file_hash(path) != expected_hash or file_hash(original) != expected_original_hash:
            raise ValueError("Audio changed during quiet analysis. Plan was not accepted.")
        result.update(status="success", success=True, quiet_regions=regions, plan=plan,
                      plan_filename=f"generated/{run_id}/segmentation.json")
    except subprocess.TimeoutExpired:
        result["error"] = "Quiet analysis timed out. Audio retained."
    except ValueError as exc:
        result["error"] = str(exc)
    except (OSError, UploadError, KeyError, TypeError):
        result["error"] = "Quiet analysis could not safely access verified audio metadata, storage, or tools. Audio retained."
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    if run_path is not None:
        pending = safe_path(run_path, "segmentation.pending.json")
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        pending.rename(safe_path(run_path, "segmentation.json"))
    return result
