"""Small local upload sessions; only finalization publishes a lecture."""

from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from uuid import uuid4

from fastapi import Request
from starlette.requests import ClientDisconnect

from app.audio import probe_audio
from app.config import Settings
from app.logging_setup import event, processing_job
from app.storage import (LECTURE_ID, SessionWriter, UploadError, _check_cleanup_tree,
                         read_session, safe_path, save_probe, save_state)
from app.uploads import file_name_and_type

CHUNK_BYTES = 8 * 1024 * 1024
RANGE = re.compile(r"^bytes (0|[1-9][0-9]*)-(0|[1-9][0-9]*)/(0|[1-9][0-9]*)$")
HASH = re.compile(r"^[0-9a-f]{64}$")


def _root(settings: Settings, upload_id: str) -> Path:
    if not LECTURE_ID.fullmatch(upload_id):
        raise UploadError(404, "Upload session not found.")
    return safe_path(settings.data_root, "uploads", upload_id)


def _save(settings: Settings, upload: dict) -> None:
    root = _root(settings, upload["upload_id"])
    pending = safe_path(root, f"upload_{uuid4().hex}.pending.json")
    try:
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(upload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(safe_path(root, "upload.json"))
    finally:
        pending.unlink(missing_ok=True)


def _read(settings: Settings, upload_id: str) -> dict:
    try:
        value = json.loads(safe_path(_root(settings, upload_id), "upload.json").read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise UploadError(404, "Upload session not found.") from exc
    except (OSError, ValueError) as exc:
        raise UploadError(503, "Upload metadata is unavailable or invalid.") from exc
    if (not isinstance(value, dict) or value.get("upload_id") != upload_id
            or value.get("schema_version") != 1 or not isinstance(value.get("files"), list)
            or not value["files"] or not isinstance(value.get("course_name"), str)
            or not isinstance(value.get("lecture_date"), str)
            or value.get("status") not in {"receiving", "interrupted"}):
        raise UploadError(503, "Upload metadata is invalid.")
    for file in value["files"]:
        if (not isinstance(file, dict) or not isinstance(file.get("filename"), str)
                or not isinstance(file.get("original_filename"), str)
                or not isinstance(file.get("content_type"), str)
                or type(file.get("size_bytes")) is not int or file["size_bytes"] <= 0
                or type(file.get("offset")) is not int or not 0 <= file["offset"] <= file["size_bytes"]
                or (file["offset"] and not HASH.fullmatch(file.get("first_chunk_sha256") or ""))):
            raise UploadError(503, "Upload metadata is invalid.")
    return value


def _view(settings: Settings, upload: dict) -> dict:
    upload_id = upload["upload_id"]
    lecture = safe_path(settings.data_root, "lectures", upload_id, "session.json")
    if lecture.is_file():
        # A crash after commit but before updating upload.json is still complete.
        read_session(settings, upload_id)
        return {"upload_id": upload_id, "status": "finalized", "lecture_id": upload_id,
                "chunk_bytes": settings.upload_chunk_bytes, "files": [{"offset": f["size_bytes"],
                "size_bytes": f["size_bytes"], "first_chunk_sha256": f.get("first_chunk_sha256")}
                for f in upload["files"]]}
    return {"upload_id": upload_id, "status": upload["status"], "lecture_id": None,
            "chunk_bytes": settings.upload_chunk_bytes, "files": [{"offset": f["offset"],
            "size_bytes": f["size_bytes"], "first_chunk_sha256": f.get("first_chunk_sha256")}
            for f in upload["files"]]}


def create_upload(settings: Settings, course_name: str, lecture_date: str, files: list[dict]) -> dict:
    course = course_name.strip()
    if not course or len(course) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in course):
        raise UploadError(422, "course_name must contain 1–200 characters without controls.")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", lecture_date):
            raise ValueError
        date.fromisoformat(lecture_date)
    except ValueError as exc:
        raise UploadError(422, "lecture_date must be a valid YYYY-MM-DD date.") from exc
    if not files or len(files) - 1 > settings.max_images:
        raise UploadError(413, "Too many image files or missing audio.")
    descriptors = []
    total = 0
    for index, file in enumerate(files):
        kind = "audio" if index == 0 else "images"
        try:
            content_type = file["content_type"].encode("ascii")
        except UnicodeError as exc:
            raise UploadError(415, "Unsupported file Content-Type.") from exc
        name, mime = file_name_and_type(file["filename"], content_type, kind)
        size = file["size_bytes"]
        limit = settings.max_audio_bytes if index == 0 else settings.max_image_bytes
        if type(size) is not int or size <= 0 or size > limit:
            raise UploadError(413, f"{kind} file exceeds its configured byte limit.")
        total += size
        if total > settings.max_upload_bytes:
            raise UploadError(413, "Upload exceeds the configured total byte limit.")
        descriptors.append({"filename": name, "original_filename": file["filename"],
                            "content_type": mime, "size_bytes": size, "offset": 0,
                            "first_chunk_sha256": None})
    uploads = safe_path(settings.data_root, "uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        upload_id = uuid4().hex
        root = _root(settings, upload_id)
        if safe_path(settings.data_root, "lectures", upload_id).exists():
            continue
        try:
            root.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        now = datetime.now(timezone.utc).isoformat()
        upload = {"schema_version": 1, "upload_id": upload_id, "course_name": course,
                  "lecture_date": lecture_date, "status": "receiving", "files": descriptors,
                  "created_at": now, "updated_at": now}
        try:
            _save(settings, upload)
        except BaseException:
            _check_cleanup_tree(root)
            shutil.rmtree(root)
            raise
        return _view(settings, upload)
    raise UploadError(409, "Upload identifier collision. Retry upload creation.")


def upload_status(settings: Settings, upload_id: str) -> dict:
    lecture = safe_path(settings.data_root, "lectures", upload_id, "session.json") if LECTURE_ID.fullmatch(upload_id) else None
    if lecture is not None and lecture.is_file():
        read_session(settings, upload_id)
        return {"upload_id": upload_id, "status": "finalized", "lecture_id": upload_id,
                "chunk_bytes": settings.upload_chunk_bytes, "files": []}
    return _view(settings, _read(settings, upload_id))


async def put_chunk(settings: Settings, upload_id: str, index: int, request: Request) -> dict:
    if (request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/octet-stream"
            or request.headers.get("content-encoding", "identity").lower() != "identity"):
        raise UploadError(415, "Chunks must be unencoded application/octet-stream.")
    upload = _read(settings, upload_id)
    if _view(settings, upload)["status"] == "finalized":
        raise UploadError(409, "Lecture is already finalized.")
    if index < 0 or index >= len(upload["files"]):
        raise UploadError(404, "Upload file not found.")
    file = upload["files"][index]
    match = RANGE.fullmatch(request.headers.get("content-range", ""))
    if not match:
        raise UploadError(422, "A valid Content-Range is required.")
    start, end, total = map(int, match.groups())
    length = end - start + 1
    if (start != file["offset"] or total != file["size_bytes"] or length <= 0
            or length > settings.upload_chunk_bytes or end >= total):
        raise UploadError(409, "Chunk range does not match the saved upload offset and size.")
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdecimal() or int(declared) != length):
        raise UploadError(422, "Chunk Content-Length does not match Content-Range.")
    expected_hash = request.headers.get("x-chunk-sha256", "")
    if not HASH.fullmatch(expected_hash):
        raise UploadError(422, "A SHA-256 digest is required for each chunk.")
    path = safe_path(_root(settings, upload_id), f"part_{index:03d}")
    if path.exists() and path.stat().st_size != start:
        raise UploadError(409, "Stored chunk length differs from upload metadata. Reload status.")
    received = 0
    digest = hashlib.sha256()
    try:
        with path.open("r+b" if path.exists() else "xb") as stream:
            stream.seek(start)
            async for data in request.stream():
                received += len(data)
                if received > length:
                    raise UploadError(422, "Chunk body exceeds Content-Range.")
                stream.write(data)
                digest.update(data)
            if received != length or digest.hexdigest() != expected_hash:
                raise UploadError(422, "Chunk size or SHA-256 does not match. Retry this chunk.")
            stream.flush()
            os.fsync(stream.fileno())
        file["offset"] = end + 1
        if start == 0:
            file["first_chunk_sha256"] = expected_hash
        upload["status"] = "receiving"
        upload["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save(settings, upload)
    except (UploadError, ClientDisconnect, OSError) as exc:
        # Metadata still points to start. A retry begins at exactly that byte.
        if path.exists():
            with path.open("r+b") as stream:
                stream.truncate(start)
        if isinstance(exc, ClientDisconnect):
            raise UploadError(400, "Chunk request was interrupted. Retry from saved offset.") from exc
        raise
    return _view(settings, upload)


def finalize_upload(settings: Settings, upload_id: str, validate=None) -> dict:
    if upload_status(settings, upload_id)["status"] == "finalized":
        return read_session(settings, upload_id)
    upload = _read(settings, upload_id)
    if any(file["offset"] != file["size_bytes"] for file in upload["files"]):
        raise UploadError(409, "Upload is incomplete. Resume remaining file chunks first.")
    root = _root(settings, upload_id)
    if validate is not None:
        for index, record in enumerate(upload["files"]):
            path = safe_path(root, f"part_{index:03d}")
            if not path.is_file() or path.stat().st_size != record["size_bytes"]:
                raise UploadError(409, "Staged file size is incomplete. Resume or restart this upload.")
        validate(settings, upload["files"], root)
    writer = SessionWriter(settings, lecture_id=upload_id)
    try:
        for index, record in enumerate(upload["files"]):
            path = safe_path(_root(settings, upload_id), f"part_{index:03d}")
            if not path.is_file() or path.stat().st_size != record["size_bytes"]:
                raise UploadError(409, "Staged file size is incomplete. Resume or restart this upload.")
            kind = "audio" if index == 0 else "images"
            writer.begin_file(kind, record["filename"], record["content_type"],
                              original_filename=record["original_filename"])
            with path.open("rb") as stream:
                while data := stream.read(64 * 1024):
                    writer.write_file(data)
            writer.end_file()
        session = writer.commit(upload["course_name"], upload["lecture_date"])
    finally:
        writer.abort()
    event("lecture_upload_accepted", lecture_id=upload_id)
    with processing_job("probe_audio", upload_id) as outcome:
        session = save_state(settings, session, "probing", operation="probe")
        try:
            probe = probe_audio(settings, session)
        except Exception:
            probe = {"status": "failed", "success": False, "media_metadata": None,
                     "error": "Audio probe failed. Original retained; check local logs and retry."}
        saved = save_probe(settings, session, probe)
        outcome.update(success=bool(probe.get("success")), status=probe.get("status", "failed"))
    # The accepted original is now separate. Staging may be discarded safely.
    root = _root(settings, upload_id)
    try:
        _check_cleanup_tree(root)
        shutil.rmtree(root)
    except (UploadError, OSError) as exc:
        event("processing_failure", lecture_id=upload_id, operation="upload_cleanup",
              error_type=type(exc).__name__)
    return saved


def recover_uploads(settings: Settings) -> None:
    """Reconcile bytes beyond the last durable offset; preserve incomplete work."""
    root = safe_path(settings.data_root, "uploads")
    if not root.is_dir():
        return
    for directory in root.iterdir():
        if not LECTURE_ID.fullmatch(directory.name):
            continue
        try:
            upload = _read(settings, directory.name)
            if _view(settings, upload)["status"] == "finalized":
                _check_cleanup_tree(directory)
                shutil.rmtree(directory)
                continue
            for index, record in enumerate(upload["files"]):
                path = safe_path(directory, f"part_{index:03d}")
                if not path.exists():
                    if record["offset"]:
                        raise UploadError(503, "Staged upload bytes are missing.")
                    continue
                if path.stat().st_size < record["offset"]:
                    raise UploadError(503, "Staged upload bytes are incomplete.")
                if path.stat().st_size > record["offset"]:
                    with path.open("r+b") as stream:
                        stream.truncate(record["offset"])
            upload["status"] = "interrupted"
            _save(settings, upload)
        except (UploadError, OSError) as exc:
            event("processing_failure", lecture_id=directory.name, operation="upload_recovery",
                  error_type=type(exc).__name__)
