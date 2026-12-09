"""Versioned factual manifests; no media writes, inference, or package assembly."""

from copy import deepcopy
import hashlib
import json
import math
from uuid import uuid4

from app.config import Settings
from app.start_time import EFFECTIVE_FIELDS, initial_start_time
from app.storage import LECTURE_ID, UploadError, safe_path
from app.visual_parts import with_visual_part_mapping
from app.visual_timeline import _display_time

SCHEMA_VERSION = 1
TIMESTAMP_SEMANTICS = (
    "Global = immutable master audio timeline. Local = timestamp relative to this "
    "exported part. Overlap may cause a visual to appear in more than one package."
)


def _unique(values):
    return list(dict.fromkeys(values))


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def build_manifest(session: dict, part_index: int | None = None) -> dict:
    """Project current session facts; established alignment/ownership rules are reused."""
    current = with_visual_part_mapping(session)
    mapping = current["visual_part_mapping"]
    if mapping["status"] != "ready":
        raise UploadError(409, f"Manifest unavailable: {mapping['error']}")
    exports = current["audio_exports"]
    if part_index is not None and (type(part_index) is not int or not 1 <= part_index <= exports["part_count"]):
        raise UploadError(422, "Manifest part index is outside the current export.")
    duration = current["visual_timeline"]["inputs"]["original_audio_duration_seconds"]
    if duration is None:
        raise UploadError(409, "Manifest requires a verified original master duration.")
    processing = current["audio_processing"]
    source = exports["source"]
    # These are persisted filenames, never inferred from codec, title, or course.
    processed_filename = processing.get("output_filename")
    if not processed_filename or processed_filename != source.get("filename"):
        raise UploadError(409, "Manifest requires the current processed audio filename.")
    originals = {row["image_id"]: row for row in current.get("image_metadata", [])}
    corrections = {row["image_id"]: row for row in current["image_clock_corrections"]}
    visuals = []
    for row in mapping["visuals"]:
        metadata = originals[row["image_id"]]
        visuals.append({
            "visual_id": row["image_id"], "original_filename": row["filename"],
            "stored_filename": metadata.get("stored_filename", metadata["filename"]),
            "raw_capture_time": row["raw_capture_time"],
            "adjusted_capture_time": row["adjusted_capture_time"],
            "global_seconds": row["global_seconds"], "global_time": row["global_time"],
            "primary_part_index": row["primary_part_index"],
            "local_seconds": None, "local_time": None, "is_primary": None, "inclusion": None,
            "metadata_status": metadata.get("metadata_status"),
            "alignment_status": row["alignment_status"], "mapping_status": row["status"],
            "time_basis": row["time_basis"],
            "warnings": _unique(metadata.get("warnings", []) + corrections[row["image_id"]]["warnings"]
                                + row["warnings"] + row["notes"]),
        })
    parts = []
    for part in exports["parts"]:
        index = part["part_index"]
        if part.get("filename") not in {f"part_{index:02d}.m4a", f"part_{index:02d}.mp3"} or not _positive(part.get("duration_seconds")):
            raise UploadError(409, "Manifest requires exported part filenames and measured durations.")
        included = []
        for visual, mapped in zip(visuals, mapping["visuals"]):
            for inclusion in mapped["included_in_parts"]:
                if inclusion["part_index"] == index:
                    included.append({**visual, **{key: inclusion[key] for key in (
                        "local_seconds", "local_time", "is_primary")},
                        "inclusion": "primary" if inclusion["is_primary"] else "overlap-context"})
        parts.append({
            "part_index": index, "audio_filename": part["filename"],
            **{key: part[key] for key in ("nominal_start_seconds", "nominal_end_seconds",
                "global_start_seconds", "global_end_seconds", "duration_seconds",
                "overlap_before_seconds", "overlap_after_seconds")},
            "timeline_duration_seconds": part["global_end_seconds"] - part["global_start_seconds"],
            "included_visuals": included,
        })
    warnings = list(current.get("warnings", []))
    errors = list(current.get("errors", []))
    for name in ("audio_probe", "audio_processing", "audio_segmentation", "audio_exports"):
        record = current.get(name) or {}
        warnings.extend(f"{name}: {warning}" for warning in record.get("warnings", []))
        if name == "audio_probe":
            warnings.extend(f"audio_probe: {warning}" for warning in (record.get("media_metadata") or {}).get("warnings", []))
        if record.get("error"):
            errors.append(f"{name}: {record['error']}")
    for visual in visuals:
        warnings.extend(f"{visual['visual_id']}: {warning}" for warning in visual["warnings"])
    start = current.get("audio_start_time") or initial_start_time(current)
    if start.get("status") != "user_confirmed":
        warnings.append("Recording start time is not user-confirmed; no candidate is used for alignment.")
    plan = current["audio_segmentation"]["plan"]
    result = {
        "schema_version": SCHEMA_VERSION,
        "scope": {"kind": "lecture" if part_index is None else "part", "part_index": part_index},
        "lecture_id": current["lecture_id"], "course_name": current["course_name"],
        "lecture_date": current["lecture_date"],
        "audio_start_time": {key: start.get(key) for key in EFFECTIVE_FIELDS},
        "visual_clock_offset_seconds": current["visual_clock_offset_seconds"],
        "clock_offset_source": current["clock_offset_source"],
        "master_duration_seconds": duration,
        "original_audio_filename": current["original_audio_filename"],
        "processed_audio_filename": processed_filename,
        "processed_audio_source": processing["output_source"],
        "part_count": exports["part_count"], "visual_count": len(visuals),
        "segmentation_summary": {key: plan[key] for key in (
            "timeline", "target_segment_seconds", "search_window_seconds", "selection_policy", "boundaries", "silence_removed")},
        "source_revisions": {"processing_run_id": processing["run_id"],
            "plan_run_id": exports["plan_run_id"], "export_run_id": exports["run_id"],
            "audio_start_time_revision": start.get("revision", 0),
            "visual_clock_offset_revision": current["visual_clock_offset_revision"]},
        "timestamp_semantics": TIMESTAMP_SEMANTICS,
        "warnings": _unique(warnings), "errors": _unique(errors),
        "parts": parts if part_index is None else [parts[part_index - 1]],
        "unassigned_visuals": [visual for visual in visuals if visual["primary_part_index"] is None],
    }
    return deepcopy(result)


