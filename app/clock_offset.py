"""Pure photo clock correction; never computes media-relative audio timestamps."""

from datetime import datetime, timedelta

from app.storage import UploadError


# Sign convention: adjusted_photo_time = raw_photo_time + offset_seconds.
# A photo device 3 seconds behind the audio clock needs +3; 5 ahead needs -5.
# Signed 32-bit seconds keep JSON/UI arithmetic exact and timedelta bounded.
MAX_OFFSET_SECONDS = 2**31 - 1


def validate_offset(seconds: int) -> None:
    if type(seconds) is not int or abs(seconds) > MAX_OFFSET_SECONDS:
        raise UploadError(422, f"Visual clock offset must be integer seconds between {-MAX_OFFSET_SECONDS} and {MAX_OFFSET_SECONDS}.")


def _shift(value: str | None, seconds: int, aware: bool | None = None) -> str | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if aware is not None and (parsed.tzinfo is not None) != aware:
        raise ValueError("Capture timestamp timezone representation is inconsistent.")
    # Keep the recorded UTC offset (or lack of one), date rollover, and subseconds.
    return (parsed + timedelta(seconds=seconds)).isoformat()


def corrected_image_time(image: dict, seconds: int) -> dict:
    """Derive only from raw image metadata; never add to a previous correction."""
    raw = image.get("capture_time")
    result = {"image_id": image["image_id"], "raw_capture_time": raw,
              "adjusted_capture_time": None, "adjusted_capture_time_local": None,
              "adjusted_capture_time_aware": None,
              "timezone_known": bool(image.get("timezone_known", False)),
              "offset_seconds": seconds, "adjustment_status": "missing", "warnings": []}
    if raw is None or image.get("metadata_status") in {"failed", "invalid", "missing"}:
        result["warnings"] = ["No usable capture timestamp; manual timing required."]
        return result
    try:
        corrected = _shift(raw, seconds, result["timezone_known"])
        local = _shift(image.get("capture_time_local"), seconds, False)
        aware = _shift(image.get("capture_time_aware"), seconds, True)
        result.update(adjusted_capture_time=corrected, adjusted_capture_time_local=local,
                      adjusted_capture_time_aware=aware, adjustment_status="ok")
    except (ValueError, TypeError, OverflowError):
        result.update(adjustment_status="failed",
                      warnings=["Capture timestamp is invalid or correction exceeds the supported date range."])
    return result


def with_clock_correction(session: dict) -> dict:
    """Add a default/legacy view or recompute corrected times without file I/O."""
    seconds = session.get("visual_clock_offset_seconds", 0)
    validate_offset(seconds)
    return {**session, "visual_clock_offset_seconds": seconds,
            "clock_offset_source": session.get("clock_offset_source", "default_zero"),
            "visual_clock_offset_revision": session.get("visual_clock_offset_revision", 0),
            "image_clock_corrections": [corrected_image_time(image, seconds)
                                       for image in session.get("image_metadata", [])]}


def user_clock_correction(session: dict, seconds: int) -> dict:
    validate_offset(seconds)
    return with_clock_correction({
        **session, "visual_clock_offset_seconds": seconds, "clock_offset_source": "manual",
        # Future alignment must compare this revision along with start-time revision.
        # This step only recomputes corrected wall times; it creates no alignment data.
        "visual_clock_offset_revision": session.get("visual_clock_offset_revision", 0)
        + int(seconds != session.get("visual_clock_offset_seconds", 0)),
    })
