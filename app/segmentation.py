"""Pure nominal boundary planning and export ranges. No audio or file writes."""

import math

from app.config import Settings


def plan_boundaries(duration: float, quiet_regions: list[dict], settings: Settings) -> dict:
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("Planning requires a positive finite audio duration.")
    regions = []
    for region in quiet_regions:
        start, end = region["start_seconds"], region["end_seconds"]
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in (start, end)):
            raise ValueError("Quiet intervals must contain finite timestamps.")
        if not 0 <= start < end <= duration:
            raise ValueError("Quiet intervals must remain on the full source timeline.")
        if end - start + 1e-5 >= settings.minimum_quiet_seconds:
            regions.append((start, end))
    boundaries = []
    previous = 0.0
    while duration - previous > settings.target_segment_seconds:
        ideal = previous + settings.target_segment_seconds
        left = previous + settings.segment_window_min_seconds
        right = min(previous + settings.segment_window_max_seconds, duration)
        # Midpoints avoid speech edges. For a long quiet interval whose midpoint
        # lies outside the window, use its intersection with the window instead.
        candidates = []
        for start, end in regions:
            midpoint = (start + end) / 2
            if not left <= midpoint <= right:
                overlap_start, overlap_end = max(left, start), min(right, end)
                if overlap_end - overlap_start + 1e-5 < settings.minimum_quiet_seconds:
                    continue
                midpoint = (overlap_start + overlap_end) / 2
            if midpoint < duration:
                candidates.append((midpoint, start, end))
        if candidates:
            chosen, start, end = min(candidates, key=lambda item: (
                abs(item[0] - ideal), -(item[2] - item[1]), item[0], item[1], item[2]))
            quiet = {"start_seconds": start, "end_seconds": end}
            reason = "quiet_region"
        else:
            chosen, quiet, reason = ideal, None, "fallback_target"
        boundaries.append({
            "boundary_index": len(boundaries) + 1, "global_timestamp_seconds": chosen,
            "reason": reason, "quiet_interval": quiet, "ideal_target_seconds": ideal,
            "distance_from_ideal_seconds": abs(chosen - ideal),
        })
        previous = chosen
    points = [0.0, *(boundary["global_timestamp_seconds"] for boundary in boundaries), duration]
    return {
        "schema_version": 1, "timeline": "original_media_relative_seconds",
        "timeline_start_seconds": 0.0, "timeline_end_seconds": duration,
        "target_segment_seconds": settings.target_segment_seconds,
        "search_window_seconds": {"minimum": settings.segment_window_min_seconds,
                                  "maximum": settings.segment_window_max_seconds},
        "selection_policy": "window_midpoint_nearest_target_then_longest_then_earliest",
        "boundaries": boundaries,
        "segments": [{"segment_index": index, "global_start_seconds": start,
                      "global_end_seconds": end, "duration_seconds": end - start}
                     for index, (start, end) in enumerate(zip(points, points[1:]), 1)],
        "audio_split": False, "silence_removed": False,
    }


def export_ranges(plan: dict, overlap: float) -> list[dict]:
    """Validate the saved plan; extend only nominal ends, never move boundaries."""
    def valid_number(value):
        return type(value) in (int, float) and math.isfinite(value)

    if not valid_number(overlap) or not 0 <= overlap <= 60:
        raise ValueError("Invalid overlap duration.")
    if not isinstance(plan, dict) or plan.get("schema_version") != 1:
        raise ValueError("A supported segmentation plan is required.")
    duration = plan.get("timeline_end_seconds")
    if (plan.get("timeline") != "original_media_relative_seconds" or plan.get("timeline_start_seconds") != 0
            or not valid_number(duration) or duration <= 0 or plan.get("silence_removed") is not False):
        raise ValueError("The plan must preserve the complete source timeline.")
    segments, boundaries = plan.get("segments"), plan.get("boundaries")
    if (not isinstance(segments, list) or not 1 <= len(segments) <= 10000
            or not isinstance(boundaries, list) or len(boundaries) != len(segments) - 1):
        raise ValueError("The plan has invalid segments or boundaries.")
    parts = []
    previous_end = 0.0
    for index, segment in enumerate(segments, 1):
        if not isinstance(segment, dict):
            raise ValueError("The plan has invalid segment records.")
        start, end, length = (segment.get(key) for key in
                              ("global_start_seconds", "global_end_seconds", "duration_seconds"))
        if (not all(valid_number(value) for value in (start, end, length))
                or type(segment.get("segment_index")) is not int or segment["segment_index"] != index
                or start != previous_end or not 0 <= start < end <= duration
                or abs(length - (end - start)) > 1e-6):
            raise ValueError("Nominal segments must cover the source in order without gaps.")
        if index < len(segments):
            boundary = boundaries[index - 1]
            if (not isinstance(boundary, dict) or type(boundary.get("boundary_index")) is not int
                    or boundary["boundary_index"] != index or boundary.get("global_timestamp_seconds") != end):
                raise ValueError("Segment ends must match the saved boundaries.")
        parts.append({"part_index": index, "nominal_start_seconds": start, "nominal_end_seconds": end,
                      "global_start_seconds": start, "global_end_seconds": min(duration, end + overlap)})
        previous_end = end
    if previous_end != duration:
        raise ValueError("The final segment must reach the full source duration.")
    for index, part in enumerate(parts):
        part["overlap_before_seconds"] = (max(0.0, parts[index - 1]["global_end_seconds"]
                                               - part["global_start_seconds"]) if index else 0.0)
        part["overlap_after_seconds"] = (max(0.0, part["global_end_seconds"]
                                              - parts[index + 1]["global_start_seconds"])
                                             if index + 1 < len(parts) else 0.0)
    return parts
