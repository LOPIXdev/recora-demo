"""Lecture-scoped results indices and fixed-kind downloads; no path parameters."""

from datetime import datetime, timezone
import hashlib
import json
import re
from uuid import uuid4

from app.archives import export_archives
from app.config import Settings
from app.manifests import build_manifest, serialize_manifest
from app.normalization import file_hash
from app.packages import assemble_packages, visual_filename
from app.storage import LECTURE_ID, UploadError, read_session, safe_path
from app.visual_timeline import _display_time, with_visual_timeline

HASH = re.compile(r"^[0-9a-f]{64}$")


def _fingerprint(manifest):
    return hashlib.sha256(serialize_manifest(manifest).encode("utf-8")).hexdigest()


def _visual_names(manifest):
    unique = {}
    for part in manifest["parts"]:
        for visual in part["included_visuals"]:
            unique.setdefault(visual["visual_id"], visual)
    return {visual["visual_id"]: visual_filename(visual, number)
            for number, visual in enumerate(sorted(unique.values(), key=lambda v: v["global_seconds"]), 1)}


def _report_path(settings, lecture_id, result_id):
    if not isinstance(result_id, str) or not LECTURE_ID.fullmatch(result_id):
        raise UploadError(404, "Lecture results not found.")
    return safe_path(settings.data_root, "lectures", lecture_id, "generated", "results", result_id, "results.json")


