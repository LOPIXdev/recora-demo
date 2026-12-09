import asyncio
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import Settings, load_settings
from app.main import create_app
from app.storage import SessionWriter, UploadError
from app.uploads import receive_lecture


def wav_bytes():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x01\x02\x03" * 100)
    return stream.getvalue()


AUDIO = wav_bytes()
IMAGE = b"\x89PNG\r\n\x1a\nunchanged original image bytes\x00\xff"
FIELDS = {"course_name": "Physics", "lecture_date": "2026-09-28"}


def multipart(filename="lecture.wav", mime="audio/wav", include_audio=True):
    # Build raw multipart bodies to exercise unsafe names without client-side
    # filename normalization. Do not escape the raw Windows backslashes.
    body = b""
    for name, value in FIELDS.items():
        body += f'--recora-test\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    if include_audio:
        body += f'--recora-test\r\nContent-Disposition: form-data; name="audio"; filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
        body += AUDIO + b"\r\n"
    return body + b"--recora-test--\r\n"


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.settings = Settings(data_root=self.root / "data")
        self.client = self.enterContext(TestClient(create_app(self.settings)))

    def post(self, files=None, fields=None, client=None):
        return (client or self.client).post(
            "/api/lectures", data=FIELDS if fields is None else fields,
            files=files if files is not None else [("audio", ("lecture.wav", AUDIO, "audio/wav"))],
        )

    def jobs(self):
        return list((self.settings.data_root / "lectures").iterdir())

    def test_audio_only_preserves_bytes_and_records_session(self):
        with patch("app.audio.shutil.which", return_value=None):
            response = self.post()
        self.assertEqual(response.status_code, 201, response.text)
        session = response.json()
        self.assertRegex(session["lecture_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(session["schema_version"], 1)
        self.assertEqual(session["processing_status"], "probe_failed")
        self.assertEqual(session["media_validation"], "failed")
        self.assertEqual(session["audio_probe"]["status"], "failed")
        self.assertIn("ffprobe was not found", session["errors"][0])
        self.assertEqual(session["uploaded_image_filenames"], [])
        self.assertIn("+00:00", session["created_at"])
        job = self.settings.data_root / "lectures" / session["lecture_id"]
        self.assertEqual((job / "original/audio/lecture.wav").read_bytes(), AUDIO)
        self.assertTrue((job / "original/images").is_dir())
        self.assertEqual(json.loads((job / "session.json").read_text(encoding="utf-8")), session)
        summary = session["uploaded_files"]["audio"]
        self.assertEqual(summary["size_bytes"], len(AUDIO))
        self.assertEqual(summary["sha256"], hashlib.sha256(AUDIO).hexdigest())
        self.assertNotIn(str(self.root), response.text)

    def test_audio_and_multiple_images(self):
        files = [("audio", ("lecture.wav", AUDIO, "audio/wav"))]
        for name, mime in (("slide.png", "image/png"), ("board.JPG", "image/jpeg"),
                           ("photo.heic", "image/heic"), ("photo.heif", "image/heif")):
            files.append(("images", (name, IMAGE, mime)))
        response = self.post(files)
        self.assertEqual(response.status_code, 201, response.text)
        session = response.json()
        self.assertEqual(session["uploaded_image_filenames"], ["slide.png", "board.jpg", "photo.heic", "photo.heif"])
        for image in session["uploaded_files"]["images"]:
            path = self.settings.data_root / "lectures" / session["lecture_id"] / "original/images" / image["filename"]
            self.assertEqual(path.read_bytes(), IMAGE)
            self.assertEqual(image["sha256"], hashlib.sha256(IMAGE).hexdigest())

    def test_missing_audio(self):
        response = self.client.post("/api/lectures", content=multipart(include_audio=False),
                                    headers={"Content-Type": "multipart/form-data; boundary=recora-test"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.jobs(), [])

    def test_image_metadata_persists_original_names_collisions_and_failures(self):
        from test_images import image_bytes

        payload = image_bytes(tags={36867: "2026:09:28 10:13:34", 36881: "+03:00"})
        response = self.post([
            ("audio", ("lecture.wav", AUDIO, "audio/wav")),
            ("images", ("Board!.JPG", payload, "image/jpeg")),
            ("images", ("Board!.JPG", payload, "image/jpeg")),
            ("images", ("broken.png", IMAGE, "image/png")),
        ])
        self.assertEqual(response.status_code, 201, response.text)
        session = response.json()
        records = session["image_metadata"]
        self.assertEqual([r["image_id"] for r in records], ["img_001", "img_002", "img_003"])
        self.assertEqual(records[0]["original_filename"], "Board!.JPG")
        self.assertEqual(records[0]["stored_filename"], "Board_.jpg")
        self.assertEqual(records[1]["stored_filename"], "Board__2.jpg")
        self.assertEqual(records[0]["capture_time"], "2026-09-28T10:13:34+03:00")
        self.assertEqual(records[2]["metadata_status"], "failed")
        self.assertEqual(self.client.get(f'/api/lectures/{session["lecture_id"]}').json(), session)
        job = self.settings.data_root / "lectures" / session["lecture_id"]
        for record in records[:2]:
            self.assertEqual((job / "original/images" / record["stored_filename"]).read_bytes(), payload)

    def test_missing_metadata_and_duplicate_fields(self):
        for fields in ({"course_name": "Physics"}, {"lecture_date": "2026-09-28"},
                       {**FIELDS, "course_name": " "}, {**FIELDS, "course_name": "x" * 201},
                       {**FIELDS, "course_name": "Physics\x00"}, {**FIELDS, "course_name": ["a", "b"]}):
            with self.subTest(fields=fields):
                self.assertEqual(self.post(fields=fields).status_code, 422)
                self.assertEqual(self.jobs(), [])

    def test_supported_audio_extensions(self):
        for name, mime in (("lecture.m4a", "audio/mp4"), ("lecture.mp3", "audio/mpeg"),
                           ("lecture.aac", "audio/aac"), ("lecture.wav", "application/octet-stream")):
            with self.subTest(name=name):
                # Probe failure does not revoke upload acceptance.
                response = self.post([("audio", (name, AUDIO, mime))])
                self.assertEqual(response.status_code, 201, response.text)

    def test_unsupported_extensions_and_mime(self):
        for name, mime in (("lecture.exe", "application/octet-stream"), ("lecture.flac", "audio/flac"),
                           ("lecture.wav", "text/html"), ("lecture.mp3", "image/png")):
            with self.subTest(name=name, mime=mime):
                response = self.post([("audio", (name, AUDIO, mime))])
                self.assertEqual(response.status_code, 415)
                self.assertEqual(self.jobs(), [])
        for name, mime in (("slide.svg", "image/svg+xml"), ("slide.png", "text/html")):
            response = self.post([("audio", ("lecture.wav", AUDIO, "audio/wav")), ("images", (name, IMAGE, mime))])
            self.assertEqual(response.status_code, 415)
            self.assertEqual(self.jobs(), [])

    def test_path_traversal_and_windows_names_are_rejected(self):
        names = ("../evil.wav", "..\\evil.wav", "C:\\temp\\evil.wav", "C:evil.wav",
                 "\\\\server\\share\\evil.wav", "/tmp/evil.wav", "%2e%2e%2fevil.wav",
                 "lecture.wav:stream", "CON.wav", "aux.wav", "COM1.wav", "LPT¹.wav")
        for name in names:
            with self.subTest(name=name):
                response = self.client.post("/api/lectures", content=multipart(filename=name),
                                            headers={"Content-Type": "multipart/form-data; boundary=recora-test"})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.jobs(), [])

    def test_duplicate_and_sanitized_image_names_do_not_overwrite(self):
        files = [("audio", ("lecture?.wav", AUDIO, "audio/wav"))]
        for name, content in (("slide?.png", b"first"), ("slide*.png", b"second"), ("SLIDE_.PNG", b"third")):
            files.append(("images", (name, content, "image/png")))
        response = self.post(files)
        self.assertEqual(response.status_code, 201, response.text)
        session = response.json()
        self.assertEqual(session["original_audio_filename"], "lecture_.wav")
        self.assertEqual(session["uploaded_image_filenames"], ["slide_.png", "slide__2.png", "SLIDE__3.png"])
        job = self.settings.data_root / "lectures" / session["lecture_id"]
        for name, content in zip(session["uploaded_image_filenames"], (b"first", b"second", b"third")):
            self.assertEqual((job / "original/images" / name).read_bytes(), content)

    def test_duplicate_audio_and_empty_files_are_rejected(self):
        audio_file = ("audio", ("lecture.wav", AUDIO, "audio/wav"))
        for files in ([audio_file, audio_file], [("audio", ("empty.wav", b"", "audio/wav"))],
                      [audio_file, ("images", ("empty.png", b"", "image/png"))]):
            with self.subTest(files=files):
                self.assertEqual(self.post(files).status_code, 422)
                self.assertEqual(self.jobs(), [])

    def test_malformed_date(self):
        for value in ("2026-02-30", "28/09/2026", "20260928", "2026-9-28", "", "2026-09-28T12:00:00"):
            with self.subTest(value=value):
                self.assertEqual(self.post(fields={**FIELDS, "lecture_date": value}).status_code, 422)
                self.assertEqual(self.jobs(), [])

    def test_retrieval_and_distinct_identifiers(self):
        first, second = self.post().json(), self.post().json()
        self.assertNotEqual(first["lecture_id"], second["lecture_id"])
        response = self.client.get(f'/api/lectures/{first["lecture_id"]}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), first)
        self.assertEqual(self.client.get("/api/lectures/" + "0" * 32).status_code, 404)
        self.assertEqual(self.client.get("/api/lectures/not-an-id").status_code, 404)

    def test_configurable_file_count_and_total_limits(self):
        for override, files in (
            ({"max_audio_bytes": 10}, None),
            ({"max_image_bytes": 2}, [("audio", ("lecture.wav", AUDIO, "audio/wav")), ("images", ("slide.png", IMAGE, "image/png"))]),
            ({"max_images": 0}, [("audio", ("lecture.wav", AUDIO, "audio/wav")), ("images", ("slide.png", IMAGE, "image/png"))]),
            ({"max_upload_bytes": 10}, None),
        ):
            with self.subTest(override=override):
                with TestClient(create_app(replace(self.settings, **override))) as client:
                    self.assertEqual(self.post(files=files, client=client).status_code, 413)
                self.assertEqual(self.jobs(), [])

    def test_limit_configuration_validation(self):
        config = self.root / "config.local.json"
        for values in ({"max_audio_bytes": 0}, {"max_image_bytes": -1}, {"max_images": -1},
                       {"max_upload_bytes": True}, {"max_audio_bytes": "1024"},
                       {"upload_chunk_bytes": 1024}, {"upload_chunk_bytes": 32 * 1024 * 1024}):
            config.write_text(json.dumps(values), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_settings(self.root)
        config.write_text('{"max_images": 0, "max_audio_bytes": 1234}', encoding="utf-8")
        settings = load_settings(self.root)
        self.assertEqual(settings.max_images, 0)
        self.assertEqual(settings.max_audio_bytes, 1234)

    def request_stream(self, chunks):
        iterator = iter(chunks)

        async def receive():
            value = next(iterator)
            if isinstance(value, BaseException):
                raise value
            return value

        return Request({"type": "http", "method": "POST", "path": "/api/lectures",
                        "headers": [(b"content-type", b"multipart/form-data; boundary=recora-test")]}, receive)

    def test_fragmented_multipart_without_content_length(self):
        body = multipart()
        chunks = [{"type": "http.request", "body": body[i:i + 7], "more_body": True}
                  for i in range(0, len(body), 7)]
        chunks.append({"type": "http.request", "body": b"", "more_body": False})
        session = asyncio.run(receive_lecture(self.request_stream(chunks), self.settings))
        job = self.settings.data_root / "lectures" / session["lecture_id"]
        self.assertEqual((job / "original/audio/lecture.wav").read_bytes(), AUDIO)

    def test_streamed_total_limit_cannot_be_bypassed_without_content_length(self):
        chunks = [{"type": "http.request", "body": multipart(), "more_body": False}]
        with self.assertRaises(UploadError) as error:
            asyncio.run(receive_lecture(self.request_stream(chunks), replace(self.settings, max_upload_bytes=10)))
        self.assertEqual(error.exception.status_code, 413)
        self.assertEqual(self.jobs(), [])

    def test_disconnect_cancel_and_truncated_body_cleanup(self):
        for tail in ({"type": "http.disconnect"}, asyncio.CancelledError()):
            chunks = [{"type": "http.request", "body": multipart()[:-100], "more_body": True}, tail]
            with self.assertRaises((UploadError, asyncio.CancelledError)):
                asyncio.run(receive_lecture(self.request_stream(chunks), self.settings))
            self.assertEqual(self.jobs(), [])
        response = self.client.post("/api/lectures", content=multipart()[:-10],
                                    headers={"Content-Type": "multipart/form-data; boundary=recora-test"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.jobs(), [])

    def test_failed_write_and_id_collision_preserve_existing_lecture(self):
        session = self.post().json()
        job = self.settings.data_root / "lectures" / session["lecture_id"]
        snapshot = {str(path.relative_to(job)): path.read_bytes() for path in job.rglob("*") if path.is_file()}
        with patch("app.storage.SessionWriter.write_file", side_effect=OSError("private path")):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private path", response.text)
        self.assertEqual(self.jobs(), [job])
        with patch("app.storage.uuid4", return_value=SimpleNamespace(hex=session["lecture_id"])):
            self.assertEqual(self.post().status_code, 409)
        self.assertEqual(snapshot, {str(path.relative_to(job)): path.read_bytes() for path in job.rglob("*") if path.is_file()})

    def test_failure_after_audio_was_written_cleans_only_new_job(self):
        existing = self.post().json()
        original_write = SessionWriter.write_file

        def fail_image_write(writer, data):
            if writer.kind == "images":
                raise OSError("simulated disk failure")
            return original_write(writer, data)

        files = [("audio", ("lecture.wav", AUDIO, "audio/wav")), ("images", ("slide.png", IMAGE, "image/png"))]
        with patch("app.storage.SessionWriter.write_file", new=fail_image_write):
            self.assertEqual(self.post(files).status_code, 503)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.client.get(f'/api/lectures/{existing["lecture_id"]}').json(), existing)

    def test_cleanup_refuses_links_and_keeps_outside_files(self):
        writer = SessionWriter(self.settings)
        outside = self.root / "outside"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        try:
            (writer.path / "original/images/link").symlink_to(outside, target_is_directory=True)
        except OSError:
            writer.abort()
            self.skipTest("Creating directory symlinks is not permitted on this host.")
        with self.assertRaises(UploadError):
            writer.abort()
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertTrue(writer.path.exists())

    def test_incomplete_jobs_are_not_retrievable(self):
        writer = SessionWriter(self.settings)
        try:
            self.assertEqual(self.client.get(f"/api/lectures/{writer.lecture_id}").status_code, 404)
        finally:
            writer.abort()

    def test_malformed_request_headers_are_rejected(self):
        for headers, expected in (
            ({"Content-Type": "application/json"}, 415),
            ({"Content-Type": "multipart/form-data"}, 400),
            ({"Content-Type": "multipart/form-data; boundary=recora-test", "Content-Encoding": "gzip"}, 415),
            ({"Content-Type": "multipart/form-data; boundary=recora-test", "Content-Length": "invalid"}, 400),
        ):
            with self.subTest(headers=headers):
                response = self.client.post("/api/lectures", content=multipart(), headers=headers)
                self.assertEqual(response.status_code, expected)
                self.assertEqual(self.jobs(), [])

    def test_unsafe_lectures_link_rejects_upload_without_outside_writes(self):
        outside = self.root / "outside"
        outside.mkdir()
        lectures = self.settings.data_root / "lectures"
        lectures.rmdir()
        try:
            lectures.symlink_to(outside, target_is_directory=True)
        except OSError:
            lectures.mkdir()
            self.skipTest("Creating directory symlinks is not permitted on this host.")
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(list(outside.iterdir()), [])

    def test_corrupt_or_linked_metadata_is_not_exposed(self):
        session = self.post().json()
        metadata = self.settings.data_root / "lectures" / session["lecture_id"] / "session.json"
        metadata.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.client.get(f'/api/lectures/{session["lecture_id"]}').status_code, 503)
        metadata.unlink()
        private = self.root / "private.json"
        private.write_text('{"secret":"private"}', encoding="utf-8")
        try:
            metadata.symlink_to(private)
        except OSError:
            self.skipTest("Creating symlinks is not permitted on this host.")
        response = self.client.get(f'/api/lectures/{session["lecture_id"]}')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret", response.text)


if __name__ == "__main__":
    unittest.main()
