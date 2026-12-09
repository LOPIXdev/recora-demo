"""Allowlisted deterministic ZIP snapshots; no source mutation or recursive export."""

from dataclasses import dataclass
from copy import deepcopy
import hashlib
from pathlib import Path
import stat
from uuid import uuid4
import zipfile

from app.config import Settings
from app.logging_setup import event
from app.manifests import build_manifest, render_manifest_md, serialize_manifest, TIMESTAMP_SEMANTICS
from app.normalization import file_hash
from app.packages import assemble_packages, visual_filename, _verify_media
from app.storage import LECTURE_ID, UploadError, safe_path
from app.visual_parts import with_visual_part_mapping

ZIP_DATE = (1980, 1, 1, 0, 0, 0)


@dataclass(frozen=True)
class Entry:
    source: Path | bytes
    sha256: str
    size: int


def member_name(parts: tuple[str, ...], directory: bool = False) -> str:
    if not parts or any(
        not isinstance(part, str) or not part or part in {".", ".."}
        or any(char in part for char in "/\\:")
        or any(ord(char) < 32 or ord(char) == 127 for char in part)
        for part in parts
    ):
        raise UploadError(409, "Unsafe ZIP member path.")
    return "/".join(parts) + ("/" if directory else "")


def _bytes(data: bytes) -> Entry:
    return Entry(data, hashlib.sha256(data).hexdigest(), len(data))


def _file(path: Path, digest: str | None = None, size: int | None = None) -> Entry:
    if digest is None:
        digest = file_hash(path)
    if size is None:
        size = path.stat().st_size
    _verify_media(path, digest, size)
    return Entry(path, digest, size)


def _add(entries: dict, parts: tuple[str, ...], entry: Entry, directory=False) -> None:
    name = member_name(parts, directory)
    if any(existing.casefold() == name.casefold() for existing in entries):
        raise UploadError(409, "Duplicate ZIP member path.")
    entries[name] = entry


def _directory(entries: dict, parts: tuple[str, ...]) -> None:
    _add(entries, parts, _bytes(b""), directory=True)


def _verify_zip(path: Path, entries: dict) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if names != sorted(entries) or len(names) != len(set(names)):
                raise UploadError(409, "ZIP member set differs from the approved allowlist.")
            for info in archive.infolist():
                expected = entries[info.filename]
                if info.file_size != expected.size or info.date_time != ZIP_DATE or info.compress_type != zipfile.ZIP_STORED:
                    raise UploadError(409, "ZIP member size or deterministic metadata is invalid.")
                digest = hashlib.sha256()
                with archive.open(info) as incoming:
                    for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != expected.sha256:
                    raise UploadError(409, "Archived member differs from its accepted bytes.")
    except (zipfile.BadZipFile, RuntimeError, EOFError) as exc:
        raise UploadError(409, "ZIP verification failed; archive was not published.") from exc


def _write_zip(path: Path, entries: dict) -> None:
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        for name in sorted(entries):
            entry = entries[name]
            info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
            info.create_system = 3
            mode = (stat.S_IFDIR | 0o755) if name.endswith("/") else (stat.S_IFREG | 0o644)
            info.external_attr = (mode << 16) | (0x10 if name.endswith("/") else 0)
            info.compress_type = zipfile.ZIP_STORED
            if name.endswith("/"):
                archive.writestr(info, b"")
                continue
            digest, size = hashlib.sha256(), 0
            with archive.open(info, "w", force_zip64=True) as outgoing:
                if isinstance(entry.source, Path):
                    with entry.source.open("rb") as incoming:
                        for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                            outgoing.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                else:
                    outgoing.write(entry.source)
                    digest.update(entry.source)
                    size = len(entry.source)
            if size != entry.size or digest.hexdigest() != entry.sha256:
                raise UploadError(409, "Source changed while archiving; archive was not published.")
    _verify_zip(path, entries)


