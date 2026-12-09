"""Bounded multipart ingestion; files stream directly into an owned new job."""

from datetime import date
from email.message import Message
import re

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.config import Settings
from app.audio import probe_audio
from app.logging_setup import event, processing_job
from app.storage import SessionWriter, UploadError, sanitize_filename, save_probe, save_state

CHUNK_BYTES = 64 * 1024
MAX_FIELD_BYTES = 1024
AUDIO_TYPES = {
    ".m4a": {"audio/mp4", "audio/m4a", "audio/x-m4a", "video/mp4"},
    ".mp3": {"audio/mpeg", "audio/mp3", "audio/x-mp3"},
    ".wav": {"audio/wav", "audio/wave", "audio/x-wav", "audio/vnd.wave"},
    ".aac": {"audio/aac", "audio/x-aac"},
}
IMAGE_TYPES = {
    ".jpg": {"image/jpeg"}, ".jpeg": {"image/jpeg"}, ".png": {"image/png"},
    ".heic": {"image/heic", "image/heic-sequence"},
    ".heif": {"image/heif", "image/heif-sequence"},
}


def file_name_and_type(filename: str, content_type: bytes, kind: str) -> tuple[str, str]:
    name = sanitize_filename(filename)
    suffix = name[name.rfind("."):].lower() if "." in name else ""
    types = AUDIO_TYPES if kind == "audio" else IMAGE_TYPES
    if suffix not in types:
        raise UploadError(415, f"Unsupported {kind} file extension.")
    mime = content_type.decode("latin-1").split(";", 1)[0].strip().lower()
    # Browsers may provide no MIME or only a generic binary MIME. These are
    # accepted as unverified originals; technical probing follows acceptance.
    if mime and mime != "application/octet-stream" and mime not in types[suffix]:
        raise UploadError(415, "File MIME type does not match its supported extension.")
    return name, mime or "application/octet-stream"


class LectureMultipart:
    def __init__(self, writer: SessionWriter, boundary: bytes):
        self.writer = writer
        self.fields = {}
        self.parts = 0
        self.complete = False
        callbacks = {"on_" + name: getattr(self, name) for name in (
            "part_begin", "header_field", "header_value", "header_end", "headers_finished",
            "part_data", "part_end", "end",
        )}
        self.parser = MultipartParser(boundary, callbacks, max_header_count=8, max_header_size=4224)

    def part_begin(self):
        self.parts += 1
        if self.parts > 3 + self.writer.settings.max_images:
            raise UploadError(413, "Too many multipart parts.")
        self.headers = {}
        self.header_name = bytearray()
        self.header_value_bytes = bytearray()
        self.value = bytearray()
        self.is_file = False

    def header_field(self, data, start, end):
        self.header_name.extend(data[start:end])

    def header_value(self, data, start, end):
        self.header_value_bytes.extend(data[start:end])

    def header_end(self):
        name = bytes(self.header_name).lower()
        if name in self.headers:
            raise UploadError(400, "Duplicate multipart header.")
        self.headers[name] = bytes(self.header_value_bytes)
        self.header_name.clear()
        self.header_value_bytes.clear()

    def headers_finished(self):
        # The library's parse_options_header strips some Windows paths. Parse
        # disposition independently so raw traversal filenames are rejected.
        message = Message()
        message["content-disposition"] = self.headers.get(b"content-disposition", b"").decode("latin-1")
        params = message.get_params(header="content-disposition", unquote=True) or []
        if not params or params[0][0].lower() != "form-data":
            raise UploadError(400, "Expected multipart form-data disposition.")
        options = {}
        for key, value in params[1:]:
            if key in options or not isinstance(value, str):
                raise UploadError(400, "Invalid multipart disposition parameters.")
            options[key] = value
        self.name = options.get("name")
        if "filename" in options:
            if self.name not in {"audio", "images"}:
                raise UploadError(422, "Files must use the audio or images field.")
            try:
                filename = options["filename"].encode("latin-1").decode("utf-8")
            except UnicodeError as exc:
                raise UploadError(422, "Filenames must use UTF-8.") from exc
            original_filename = filename
            filename, mime = file_name_and_type(filename, self.headers.get(b"content-type", b""), self.name)
            self.writer.begin_file(self.name, filename, mime, original_filename=original_filename)
            self.is_file = True
        elif self.name not in {"course_name", "lecture_date"} or self.name in self.fields:
            raise UploadError(422, "Expected one course_name, one lecture_date, and exactly one audio file.")

    def part_data(self, data, start, end):
        if self.is_file:
            self.writer.write_file(data[start:end])
        else:
            if len(self.value) + end - start > MAX_FIELD_BYTES:
                raise UploadError(413, "Lecture metadata field is too large.")
            self.value.extend(data[start:end])

    def part_end(self):
        if self.is_file:
            self.writer.end_file()
        else:
            try:
                self.fields[self.name] = self.value.decode("utf-8")
            except UnicodeError as exc:
                raise UploadError(422, "Lecture metadata must use UTF-8.") from exc

    def end(self):
        self.complete = True

    def finish(self) -> dict:
        self.parser.finalize()
        if not self.complete:
            raise UploadError(400, "Incomplete multipart upload.")
        if set(self.fields) != {"course_name", "lecture_date"}:
            raise UploadError(422, "course_name and lecture_date are required.")
        course = self.fields["course_name"].strip()
        if (not course or len(course) > 200
                or any(ord(char) < 32 or ord(char) == 127 for char in course)):
            raise UploadError(422, "course_name must contain 1–200 characters without controls.")
        lecture_date = self.fields["lecture_date"]
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", lecture_date):
                raise ValueError
            date.fromisoformat(lecture_date)
        except ValueError as exc:
            raise UploadError(422, "lecture_date must be a valid YYYY-MM-DD date.") from exc
        return self.writer.commit(course, lecture_date)


