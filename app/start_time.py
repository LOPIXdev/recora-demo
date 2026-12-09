"""Recording wall-clock state, kept separate from media-relative audio time."""

from datetime import date, datetime, timedelta, timezone
import re

from app.storage import UploadError


EFFECTIVE_FIELDS = ("local_datetime", "aware_datetime", "timezone_offset", "timezone_known",
                    "source", "status", "confidence", "date_source")
# Estimated is an explicit future state; this step never estimates a start time.
START_TIME_STATUSES = {"unknown", "metadata_candidate", "user_confirmed", "estimated"}
HISTORY_LIMIT = 20


def _offset(value: str) -> timezone:
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", value)
    if not match or int(match[2]) > 23 or int(match[3]) > 59:
        raise ValueError("Use an explicit UTC offset such as +03:00 or -04:30.")
    minutes = (int(match[2]) * 60 + int(match[3])) * (1 if match[1] == "+" else -1)
    return timezone(timedelta(minutes=minutes))


def metadata_candidates(session: dict) -> list[dict]:
    media = (session.get("audio_probe") or {}).get("media_metadata") or {}
    creation = media.get("creation_time") or {}
    candidates = []
    for section in ("container", "audio_stream"):
        raw = creation.get(section)
        if not raw:
            continue
        candidate = {"source": f"ffprobe.{section}.creation_time", "raw_value": raw,
                     "local_datetime": None, "aware_datetime": None,
                     "timezone_offset": None, "timezone_known": False,
                     "status": "invalid", "confidence": "unverified",
                     "warning": "Media creation time may differ from recording start; confirm manually."}
        try:
            # Require a full ISO datetime; a date alone is not a start-time candidate.
            if not isinstance(raw, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?", raw
            ):
                raise ValueError
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            suffix = re.search(r"[+-]\d{2}:\d{2}$", raw)
            if suffix:
                _offset(suffix[0])  # fromisoformat can normalize invalid offset minutes.
            aware = parsed.tzinfo is not None
            candidate.update(local_datetime=parsed.replace(tzinfo=None).isoformat(),
                             aware_datetime=parsed.isoformat() if aware else None,
                             timezone_offset=parsed.strftime("%z")[:3] + ":" + parsed.strftime("%z")[3:] if aware else None,
                             timezone_known=aware, status="parsed")
        except ValueError:
            candidate["warning"] = "Invalid media creation timestamp; it cannot establish recording start."
        candidates.append(candidate)
    return candidates


def initial_start_time(session: dict) -> dict:
    candidates = metadata_candidates(session)
    return {"local_datetime": None, "aware_datetime": None, "timezone_offset": None,
            "timezone_known": False, "source": "media_metadata" if candidates else "unknown",
            "status": "metadata_candidate" if candidates else "unknown",
            "confidence": "unverified" if candidates else "unknown", "date_source": None,
            "metadata_candidates": candidates, "history": [], "revision": 0, "updated_at": None}


def with_candidates(session: dict) -> dict:
    """Refreshing probe candidates must never displace a user's effective value."""
    current = session.get("audio_start_time")
    result = {**(current if isinstance(current, dict) else initial_start_time(session)),
              "metadata_candidates": metadata_candidates(session)}
    if result["status"] in {"unknown", "metadata_candidate"}:
        candidates = result["metadata_candidates"]
        result.update(status="metadata_candidate" if candidates else "unknown",
                      source="media_metadata" if candidates else "unknown",
                      confidence="unverified" if candidates else "unknown")
    return result


def user_start_time(session: dict, time_value: str | None, date_value: str | None,
                    offset_value: str | None) -> dict:
    current = with_candidates(session)
    if time_value is None:
        if date_value is not None or offset_value is not None:
            raise UploadError(422, "Clearing start time cannot include a date or UTC offset.")
        effective = {key: initial_start_time(session)[key] for key in EFFECTIVE_FIELDS}
    else:
        try:
            if not re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", time_value):
                raise ValueError("Start time must be HH:MM or HH:MM:SS.")
            selected_date = date_value if date_value is not None else session["lecture_date"]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", selected_date):
                raise ValueError("Start date must be YYYY-MM-DD.")
            date.fromisoformat(selected_date)
            local = datetime.fromisoformat(f"{selected_date}T{time_value}")
            zone = _offset(offset_value) if offset_value is not None else None
        except ValueError as exc:
            raise UploadError(422, str(exc) or "Invalid recording start time.") from exc
        effective = {"local_datetime": local.isoformat(timespec="seconds"),
                     "aware_datetime": local.replace(tzinfo=zone).isoformat(timespec="seconds") if zone else None,
                     "timezone_offset": offset_value, "timezone_known": zone is not None,
                     "source": "user", "status": "user_confirmed", "confidence": "user_confirmed",
                     "date_source": "user_selected_date" if date_value is not None else "lecture_date"}
    previous = {key: current[key] for key in EFFECTIVE_FIELDS}
    if previous == effective:
        return current
    changed_at = datetime.now(timezone.utc).isoformat()
    return {**current, **effective, "revision": current["revision"] + 1, "updated_at": changed_at,
            "history": (current["history"] + [
                {"changed_at": changed_at, "previous": previous, "current": effective}
            ])[-HISTORY_LIMIT:]}