def archive_entries(settings: Settings, session: dict) -> dict[str, dict[str, Entry]]:
    """Build explicit current-lecture member sets; never walk the lecture/data root."""
    current = with_visual_part_mapping(session)
    manifest = build_manifest(current)
    lecture_id = current["lecture_id"]
    if not isinstance(lecture_id, str) or not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    packages = assemble_packages(settings, current)
    root = safe_path(settings.data_root, "lectures", lecture_id)
    package_root = safe_path(root, *packages["directory"].split("/"))
    full, result = {}, {}
    uploads = current["uploaded_files"]
    upload_images = {image["filename"]: image for image in uploads["images"]}
    unique_visuals = {}
    for part in manifest["parts"]:
        for visual in part["included_visuals"]:
            unique_visuals.setdefault(visual["visual_id"], visual)
    ordered = sorted(unique_visuals.values(), key=lambda visual: visual["global_seconds"])
    visual_names = {visual["visual_id"]: visual_filename(visual, number)
                    for number, visual in enumerate(ordered, 1)}
    audio = uploads["audio"]
    if audio["filename"] != current["original_audio_filename"]:
        raise UploadError(409, "Original audio filename differs from accepted upload metadata.")
    original = ("original", "audio", audio["filename"])
    _add(full, original, _file(safe_path(root, *original), audio["sha256"], audio["size_bytes"]))
    for image in uploads["images"]:
        names = ("original", "images", image["filename"])
        _add(full, names, _file(safe_path(root, *names), image["sha256"], image["size_bytes"]))
    processing = current["audio_processing"]
    source_names = tuple(processing["output_filename"].split("/"))
    expected_source = (original if processing["output_source"] == "original"
                       else ("processed", processing["run_id"], "normalized.m4a"))
    if source_names != expected_source:
        raise UploadError(409, "Processed master path differs from the established layout.")
    processed = _file(safe_path(root, *source_names), processing["output_sha256"], processing["output_size_bytes"])
    if source_names != original:
        _add(full, source_names, processed)
    _add(full, ("manifest.json",), _bytes(serialize_manifest(manifest).encode("utf-8")))
    _add(full, ("manifest.md",), _bytes(render_manifest_md(manifest).encode("utf-8")))
    # Canonical current session view, including recalculated legacy alignment views.
    _add(full, ("session.json",), _bytes(serialize_manifest(current).encode("utf-8")))
    alignment = {key: current[key] for key in ("visual_clock_offset_seconds", "clock_offset_source",
        "visual_clock_offset_revision", "audio_start_time", "image_metadata", "image_clock_corrections",
        "visual_timeline", "visual_part_mapping")}
    for name, record in (("visual_alignment", alignment), ("audio_processing", processing),
                         ("audio_segmentation", current["audio_segmentation"]), ("audio_exports", current["audio_exports"])):
        _add(full, ("metadata", name + ".json"), _bytes(serialize_manifest(record).encode("utf-8")))
    for part in manifest["parts"]:
        index = part["part_index"]
        folder = f"part_{index:02d}"
        scoped = {**manifest, "scope": {"kind": "part", "part_index": index}, "parts": [part]}
        _add(full, ("part_manifests", folder, "manifest.json"), _bytes(serialize_manifest(scoped).encode("utf-8")))
        _add(full, ("part_manifests", folder, "manifest.md"), _bytes(render_manifest_md(scoped).encode("utf-8")))
        export_part = current["audio_exports"]["parts"][index - 1]
        names = ("generated", current["audio_exports"]["run_id"], "audio_parts", part["audio_filename"])
        _add(full, names, _file(safe_path(root, *names), export_part["sha256"], export_part["size_bytes"]))
        package = safe_path(package_root, folder)
        # Project the additive package fields from the same accepted facts. Check
        # existing package documents again rather than trusting edited references.
        package_manifest = deepcopy(scoped)
        package_manifest["package_layout_version"] = 1
        package_part = package_manifest["parts"][0]
        audio_name = "audio" + Path(part["audio_filename"]).suffix
        package_part.update(package_audio_filename=audio_name, package_audio_sha256=export_part["sha256"])
        for visual in package_part["included_visuals"]:
            upload = upload_images[visual["stored_filename"]]
            visual.update(package_filename="visuals/" + visual_names[visual["visual_id"]],
                          package_sha256=upload["sha256"])
        entries = {}
        for filename, content in (("manifest.json", serialize_manifest(package_manifest)),
                                  ("manifest.md", render_manifest_md(package_manifest))):
            data = _bytes(content.encode("utf-8"))
            _add(entries, (filename,), _file(safe_path(package, filename), data.sha256, data.size))
        _add(entries, (audio_name,), _file(safe_path(package, audio_name), export_part["sha256"], export_part["size_bytes"]))
        _directory(entries, ("visuals",))
        for visual in package_part["included_visuals"]:
            visual_path = tuple(visual["package_filename"].split("/"))
            if len(visual_path) != 2 or visual_path[0] != "visuals":
                raise UploadError(409, "Visual package reference is not a safe relative path.")
            _add(entries, visual_path, _file(safe_path(package, *visual_path), visual["package_sha256"],
                                            upload_images[visual["stored_filename"]]["size_bytes"]))
        for name, entry in entries.items():
            _add(full, ("chatgpt_packages", folder, *name.rstrip("/").split("/")), entry, directory=name.endswith("/"))
        result[folder + ".zip"] = entries
    readme = ("RECORA full lecture archive\n\n"
              "Original media: original/audio/ and original/images/.\n"
              "Current exported parts: generated/<export_run_id>/audio_parts/.\n"
              "Lecture manifests: manifest.json and manifest.md.\n"
              "Part manifests: part_manifests/; manual-upload contents: chatgpt_packages/.\n"
              "Session snapshot: session.json; alignment/processing/plan/export facts: metadata/.\n\n"
              + ("Normalization skipped: original audio is also the processed master, stored once.\n"
                 if processing["output_source"] == "original" else "Processed master: processed/<processing_run_id>/normalized.m4a.\n")
              + TIMESTAMP_SEMANTICS + "\n")
    _add(full, ("README.txt",), _bytes(readme.encode("utf-8")))
    result["full_archive.zip"] = full
    return result


def export_archives(settings: Settings, session: dict) -> dict:
    plans = archive_entries(settings, session)
    parent = safe_path(settings.data_root, "lectures", session["lecture_id"], "generated", "archives")
    parent.mkdir(exist_ok=True)
    run_id = uuid4().hex
    pending = safe_path(parent, "pending_" + run_id)
    pending.mkdir(exist_ok=False)
    results = []
    for filename, entries in plans.items():
        path = safe_path(pending, filename)
        _write_zip(path, entries)
        results.append({"filename": filename, "size_bytes": path.stat().st_size,
                        "sha256": file_hash(path), "member_count": len(entries)})
    # Retain all sources, and refuse publication if they changed during any ZIP.
    for entries in plans.values():
        for entry in entries.values():
            if isinstance(entry.source, Path):
                _verify_media(entry.source, entry.sha256, entry.size)
    final = safe_path(parent, run_id)
    pending.rename(final)
    event("archive_generation", lecture_id=session["lecture_id"], run_id=run_id,
          status="completed", archive_count=len(results))
    directory = f"generated/archives/{run_id}"
    return {"lecture_id": session["lecture_id"], "run_id": run_id, "directory": directory,
            "archives": [{**record, "path": f"{directory}/{record['filename']}"} for record in results]}