def _read_report(settings, lecture_id, result_id):
    try:
        report = json.loads(_report_path(settings, lecture_id, result_id).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise UploadError(404, "Lecture results not found.") from exc
    except (OSError, ValueError) as exc:
        raise UploadError(503, "Lecture results metadata is unavailable. Rebuild downloads.") from exc
    if (not isinstance(report, dict) or report.get("schema_version") != 1
            or report.get("lecture_id") != lecture_id or report.get("result_id") != result_id
            or not isinstance(report.get("package_id"), str) or not HASH.fullmatch(report["package_id"])
            or not isinstance(report.get("archive_run_id"), str) or not LECTURE_ID.fullmatch(report["archive_run_id"])
            or not isinstance(report.get("manifest_sha256"), str) or not HASH.fullmatch(report["manifest_sha256"])
            or not isinstance(report.get("files"), dict) or not isinstance(report.get("prepared_at"), str)):
        raise UploadError(503, "Lecture results metadata is invalid. Rebuild downloads.")
    return report


def _selections(manifest):
    yield "full-archive", None, "full-archive", None
    for part in manifest["parts"]:
        index = part["part_index"]
        for kind in ("audio", "manifest", "manifest-json", "zip"):
            yield f"part_{index:02d}:{kind}", index, kind, None
        for visual in part["included_visuals"]:
            yield f"part_{index:02d}:visual:{visual['visual_id']}", index, "visual", visual["visual_id"]


def _target(settings, lecture_id, report, manifest, index, kind, visual_id=None):
    root = settings.data_root
    prefix = ("lectures", lecture_id, "generated")
    if kind == "full-archive":
        return ("full-archive", safe_path(root, *prefix, "archives", report["archive_run_id"], "full_archive.zip"),
                "application/zip", f"RECORA_{manifest['lecture_date']}_FULL_ARCHIVE.zip")
    if type(index) is not int or not 1 <= index <= manifest["part_count"]:
        raise UploadError(404, "Lecture part not found.")
    part = manifest["parts"][index - 1]
    folder = f"part_{index:02d}"
    key = f"{folder}:{kind}"
    if kind == "zip":
        return key, safe_path(root, *prefix, "archives", report["archive_run_id"], folder + ".zip"), "application/zip", folder + ".zip"
    package = (*prefix, report["package_id"], "chatgpt_packages", folder)
    if kind == "audio":
        suffix = ".mp3" if part["audio_filename"].endswith(".mp3") else ".m4a"
        return key, safe_path(root, *package, "audio" + suffix), "audio/mpeg" if suffix == ".mp3" else "audio/mp4", folder + "_audio" + suffix
    if kind in {"manifest", "manifest-json"}:
        suffix = ".md" if kind == "manifest" else ".json"
        return key, safe_path(root, *package, "manifest" + suffix), "text/markdown" if suffix == ".md" else "application/json", folder + "_manifest" + suffix
    if kind == "visual" and any(v["visual_id"] == visual_id for v in part["included_visuals"]):
        filename = _visual_names(manifest)[visual_id]
        return f"{folder}:visual:{visual_id}", safe_path(root, *package, "visuals", filename), "application/octet-stream", filename
    raise UploadError(404, "Lecture download not found.")


def _record(report, key):
    record = report["files"].get(key)
    if (not isinstance(record, dict) or type(record.get("size_bytes")) is not int or record["size_bytes"] <= 0
            or not isinstance(record.get("sha256"), str) or not HASH.fullmatch(record["sha256"])):
        raise UploadError(503, "Download metadata is invalid. Rebuild downloads.")
    return record


def prepare_results(settings: Settings, session: dict) -> dict:
    manifest = build_manifest(session)
    packages = assemble_packages(settings, session)
    archives = export_archives(settings, session)
    report = {"schema_version": 1, "lecture_id": session["lecture_id"], "result_id": uuid4().hex,
              "prepared_at": datetime.now(timezone.utc).isoformat(), "manifest_sha256": _fingerprint(manifest),
              "package_id": packages["package_id"], "archive_run_id": archives["run_id"], "files": {}}
    for key, index, kind, visual_id in _selections(manifest):
        _, path, _, _ = _target(settings, session["lecture_id"], report, manifest, index, kind, visual_id)
        report["files"][key] = {"size_bytes": path.stat().st_size, "sha256": file_hash(path)}
    final = _report_path(settings, session["lecture_id"], report["result_id"])
    pending = safe_path(settings.data_root, "lectures", session["lecture_id"], "generated", "results",
                        "pending_" + report["result_id"])
    pending.mkdir(parents=True, exist_ok=False)
    with safe_path(pending, "results.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(serialize_manifest(report))
    pending.rename(final.parent)
    return results_view(settings, session)


def download_result(settings: Settings, lecture_id: str, result_id: str, index: int | None,
                    kind: str, visual_id: str | None = None):
    session = read_session(settings, lecture_id)
    manifest = build_manifest(session)
    report = _read_report(settings, lecture_id, result_id)
    if report["manifest_sha256"] != _fingerprint(manifest):
        raise UploadError(409, "Lecture timing or exports changed. Rebuild downloads from the results page.")
    key, path, media_type, filename = _target(settings, lecture_id, report, manifest, index, kind, visual_id)
    record = _record(report, key)
    try:
        if not path.is_file():
            raise UploadError(404, "Generated file is missing. Rebuild downloads from the results page.")
        if path.stat().st_size != record["size_bytes"] or file_hash(path) != record["sha256"]:
            raise UploadError(409, "Generated file integrity check failed. Rebuild downloads.")
    except OSError as exc:
        raise UploadError(503, "Generated file could not be read. Check local storage.") from exc
    return path, media_type, filename


def results_view(settings: Settings, session: dict) -> dict:
    lecture_id = session["lecture_id"]
    view = {"lecture_id": lecture_id, "course_name": session["course_name"], "lecture_date": session["lecture_date"],
            "status": "not_ready", "message": "Finish audio processing and part export in lecture setup.",
            "can_prepare": False, "warnings": session.get("errors", []), "master_duration": "Unknown",
            "part_count": 0, "visual_count": len(session.get("image_metadata", [])), "parts": [],
            "visual_timeline": [], "full_archive": None}
    try:
        manifest = build_manifest(session)
    except UploadError:
        return view
    view.update(can_prepare=True, master_duration=_display_time(manifest["master_duration_seconds"]),
                part_count=manifest["part_count"], visual_count=manifest["visual_count"],
                warnings=list(dict.fromkeys(manifest["warnings"] + manifest["errors"])),
                status="not_prepared", message="Prepare downloads for this lecture.")
    report = None
    parent = safe_path(settings.data_root, "lectures", lecture_id, "generated", "results")
    candidates = []
    if parent.is_dir():
        for directory in parent.iterdir():
            if LECTURE_ID.fullmatch(directory.name):
                try:
                    candidate = _read_report(settings, lecture_id, directory.name)
                    if candidate["manifest_sha256"] == _fingerprint(manifest):
                        candidates.append(candidate)
                except UploadError:
                    continue
    if candidates:
        report = max(candidates, key=lambda item: (item["prepared_at"], item["result_id"]))
        view.update(status="ready", message="Downloads ready.")
    missing = []

    def link(index, kind, visual_id=None):
        if report is None:
            return None
        try:
            key, path, _, _ = _target(settings, lecture_id, report, manifest, index, kind, visual_id)
            record = _record(report, key)
            if not path.is_file() or path.stat().st_size != record["size_bytes"]:
                missing.append(key)
                return None
        except (UploadError, OSError):
            missing.append(kind)
            return None
        base = f"/api/lectures/{lecture_id}/results/{report['result_id']}"
        url = base + "/full-archive" if kind == "full-archive" else (
            base + f"/parts/{index}/visuals/{visual_id}" if kind == "visual" else base + f"/parts/{index}/{kind}")
        return {"url": url, "size_bytes": record["size_bytes"]}

    for part in manifest["parts"]:
        index = part["part_index"]
        view["parts"].append({"part_index": index,
            "global_range": f"{_display_time(part['global_start_seconds'])}–{_display_time(part['global_end_seconds'])}",
            "duration": _display_time(part["duration_seconds"]), "visual_count": len(part["included_visuals"]),
            "downloads": {kind: link(index, kind) for kind in ("audio", "manifest", "manifest-json", "zip")},
            "visuals": [{"visual_id": visual["visual_id"], "filename": visual["original_filename"],
                         "inclusion": visual["inclusion"], "download": link(index, "visual", visual["visual_id"])}
                        for visual in part["included_visuals"]]})
    view["full_archive"] = link(None, "full-archive")
    current = with_visual_timeline(session)
    view["visual_timeline"] = [{"filename": visual["filename"], "global_time": visual["global_time"],
                                "status": visual["status"]} for visual in current["visual_timeline"]["visuals"]]
    if missing:
        view.update(status="attention_required", message="Some generated files are missing or changed. Rebuild downloads.")
    return view
