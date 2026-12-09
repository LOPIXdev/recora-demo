import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import Settings
from app.main import create_app
from app.resumable_uploads import CHUNK_BYTES, put_chunk
from app.storage import UploadError
from test_uploads import AUDIO, IMAGE


FAILED_PROBE = {"status": "failed", "success": False, "media_metadata": None,
                "error": "Fixture media"}


class ResumableUploadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(data_root=Path(directory.name) / "data")
        self.client = self.enterContext(TestClient(create_app(self.settings)))

    def create(self, size=len(AUDIO), images=()):
        files = [{"filename": "lecture.wav", "content_type": "audio/wav", "size_bytes": size}]
        files.extend({"filename": name, "content_type": "image/png", "size_bytes": len(IMAGE)}
                     for name in images)
        response = self.client.post("/api/uploads", json={"course_name": "Physics",
            "lecture_date": "2026-09-28", "files": files})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["upload_id"]

    def chunk(self, upload_id, index, data, start, total, digest=None):
        return self.client.put(f"/api/uploads/{upload_id}/files/{index}", content=data,
            headers={"Content-Type": "application/octet-stream",
                     "Content-Range": f"bytes {start}-{start + len(data) - 1}/{total}",
                     "X-Chunk-SHA256": digest or hashlib.sha256(data).hexdigest()})

    def test_small_upload_many_images_finalization_and_duplicate_submit(self):
        names = [f"photo_{i:02d}.png" for i in range(12)]
        upload_id = self.create(images=names)
        self.client.app.state.upload_lock.acquire()
        try:
            self.assertEqual(self.chunk(upload_id, 0, AUDIO, 0, len(AUDIO)).status_code, 409)
            self.assertEqual(self.client.post(f"/api/uploads/{upload_id}/finalize").status_code, 409)
        finally:
            self.client.app.state.upload_lock.release()
        self.assertEqual(self.client.post(f"/api/uploads/{upload_id}/finalize").status_code, 409)
        self.assertEqual(list((self.settings.data_root / "lectures").glob("*/session.json")), [])
        self.assertEqual(self.chunk(upload_id, 0, AUDIO, 0, len(AUDIO)).status_code, 200)
        for index in range(1, 13):
            self.assertEqual(self.chunk(upload_id, index, IMAGE, 0, len(IMAGE)).status_code, 200)
        with patch("app.resumable_uploads.probe_audio", return_value=FAILED_PROBE):
            response = self.client.post(f"/api/uploads/{upload_id}/finalize")
        self.assertEqual(response.status_code, 200, response.text)
        session = response.json()
        self.assertEqual(session["lecture_id"], upload_id)
        self.assertEqual(session["uploaded_image_filenames"], names)
        self.assertEqual(session["uploaded_files"]["audio"]["sha256"], hashlib.sha256(AUDIO).hexdigest())
        root = self.settings.data_root / "lectures" / upload_id / "original"
        self.assertEqual((root / "audio/lecture.wav").read_bytes(), AUDIO)
        for name in names:
            self.assertEqual((root / "images" / name).read_bytes(), IMAGE)
        self.assertEqual(self.client.get(f"/api/uploads/{upload_id}").json()["status"], "finalized")
        self.assertEqual(self.client.post(f"/api/uploads/{upload_id}/finalize").json(), session)
        self.assertEqual(len(list((self.settings.data_root / "lectures").glob("*/session.json"))), 1)

    def test_wrong_range_size_digest_and_interrupted_chunk_can_retry(self):
        upload_id = self.create()
        url = f"/api/uploads/{upload_id}/files/0"
        self.assertEqual(self.chunk(upload_id, 0, AUDIO, 1, len(AUDIO)).status_code, 409)
        self.assertEqual(self.client.put(url, content=AUDIO,
            headers={"Content-Type": "application/octet-stream",
                     "Content-Range": f"bytes 0-{len(AUDIO)}/{len(AUDIO)}",
                     "X-Chunk-SHA256": hashlib.sha256(AUDIO).hexdigest()}).status_code, 409)
        self.assertEqual(self.chunk(upload_id, 0, AUDIO, 0, len(AUDIO), "0" * 64).status_code, 422)
        self.assertEqual(self.client.get(f"/api/uploads/{upload_id}").json()["files"][0]["offset"], 0)
        self.assertEqual(list((self.settings.data_root / "lectures").glob("*/session.json")), [])

        calls = 0
        async def receive():
            nonlocal calls
            calls += 1
            return ({"type": "http.request", "body": AUDIO[:10], "more_body": True} if calls == 1
                    else {"type": "http.disconnect"})
        headers = [(b"content-type", b"application/octet-stream"),
                   (b"content-range", f"bytes 0-{len(AUDIO) - 1}/{len(AUDIO)}".encode()),
                   (b"x-chunk-sha256", hashlib.sha256(AUDIO).hexdigest().encode())]
        request = Request({"type": "http", "method": "PUT", "headers": headers}, receive)
        with self.assertRaises(UploadError):
            asyncio.run(put_chunk(self.settings, upload_id, 0, request))
        staged = self.settings.data_root / "uploads" / upload_id / "part_000"
        self.assertEqual(staged.stat().st_size, 0)
        self.assertEqual(self.chunk(upload_id, 0, AUDIO, 0, len(AUDIO)).status_code, 200)
        self.assertEqual(self.chunk(upload_id, 0, AUDIO, 0, len(AUDIO)).status_code, 409)

    def test_declared_limits_and_actual_chunk_length_are_enforced(self):
        limited = replace(self.settings, max_audio_bytes=len(AUDIO) - 1)
        with TestClient(create_app(limited)) as client:
            response = client.post("/api/uploads", json={"course_name": "Physics",
                "lecture_date": "2026-09-28", "files": [{"filename": "lecture.wav",
                "content_type": "audio/wav", "size_bytes": len(AUDIO)}]})
            self.assertEqual(response.status_code, 413)
        upload_id = self.create()
        response = self.client.put(f"/api/uploads/{upload_id}/files/0", content=AUDIO[:10],
            headers={"Content-Type": "application/octet-stream",
                     "Content-Range": f"bytes 0-{len(AUDIO) - 1}/{len(AUDIO)}",
                     "X-Chunk-SHA256": hashlib.sha256(AUDIO).hexdigest()})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get(f"/api/uploads/{upload_id}").json()["files"][0]["offset"], 0)
        self.assertFalse((self.settings.data_root / "lectures" / upload_id).exists())
        smaller_chunks = replace(self.settings, upload_chunk_bytes=64 * 1024)
        with TestClient(create_app(smaller_chunks)) as client:
            self.assertEqual(client.get(f"/api/uploads/{upload_id}").json()["chunk_bytes"], 64 * 1024)

    def test_restart_truncates_uncommitted_bytes_and_resumes(self):
        size = CHUNK_BYTES + len(AUDIO)
        upload_id = self.create(size=size)
        staged = self.settings.data_root / "uploads" / upload_id / "part_000"
        first = b"A" * CHUNK_BYTES
        self.assertEqual(self.chunk(upload_id, 0, first, 0, size).status_code, 200)
        with staged.open("ab") as stream:
            stream.write(AUDIO[:37])
        with TestClient(create_app(self.settings)) as restarted:
            self.assertEqual(staged.stat().st_size, CHUNK_BYTES)
            status = restarted.get(f"/api/uploads/{upload_id}").json()
            self.assertEqual(status["status"], "interrupted")
            self.assertEqual(status["files"][0]["offset"], CHUNK_BYTES)
            response = restarted.put(f"/api/uploads/{upload_id}/files/0", content=AUDIO,
                headers={"Content-Type": "application/octet-stream",
                         "Content-Range": f"bytes {CHUNK_BYTES}-{size - 1}/{size}",
                         "X-Chunk-SHA256": hashlib.sha256(AUDIO).hexdigest()})
            self.assertEqual(response.status_code, 200, response.text)
            with patch("app.resumable_uploads.probe_audio", return_value=FAILED_PROBE):
                final = restarted.post(f"/api/uploads/{upload_id}/finalize")
            self.assertEqual(final.status_code, 200, final.text)
            self.assertEqual(final.json()["uploaded_files"]["audio"]["size_bytes"], size)
            self.assertEqual(final.json()["uploaded_files"]["audio"]["sha256"],
                             hashlib.sha256(first + AUDIO).hexdigest())

    def test_audio_above_100_mb_uses_bounded_requests_and_final_hash(self):
        size = 100 * 1024 * 1024 + 1
        upload_id = self.create(size=size)
        piece = b"L" * CHUNK_BYTES
        expected = hashlib.sha256()
        for start in range(0, size, CHUNK_BYTES):
            data = piece[:min(CHUNK_BYTES, size - start)]
            expected.update(data)
            response = self.chunk(upload_id, 0, data, start, size)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["files"][0]["offset"], start + len(data))
        with patch("app.resumable_uploads.probe_audio", return_value=FAILED_PROBE):
            final = self.client.post(f"/api/uploads/{upload_id}/finalize")
        self.assertEqual(final.status_code, 200, final.text)
        self.assertEqual(final.json()["uploaded_files"]["audio"]["size_bytes"], size)
        self.assertEqual(final.json()["uploaded_files"]["audio"]["sha256"], expected.hexdigest())
        self.assertEqual((self.settings.data_root / "lectures" / upload_id /
                          "original/audio/lecture.wav").stat().st_size, size)

    def test_long_turkish_and_duplicate_filenames_preserve_distinct_originals(self):
        long_audio = "K" * 220 + "_İstanbul.wav"
        image_name = "Görsel_İstanbul.JPG"
        response = self.client.post("/api/uploads", json={"course_name": "Fizik",
            "lecture_date": "2026-09-28", "files": [
                {"filename": long_audio, "content_type": "audio/wav", "size_bytes": len(AUDIO)},
                *({"filename": image_name, "content_type": "image/jpeg", "size_bytes": len(IMAGE)}
                  for _ in range(2)),
            ]})
        self.assertEqual(response.status_code, 201, response.text)
        upload_id = response.json()["upload_id"]
        self.assertEqual(self.chunk(upload_id, 0, AUDIO, 0, len(AUDIO)).status_code, 200)
        for index in (1, 2):
            self.assertEqual(self.chunk(upload_id, index, IMAGE, 0, len(IMAGE)).status_code, 200)
        with patch("app.resumable_uploads.probe_audio", return_value=FAILED_PROBE):
            final = self.client.post(f"/api/uploads/{upload_id}/finalize")
        self.assertEqual(final.status_code, 200, final.text)
        session = final.json()
        self.assertEqual(session["original_audio_filename"], "K" * 100 + ".wav")
        self.assertEqual(session["uploaded_image_filenames"],
                         ["Görsel_İstanbul.jpg", "Görsel_İstanbul_2.jpg"])
        self.assertEqual([item["original_filename"] for item in session["uploaded_files"]["images"]],
                         [image_name, image_name])
        original = self.settings.data_root / "lectures" / upload_id / "original"
        self.assertEqual((original / "audio" / session["original_audio_filename"]).read_bytes(), AUDIO)
        for name in session["uploaded_image_filenames"]:
            self.assertEqual((original / "images" / name).read_bytes(), IMAGE)


if __name__ == "__main__":
    unittest.main()