def serialize_manifest(manifest: dict) -> str:
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _text(value) -> str:
    if value is None:
        return "unknown"
    # Keep uploaded text literal and on one line in readable Markdown.
    value = str(value).replace("\r", "\\r").replace("\n", "\\n")
    for char in "\\`*_{}[]<>#|":
        value = value.replace(char, "\\" + char)
    return value


def _time(value) -> str:
    return "unknown" if value is None else _display_time(value)


def render_manifest_md(manifest: dict) -> str:
    start = manifest["audio_start_time"]
    summary = manifest["segmentation_summary"]
    lines = ["# Recora Lecture Manifest", "",
        f"Schema version: {manifest['schema_version']}",
        f"Scope: {manifest['scope']['kind']}" + (f" {manifest['scope']['part_index']:02d}" if manifest['scope']['kind'] == "part" else ""),
        f"Course: {_text(manifest['course_name'])}", f"Date: {_text(manifest['lecture_date'])}",
        f"Lecture ID: {_text(manifest['lecture_id'])}",
        f"Master duration: {_time(manifest['master_duration_seconds'])}",
        f"Audio start: {_text(start['aware_datetime'] or start['local_datetime'])} (source: {_text(start['source'])}; status: {_text(start['status'])})",
        f"Visual clock offset: {manifest['visual_clock_offset_seconds']:+d} seconds (source: {_text(manifest['clock_offset_source'])}; adjusted = raw + offset)",
        f"Original audio: {_text(manifest['original_audio_filename'])}",
        f"Processed audio: {_text(manifest['processed_audio_filename'])} (source: {_text(manifest['processed_audio_source'])})",
        f"Part count: {manifest['part_count']}", f"Visual count: {manifest['visual_count']} (unique lecture visuals)",
        f"Segmentation: target {_time(summary['target_segment_seconds'])}; search window {_time(summary['search_window_seconds']['minimum'])}–{_time(summary['search_window_seconds']['maximum'])}; silence removed: {'yes' if summary['silence_removed'] else 'no'}",
        f"Selection policy: {_text(summary['selection_policy'])}"]
    for boundary in summary["boundaries"]:
        lines.append(f"Boundary {boundary['boundary_index']:02d}: {_time(boundary['global_timestamp_seconds'])} ({_text(boundary['reason'])})")
    lines[2:] = ["- " + line for line in lines[2:]]
    lines.extend(["", manifest["timestamp_semantics"], ""])

    def add_visual(visual):
        lines.extend([_text(visual["visual_id"]), "",
            f"- File: {_text(visual['original_filename'])} (stored: {_text(visual['stored_filename'])})",
            f"- Capture raw: {_text(visual['raw_capture_time'])}",
            f"- Capture adjusted: {_text(visual['adjusted_capture_time'])}",
            f"- Global: {_text(visual['global_time'])}", f"- Local: {_text(visual['local_time'])}",
            f"- Primary part: {_text(visual['primary_part_index'])}; Primary: {('yes' if visual['is_primary'] else 'no') if visual['is_primary'] is not None else 'unassigned'}; inclusion: {_text(visual['inclusion'])}",
            f"- Status: metadata={_text(visual['metadata_status'])}; alignment={_text(visual['alignment_status'])}; mapping={_text(visual['mapping_status'])}; time basis={_text(visual['time_basis'])}"])
        lines.extend(f"- Warning: {_text(warning)}" for warning in visual["warnings"])
        if "package_filename" in visual:
            lines.append(f"- Package file: {_text(visual['package_filename'])}")
        lines.append("")

    for part in manifest["parts"]:
        lines.extend([f"## Part {part['part_index']:02d}", "",
            f"- Audio: {_text(part['audio_filename'])}",
            f"- Global range: {_time(part['global_start_seconds'])}–{_time(part['global_end_seconds'])}",
            f"- Nominal range: {_time(part['nominal_start_seconds'])}–{_time(part['nominal_end_seconds'])}",
            f"- Duration (measured): {_time(part['duration_seconds'])}; timeline span: {_time(part['timeline_duration_seconds'])}",
            f"- Overlap before: {_time(part['overlap_before_seconds'])}", f"- Overlap after: {_time(part['overlap_after_seconds'])}"])
        if "package_audio_filename" in part:
            lines.append(f"- Package audio: {_text(part['package_audio_filename'])}")
        lines.extend(["", "### Visuals", ""])
        if not part["included_visuals"]:
            lines.extend(["None.", ""])
        for visual in part["included_visuals"]:
            add_visual(visual)
    if manifest["unassigned_visuals"]:
        lines.extend(["## Unassigned visuals (lecture-wide)", ""])
        for visual in manifest["unassigned_visuals"]:
            add_visual(visual)
    for label, key in (("Warnings", "warnings"), ("Errors", "errors")):
        lines.extend([f"## {label}", ""])
        lines.extend([f"- {_text(value)}" for value in manifest[key]] or ["None."])
        lines.append("")
    return "\n".join(lines)


