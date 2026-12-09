"""Deterministic ownership and overlap inclusion; no media or manifest writes."""

import math
import re

from app.segmentation import export_ranges
from app.visual_timeline import _display_time, with_visual_timeline


def _valid_number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


class PartsUnavailable(ValueError):
    def __init__(self, status: str, message: str):
        self.status = status
        super().__init__(message)


def _verified_ranges(session: dict) -> list[dict]:
    exports = session.get("audio_exports")
    if not isinstance(exports, dict):
        raise PartsUnavailable("missing_exports", "Export audio parts before assigning visuals.")
    if exports.get("success") is not True or exports.get("status") != "success":
        raise PartsUnavailable("unavailable_exports", "Audio export is incomplete, failed, or interrupted; visuals remain unassigned.")
    analysis, processing = session.get("audio_segmentation"), session.get("audio_processing")
    if (not isinstance(analysis, dict) or analysis.get("success") is not True or analysis.get("status") != "success"
            or not isinstance(processing, dict) or processing.get("success") is not True
            or processing.get("status") not in {"success", "not_needed"}):
        raise PartsUnavailable("stale_exports", "A successful current plan and processed source are required; export again after processing/planning.")
    source = analysis.get("source")
    if (not isinstance(source, dict) or source.get("processing_run_id") != processing.get("run_id")
            or source.get("sha256") != processing.get("output_sha256")
            or source.get("duration_seconds") != processing.get("output_duration_seconds")
            or exports.get("source") != source or exports.get("plan_run_id") != analysis.get("run_id")
            or exports.get("plan") != analysis.get("plan")):
        raise PartsUnavailable("stale_exports", "Export belongs to an earlier/different plan or source; visuals remain unassigned.")
    try:
        if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value) for value in (
            exports.get("run_id"), exports.get("plan_run_id"), processing.get("run_id"))):
            raise ValueError("Invalid run identifiers.")
        if (exports.get("lecture_id") != session.get("lecture_id")
                or any(exports.get(flag) is not True for flag in (
                    "coverage_verified", "original_integrity_verified", "source_integrity_verified"))
                or exports.get("overlap_convention") != "extend_nominal_end_only"):
            raise ValueError("Export verification metadata is incomplete.")
        expected = export_ranges(exports["plan"], exports.get("overlap_seconds"))
        if (exports.get("total_duration_seconds") != exports["plan"]["timeline_end_seconds"]
                or exports.get("total_duration_seconds") != source.get("duration_seconds")):
            raise ValueError("Export endpoint differs from the plan/source.")
        parts = exports.get("parts")
        if (not isinstance(parts, list) or len(parts) != len(expected)
                or type(exports.get("part_count")) is not int or exports["part_count"] != len(parts)):
            raise ValueError("Export part collection is incomplete.")
        for actual, interval in zip(parts, expected):
            if (not isinstance(actual, dict) or actual.get("success") is not True or actual.get("status") != "success"
                    or not isinstance(actual.get("verification"), dict) or actual["verification"].get("passed") is not True
                    or type(actual.get("part_index")) is not int):
                raise ValueError("An exported part is not verified.")
            if any(actual.get(key) != value or (key != "part_index" and not _valid_number(actual.get(key)))
                   for key, value in interval.items()):
                raise ValueError("Part ranges/overlap differ from the approved nominal plan.")
        return expected
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise PartsUnavailable("invalid_exports", "Export geometry/verification metadata is invalid; visuals remain unassigned.") from exc


def _covers(seconds: float, start: float, end: float, master_end: float) -> bool:
    # Internal ends are exclusive. The final endpoint follows Step 3.4's inclusive
    # master-end convention, including an earlier range capped at that same end.
    return start <= seconds and (seconds < end or seconds == end == master_end)


def assign_visual(visual: dict, parts: list[dict], unavailable: str | None = None,
                  message: str | None = None) -> dict:
    """Global values are copied verbatim; only part ownership/local times are added."""
    result = {**visual, "alignment_status": visual.get("status"), "status": "unaligned",
              "primary_part_index": None, "included_in_parts": [], "notes": []}
    if visual.get("status") != "aligned":
        result["notes"] = [f"Not assigned: visual alignment status is {visual.get('status')}."]
        return result
    if unavailable:
        result.update(status=unavailable, notes=[message])
        return result
    seconds = visual.get("global_seconds")
    if not _valid_number(seconds):
        result.update(status="invalid_global_time", notes=["Aligned visual has no finite numeric global timestamp."])
        return result
    master_end = parts[-1]["nominal_end_seconds"]
    owners = [part for part in parts if _covers(seconds, part["nominal_start_seconds"], part["nominal_end_seconds"], master_end)]
    covered = [part for part in parts if _covers(seconds, part["global_start_seconds"], part["global_end_seconds"], master_end)]
    if len(owners) != 1 or not any(part["part_index"] == owners[0]["part_index"] for part in covered):
        result.update(status="not_covered", notes=["Global timestamp is outside the exported nominal/coverage ranges; it was not clamped."])
        return result
    primary = owners[0]["part_index"]
    result.update(status="mapped", primary_part_index=primary, included_in_parts=[
        {"part_index": part["part_index"], "local_seconds": seconds - part["global_start_seconds"],
         "local_time": _display_time(seconds - part["global_start_seconds"]),
         "is_primary": part["part_index"] == primary} for part in covered
    ])
    if len(covered) > 1:
        result["notes"] = ["Overlap context: included in all covering parts; nominal ownership determines the single primary part."]
    return result


def with_visual_part_mapping(session: dict) -> dict:
    current = with_visual_timeline(session)
    status, error = "ready", None
    try:
        parts = _verified_ranges(current)
    except PartsUnavailable as exc:
        parts, status, error = [], exc.status, str(exc)
    rows = [assign_visual(visual, parts, status if status != "ready" else None, error)
            for visual in current["visual_timeline"]["visuals"]]
    exports = current.get("audio_exports")
    exports = exports if isinstance(exports, dict) else {}
    return {**current, "visual_part_mapping": {
        "policy": "nominal_owner_all_covering_export_ranges_v1", "status": status, "error": error,
        "export_run_id": exports.get("run_id"), "plan_run_id": exports.get("plan_run_id"),
        "inputs": current["visual_timeline"]["inputs"],
        "mapped_count": sum(row["status"] == "mapped" for row in rows), "visuals": rows,
    }}