async def receive_lecture(request: Request, settings: Settings) -> dict:
    content_type = request.headers.get("content-type", "")
    if len(content_type) > 512:
        raise UploadError(400, "Invalid multipart Content-Type.")
    mime, params = parse_options_header(content_type)
    boundary = params.get(b"boundary", b"")
    if mime != b"multipart/form-data":
        raise UploadError(415, "Use multipart/form-data for lecture uploads.")
    if not boundary or len(boundary) > 70 or any(byte < 32 or byte > 126 for byte in boundary):
        raise UploadError(400, "A valid multipart boundary is required.")
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise UploadError(415, "Encoded upload bodies are not supported.")
    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        if not re.fullmatch(r"[0-9]{1,20}", declared_length):
            raise UploadError(400, "Invalid Content-Length.")
        declared_length = int(declared_length)
        if declared_length > settings.max_upload_bytes:
            raise UploadError(413, "Upload exceeds the configured total byte limit.")
    writer = None
    try:
        writer = await run_in_threadpool(SessionWriter, settings)
        upload = LectureMultipart(writer, boundary)
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > settings.max_upload_bytes:
                raise UploadError(413, "Upload exceeds the configured total byte limit.")
            for offset in range(0, len(chunk), CHUNK_BYTES):
                await run_in_threadpool(upload.parser.write, chunk[offset:offset + CHUNK_BYTES])
        if declared_length is not None and received != declared_length:
            raise UploadError(400, "Incomplete upload body.")
        session = await run_in_threadpool(upload.finish)
        event("lecture_upload_accepted", lecture_id=session["lecture_id"])
        with processing_job("probe_audio", session["lecture_id"]) as outcome:
            session = await run_in_threadpool(save_state, settings, session, "probing", operation="probe")
            try:
                probe = await run_in_threadpool(probe_audio, settings, session)
            except Exception:
                await run_in_threadpool(save_probe, settings, session, {
                    "status": "failed", "success": False, "media_metadata": None,
                    "error": "Audio probe failed. Original retained; check local logs and retry."})
                raise
            saved = await run_in_threadpool(save_probe, settings, session, probe)
            outcome.update(success=bool(probe.get("success")), status=probe.get("status", "failed"))
            return saved
    except (FormParserError, ClientDisconnect) as exc:
        raise UploadError(400, "Malformed or interrupted multipart upload.") from exc
    except (OSError, RuntimeError) as exc:
        raise UploadError(503, "Upload storage is unavailable. Check local data configuration and permissions.") from exc
    finally:
        if writer is not None and not writer.committed:
            # Synchronous cleanup also runs if the async request is cancelled.
            # Only the directory exclusively created by this request is owned.
            try:
                writer.abort()
            except OSError as exc:
                raise UploadError(503, "Incomplete upload cleanup failed. Check local storage.") from exc