def generate_manifests(settings: Settings, session: dict) -> dict:
    """Publish a complete immutable snapshot; repeated facts reuse identical files."""
    lecture_id = session.get("lecture_id", "")
    if not isinstance(lecture_id, str) or not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    manifest = build_manifest(session)
    documents = {(): manifest}
    for part in manifest["parts"]:
        index = part["part_index"]
        documents[(f"part_{index:02d}",)] = {**manifest,
            "scope": {"kind": "part", "part_index": index}, "parts": [part]}
    files = {}
    for folders, document in documents.items():
        files[(*folders, "manifest.json")] = serialize_manifest(document).encode("utf-8")
        files[(*folders, "manifest.md")] = render_manifest_md(document).encode("utf-8")
    digest = hashlib.sha256()
    for names, data in files.items():
        digest.update("/".join(names).encode("utf-8") + b"\0" + data + b"\0")
    snapshot_id = digest.hexdigest()
    parent = safe_path(settings.data_root, "lectures", lecture_id, "generated", "manifests")
    parent.mkdir(parents=True, exist_ok=True)
    final = safe_path(parent, snapshot_id)
    if final.exists():
        if not all(safe_path(final, *names).read_bytes() == data for names, data in files.items()):
            raise UploadError(409, "Existing manifest snapshot differs from its content; no files overwritten.")
    else:
        pending = safe_path(parent, f"pending_{uuid4().hex}")
        pending.mkdir(exist_ok=False)
        # Failed attempts remain unpublished; never replace a completed snapshot.
        for names, data in files.items():
            path = safe_path(pending, *names)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(data)
        pending.rename(final)
    relative = f"generated/manifests/{snapshot_id}"
    return {"schema_version": SCHEMA_VERSION, "lecture_id": lecture_id,
            "snapshot_id": snapshot_id, "directory": relative,
            "files": [f"{relative}/{'/'.join(names)}" for names in files]}
