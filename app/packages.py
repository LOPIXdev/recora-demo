"""Verified byte-copy packages for manual upload; no network or archive creation."""

from copy import deepcopy
import hashlib
import re
import shutil
from pathlib import Path
from uuid import uuid4

from app.config import Settings
from app.exports import part_download, read_export
from app.manifests import build_manifest, render_manifest_md, serialize_manifest
from app.normalization import file_hash
from app.storage import LECTURE_ID, UploadError, safe_path, sanitize_filename


def visual_filename(visual: dict, number: int) -> str:
    """Lecture-wide chronological numbering; overlaps use the same name in each part."""
    time = visual["global_time"].replace(":", "h", 1).replace(":", "m", 1) + "s"
    name = sanitize_filename(visual["stored_filename"])
    prefix = f"V{number:03d}_{time}_"
    filename = prefix + name
    # Generated directories have long IDs. Keep the package leaf short enough
    # for ordinary Windows paths; the full stored/original name stays in metadata.
    if len(filename.encode("utf-16-le")) // 2 > 50:
        filename = prefix + f"visual_{hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]}{Path(name).suffix}"
    return filename


def _verify_media(path: Path, digest: str, size: int) -> None:
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(size) is not int or size <= 0):
        raise UploadError(409, "Package source integrity metadata is invalid.")
    if not path.is_file() or path.stat().st_size != size or file_hash(path) != digest:
        raise UploadError(409, "Package media is missing, empty, or differs from accepted bytes.")


def _copy_verified(source: Path, target: Path, digest: str, size: int) -> None:
    _verify_media(source, digest, size)
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
    _verify_media(target, digest, size)
    _verify_media(source, digest, size)


def _verify_tree(root: Path, documents: dict, media: dict) -> None:
    """Check exact file/dir sets, serialized manifest agreement, and every media hash."""
    expected_files = set(documents) | set(media)
    expected_dirs = set()
    for names in expected_files:
        for length in range(1, len(names)):
            expected_dirs.add(names[:length])
    # Empty visuals directories are a required part of zero-visual packages.
    expected_dirs.update((names[0], "visuals") for names in documents)
    actual_files, actual_dirs = set(), set()

    def walk(directory, prefix=()):
        for entry in directory.iterdir():
            names = (*prefix, entry.name)
            checked = safe_path(root, *names)
            if checked.is_dir():
                actual_dirs.add(names)
                walk(checked, names)
            elif checked.is_file():
                actual_files.add(names)
            else:
                raise UploadError(409, "Unexpected package filesystem entry.")

    walk(root)
    if actual_files != expected_files or actual_dirs != expected_dirs:
        raise UploadError(409, "Package contains missing or extra files/directories; assembly refused.")
    for names, content in documents.items():
        if safe_path(root, *names).read_bytes() != content:
            raise UploadError(409, "Package manifest differs from current source facts.")
    for names, (_, digest, size) in media.items():
        _verify_media(safe_path(root, *names), digest, size)


def assemble_packages(settings: Settings, session: dict) -> dict:
    lecture_id = session.get("lecture_id", "")
    if not isinstance(lecture_id, str) or not LECTURE_ID.fullmatch(lecture_id):
        raise UploadError(503, "Invalid lecture storage identifier.")
    manifest = build_manifest(session)
    exports = session["audio_exports"]
    if read_export(settings, lecture_id, exports["run_id"]) != exports:
        raise UploadError(409, "Saved audio export differs from current session metadata.")
    uploaded = {image["filename"]: image for image in session["uploaded_files"]["images"]}
    # Stable names across all parts, including a shared overlap visual. No ID changes.
    unique = {}
    for part in manifest["parts"]:
        for visual in part["included_visuals"]:
            unique.setdefault(visual["visual_id"], visual)
    ordered = sorted(unique.values(), key=lambda visual: visual["global_seconds"])
    names = {visual["visual_id"]: visual_filename(visual, number)
             for number, visual in enumerate(ordered, 1)}
    documents, media = {}, {}
    for part in manifest["parts"]:
        index = part["part_index"]
        folder = f"part_{index:02d}"
        document = deepcopy(manifest)
        document.update(scope={"kind": "part", "part_index": index}, package_layout_version=1)
        document["parts"] = [deepcopy(part)]
        packaged_part = document["parts"][0]
        source, _ = part_download(settings, lecture_id, exports["run_id"], index)
        record = exports["parts"][index - 1]
        audio_name = "audio" + source.suffix
        packaged_part.update(package_audio_filename=audio_name, package_audio_sha256=record["sha256"])
        media[(folder, audio_name)] = (source, record["sha256"], record["size_bytes"])
        for visual in packaged_part["included_visuals"]:
            stored = visual["stored_filename"]
            record = uploaded.get(stored)
            if record is None:
                raise UploadError(409, "Included visual has no accepted upload integrity record.")
            source = safe_path(settings.data_root, "lectures", lecture_id, "original", "images", stored)
            _verify_media(source, record.get("sha256"), record.get("size_bytes"))
            filename = names[visual["visual_id"]]
            visual.update(package_filename=f"visuals/{filename}", package_sha256=record["sha256"])
            media[(folder, "visuals", filename)] = (source, record["sha256"], record["size_bytes"])
        documents[(folder, "manifest.json")] = serialize_manifest(document).encode("utf-8")
        documents[(folder, "manifest.md")] = render_manifest_md(document).encode("utf-8")
    digest = hashlib.sha256()
    for names, content in documents.items():
        digest.update("/".join(names).encode("utf-8") + b"\0" + content + b"\0")
    package_id = digest.hexdigest()
    generated = safe_path(settings.data_root, "lectures", lecture_id, "generated")
    final = safe_path(generated, package_id)
    if final.exists():
        _verify_tree(safe_path(final, "chatgpt_packages"), documents, media)
    else:
        pending = safe_path(generated, f"packages_pending_{uuid4().hex}")
        pending.mkdir(exist_ok=False)
        root = safe_path(pending, "chatgpt_packages")
        root.mkdir()
        for part in manifest["parts"]:
            safe_path(root, f"part_{part['part_index']:02d}", "visuals").mkdir(parents=True)
        for names, (source, digest, size) in media.items():
            _copy_verified(source, safe_path(root, *names), digest, size)
        for names, content in documents.items():
            with safe_path(root, *names).open("xb") as stream:
                stream.write(content)
        _verify_tree(root, documents, media)
        # Check accepted sources once more before publishing the complete set.
        for source, digest, size in media.values():
            _verify_media(source, digest, size)
        pending.rename(final)
    relative = f"generated/{package_id}/chatgpt_packages"
    return {"lecture_id": lecture_id, "package_id": package_id, "copy_method": "byte_copy",
            "directory": relative, "parts": [f"{relative}/part_{part['part_index']:02d}" for part in manifest["parts"]]}
