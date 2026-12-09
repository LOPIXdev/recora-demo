"""Pure wall-clock to immutable master-audio timing; no media I/O or part mapping."""

from collections import Counter
from datetime import datetime
import math
import re

from app.clock_offset import with_clock_correction


def _parse_time(value: str, aware: bool) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[+-]\d{2}:\d{2})?", value
    ):
        raise ValueError("A complete date and capture/start time are required.")
    suffix = re.search(r"[+-](\d{2}):(\d{2})$", value)
    if suffix and (int(suffix[1]) > 23 or int(suffix[2]) > 59):
        raise ValueError("Invalid timestamp offset.")
    parsed = datetime.fromisoformat(value)
    if (parsed.tzinfo is not None) != aware:
        raise ValueError("Timestamp timezone representation is inconsistent.")
    return parsed


def _display_time(seconds: float) -> str:
    """Signed HH:MM:SS, with recorded fractional precision when needed."""
    micros = round(abs(seconds) * 1_000_000)
    hours, remainder = divmod(micros, 3_600_000_000)
    minutes, remainder = divmod(remainder, 60_000_000)
    whole_seconds, fraction = divmod(remainder, 1_000_000)
    value = f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}"
    if fraction:
        value += f".{fraction:06d}".rstrip("0")
    return ("-" if seconds < 0 else "") + value


def _original_duration(session: dict) -> tuple[float | None, str | None]:
    probe = session.get("audio_probe") or {}
    media = probe.get("media_metadata") or {}
    value = media.get("duration_seconds")
    if probe.get("success") is True and type(value) in (int, float) and math.isfinite(value) and value > 0:
        return value, media.get("duration_source")
    return None, None


def _image_row(image: dict, correction: dict, start: dict, duration: float | None) -> dict:
    row = {"image_id": image["image_id"], "filename": image.get("original_filename") or image["filename"],
           "raw_capture_time": correction.get("raw_capture_time"),
           "adjusted_capture_time": correction.get("adjusted_capture_time"),
           "global_seconds": None, "global_time": None, "status": "missing_capture_time",
           "time_basis": None, "warnings": []}
    if correction.get("adjustment_status") == "missing":
        row["warnings"] = ["No usable photo capture time; manual timing required."]
        return row
    if correction.get("adjustment_status") != "ok" or row["adjusted_capture_time"] is None:
        row.update(status="ambiguous_time", warnings=["Photo clock correction could not produce a valid timestamp."])
        return row
    if start.get("status") != "user_confirmed" or not start.get("local_datetime"):
        row.update(status="missing_audio_start", warnings=["Confirm the recording start time; media candidates/estimates are not used."])
        return row
    photo_aware = correction.get("timezone_known", False)
    start_aware = start.get("timezone_known", False)
    if photo_aware != start_aware:
        row.update(status="ambiguous_time", warnings=["Photo and recording start mix known and unknown timezones; no timezone is inferred."])
        return row
    try:
        adjusted = _parse_time(row["adjusted_capture_time"], photo_aware)
        effective = _parse_time(start.get("aware_datetime") if start_aware else start["local_datetime"], start_aware)
        seconds = (adjusted - effective).total_seconds()
    except (ValueError, TypeError, OverflowError):
        row.update(status="ambiguous_time", warnings=["Invalid or inconsistent capture/start datetime."])
        return row
    row.update(global_seconds=seconds, global_time=_display_time(seconds),
               time_basis="absolute_instant" if photo_aware else "local_wall_clock")
    if not photo_aware:
        row["warnings"].append("Both timezones unknown; calculated on the assumption of the same local wall-clock basis.")
    # Never clamp, wrap at midnight, subtract container start PTS, or use a part's duration.
    if seconds < 0:
        row.update(status="before_audio")
        row["warnings"].append("Photo is before recording start; negative timestamp retained.")
    elif duration is None:
        row.update(status="missing_audio_duration")
        row["warnings"].append("Original audio duration is unavailable; end-range validity cannot be established.")
    elif seconds > duration:
        row.update(status="after_audio")
        row["warnings"].append("Photo is after the original audio end; timestamp retained.")
    else:
        row.update(status="aligned")
    return row


def with_visual_timeline(session: dict) -> dict:
    """Always rebuild from current raw image times/start/offset/original duration."""
    current = with_clock_correction(session)
    start = current.get("audio_start_time") or {}
    duration, duration_source = _original_duration(current)
    corrections = {record["image_id"]: record for record in current["image_clock_corrections"]}
    rows = [_image_row(image, corrections[image["image_id"]], start, duration)
            for image in current.get("image_metadata", [])]
    valid = sorted((row for row in rows if row["status"] == "aligned"), key=lambda row: row["global_seconds"])
    # Stable sorting preserves upload order for equal timestamps; failed rows keep upload order.
    others = [row for row in rows if row["status"] != "aligned"]
    return {**current, "visual_timeline": {
        "method": "wall_clock_to_master_v1",
        "inputs": {"audio_start_time_revision": start.get("revision", 0),
                   "visual_clock_offset_revision": current["visual_clock_offset_revision"],
                   "visual_clock_offset_seconds": current["visual_clock_offset_seconds"],
                   "original_audio_duration_seconds": duration, "original_audio_duration_source": duration_source},
        "aligned_count": len(valid), "status_counts": dict(Counter(row["status"] for row in rows)),
        "visuals": valid + others,
    }}
