from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch
import wave
import zipfile

from fastapi.testclient import TestClient

from app.demo import Limits, create_demo, exclusive_storage, remove_tree
from app.demo_media import MIB, MediaBudget, media_budget, run_media
from app.demo_sample import make_diagram
from app.storage import UploadError


def recording(seconds=2):
    buffer = BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "uncompressed"))
        writer.writeframes(b"\x80\x02\x80\x02\x80\xfd\x80\xfd" * (seconds * 2000))
    return buffer.getvalue()


def upload_start(client, audio, photos=(), filename="exercise.wav"):
    files = [(filename, len(audio), "application/octet-stream"),
             *[(f"diagram-{index}.png", len(photo), "image/png") for index, photo in enumerate(photos)]]
    return client.post("/api/uploads", json={
        "course_name": "Practice exercise", "lecture_date": "2025-04-03",
        "files": [{"filename": name, "content_type": mime, "size_bytes": size} for name, size, mime in files],
    })


def stage(client, audio, photos=()):
    started = upload_start(client, audio, photos)
    assert started.status_code == 201, started.text
    upload_id = started.json()["upload_id"]
    chunk_size = started.json()["chunk_bytes"]
    for index, data in enumerate((audio, *photos)):
        for offset in range(0, len(data), chunk_size):
            chunk = data[offset:offset + chunk_size]
            end = offset + len(chunk) - 1
            put = client.put(f"/api/uploads/{upload_id}/files/{index}", content=chunk, headers={
                "content-type": "application/octet-stream", "content-range": f"bytes {offset}-{end}/{len(data)}",
                "x-chunk-sha256": sha256(chunk).hexdigest(),
            })
            assert put.status_code == 200, put.text
    return upload_id


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required")
class PublicDemoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.limits = Limits(self.root, secure_cookie=False)

    def client(self, **changes):
        application = create_demo(replace(self.limits, **changes))
        client = self.enterContext(TestClient(application))
        self.assertEqual(client.get("/ready").status_code, 200)
        return client

    def prepare(self, client, lecture_id):
        base = f"/api/lectures/{lecture_id}"
        for action, field in (("normalize", "audio_processing"), ("plan-segments", "audio_segmentation"),
                              ("export-parts", "audio_exports")):
            response = client.post(f"{base}/{action}")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()[field]["success"], response.json()[field].get("error"))
            repeated = client.post(f"{base}/{action}")
            self.assertEqual(response.json()[field], repeated.json()[field])
        response = client.post(f"{base}/prepare-results")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "ready")
        self.assertEqual(response.json(), client.post(f"{base}/prepare-results").json())
        return response.json()

    def test_sample_archives_and_owner_isolation(self):
        client = self.client()
        sample = client.post("/api/demo/sample")
        self.assertEqual(sample.status_code, 201, sample.text)
        self.assertIn("HttpOnly", sample.headers["set-cookie"])
        self.assertIn("SameSite=strict", sample.headers["set-cookie"])
        session = sample.json()
        lecture_id = session["lecture_id"]
        self.assertEqual(session["course_name"], "Wave Basics")
        self.assertEqual(session["visual_timeline"]["visuals"][0]["global_seconds"], 7)
        result = self.prepare(client, lecture_id)
        part_url = result["parts"][0]["downloads"]["zip"]["url"]
        full_url = result["full_archive"]["url"]
        part = client.get(part_url)
        with zipfile.ZipFile(BytesIO(part.content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("manifest.json", archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["parts"][0]["included_visuals"][0]["global_seconds"], 7)
            self.assertTrue(any(name.endswith(".png") for name in archive.namelist()))
        with zipfile.ZipFile(BytesIO(client.get(full_url).content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("original/audio/wave-exercise.wav", archive.namelist())
            self.assertIn("manifest.json", archive.namelist())
        self.assertEqual(client.get(part_url, headers={"Range": "bytes=0-3"}).status_code, 206)
        self.assertEqual(client.get(part_url, headers={"Range": "bytes=0-3,5-8"}).status_code, 416)
        stranger = TestClient(client.app)
        self.addCleanup(stranger.close)
        self.assertEqual(upload_start(stranger, recording()).status_code, 201)
        for url in (part_url, full_url, f"/lectures/{lecture_id}", f"/api/lectures/{lecture_id}",
                    f"/api/lectures/{lecture_id}/results", f"/api/uploads/{lecture_id}"):
            self.assertEqual(stranger.get(url).status_code, 404)
        self.assertEqual(stranger.post(f"/api/lectures/{lecture_id}/normalize").status_code, 404)
        self.assertEqual(client.post(f"/api/lectures/{lecture_id}/export-archives").status_code, 404)
        self.assertEqual(client.get("/api/system/status").status_code, 404)
        self.assertEqual(client.get("/static/%2e%2e/demo.py").status_code, 404)
        self.assertEqual(client.delete("/api/demo/session").status_code, 200)
        self.assertEqual(client.get(full_url).status_code, 404)
        self.assertEqual(len(list(self.root.glob("*/[a-f0-9]" + "?" * 31))), 1)

    def test_real_audio_only_and_audio_with_images(self):
        client = self.client()
        for photos in ((), (self.photo(),)):
            data = recording()
            upload_id = stage(client, data, photos)
            final = client.post(f"/api/uploads/{upload_id}/finalize")
            self.assertEqual(final.status_code, 200, final.text)
            self.assertEqual(final.json()["uploaded_files"]["audio"]["sha256"], sha256(data).hexdigest())
            self.assertEqual(len(final.json()["uploaded_files"]["images"]), len(photos))
            result = self.prepare(client, upload_id)
            self.assertEqual(len(result["parts"]), 1)
            self.assertEqual(client.delete("/api/demo/session").status_code, 200)

    def photo(self):
        path = self.root / "diagram.png"
        make_diagram(path)
        return path.read_bytes()

    def test_long_recording_preserves_overlap_and_visual_times(self):
        client = self.client()
        from PIL import Image

        image = BytesIO()
        diagram = Image.new("RGB", (80, 80), "white")
        exif = Image.Exif()
        exif[36867] = "2025:04:03 10:25:03"
        exif[36881] = "+00:00"
        diagram.save(image, format="PNG", exif=exif)
        audio = compact_wav(1507, pause=True)
        lecture_id = stage(client, audio, (image.getvalue(),))
        self.assertEqual(client.post(f"/api/uploads/{lecture_id}/finalize").status_code, 200)
        response = client.patch(f"/api/lectures/{lecture_id}/audio-start-time",
                                json={"time": "10:00:00", "timezone_offset": "+00:00"})
        self.assertEqual(response.status_code, 200, response.text)
        result = self.prepare(client, lecture_id)
        url = result["full_archive"]["url"]
        with zipfile.ZipFile(BytesIO(client.get(url).content)) as archive:
            self.assertIsNone(archive.testzip())
            manifest = json.loads(archive.read("manifest.json"))
            segments = manifest["parts"]
            self.assertEqual(len(segments), 2)
            self.assertAlmostEqual(segments[0]["nominal_end_seconds"], 1500, delta=0.5)
            self.assertAlmostEqual(segments[0]["global_end_seconds"] - segments[1]["global_start_seconds"], 5)
            self.assertFalse(manifest["segmentation_summary"]["silence_removed"])
            first, second = (part["included_visuals"][0] for part in segments)
            self.assertEqual(first["global_seconds"], 1503)
            self.assertEqual(first["global_seconds"], second["global_seconds"])
            self.assertAlmostEqual(second["local_seconds"], 3, delta=0.5)
            self.assertFalse(first["is_primary"])
            self.assertTrue(second["is_primary"])

    def test_validation_and_body_limits(self):
        client = self.client(audio_bytes=65536, audio_seconds=2, photo_bytes=300, photos_bytes=400)
        self.assertEqual(upload_start(client, b"x", filename="unsupported.ogg").status_code, 415)
        self.assertEqual(upload_start(client, b"x" * 65537).status_code, 413)
        self.assertEqual(upload_start(client, recording(), (b"x" * 230, b"y" * 230)).status_code, 413)
        self.assertEqual(upload_start(client, recording(), (b"x",) * 7).status_code, 413)
        self.assertEqual(client.post("/api/uploads", content=b"x" * 8193).status_code, 413)
        self.assertEqual(client.post("/api/lectures", content=b"").status_code, 404)
        for audio, photos, expected in ((b"invalid wav", (), 415), (recording(3), (), 413),
                                         (recording(), (b"invalid image",), 415)):
            if len(audio) > 65536:
                # A valid compact WAV above the duration limit stays within the upload byte limit.
                audio = compact_wav(3)
            upload_id = stage(client, audio, photos)
            response = client.post(f"/api/uploads/{upload_id}/finalize")
            self.assertEqual(response.status_code, expected, response.text)
            self.assertEqual(client.get(f"/api/uploads/{upload_id}").status_code, 404)

    def test_concurrency_timeout_and_expiry_protect_active_work(self):
        client = self.client(retention_seconds=2, sweep_seconds=1)
        other = TestClient(client.app)
        self.addCleanup(other.close)
        first = stage(client, recording())
        second = stage(other, recording())
        entered, release = Event(), Event()

        def wait_then_timeout(*_args, **_options):
            entered.set()
            release.wait(8)
            raise subprocess.TimeoutExpired("ffprobe", 1)

        with patch("app.audio.run_media", side_effect=wait_then_timeout), ThreadPoolExecutor() as executor:
            request = executor.submit(client.post, f"/api/uploads/{first}/finalize")
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(other.post(f"/api/uploads/{second}/finalize").status_code, 409)
                self.assertEqual(client.post(f"/api/uploads/{first}/finalize").status_code, 409)
                self.assertEqual(client.delete("/api/demo/session").status_code, 409)
                sleep(2.1)
                self.assertEqual(client.get(f"/api/uploads/{first}").status_code, 404)
                self.assertTrue(any(self.root.glob(f"*/**/uploads/{first}")))
            finally:
                release.set()
            response = request.result(3)
            self.assertEqual(response.status_code, 408, response.text)
        until = monotonic() + 3
        while any(self.root.glob("*/[a-f0-9]" + "?" * 31)) and monotonic() < until:
            sleep(0.1)
        self.assertEqual(list(self.root.glob("*/[a-f0-9]" + "?" * 31)), [])

    def test_session_creation_capacity_rate_and_csrf(self):
        client = self.client(sessions_per_minute=1, max_sessions=1)
        allowed = "http://testserver"
        response = client.post("/api/demo/sample", headers={"origin": "https://example.invalid"})
        self.assertEqual(response.status_code, 403)
        first = client.post("/api/demo/sample", headers={"origin": allowed})
        self.assertEqual(first.status_code, 201)
        second = TestClient(client.app)
        self.addCleanup(second.close)
        self.assertEqual(second.post("/api/demo/sample").status_code, 429)
        self.assertEqual(client.delete("/api/demo/session", headers={"sec-fetch-site": "same-site"}).status_code, 403)

    def test_secure_cookie_and_storage_admission(self):
        application = create_demo(replace(self.limits, secure_cookie=True, session_bytes=128 * MIB))
        client = self.enterContext(TestClient(application, base_url="https://testserver"))
        sample = client.post("/api/demo/sample")
        self.assertEqual(sample.status_code, 201, sample.text)
        cookie = sample.headers["set-cookie"]
        for attribute in ("__Host-recora=", "Secure", "HttpOnly", "SameSite=strict", "Path=/"):
            self.assertIn(attribute, cookie)
        visitor = next(iter(application.state.demo.sessions.values()))
        with (visitor.settings.data_root / "reserved-test-space").open("wb") as file:
            file.truncate(112 * MIB)
        lecture = sample.json()["lecture_id"]
        response = client.post(f"/api/lectures/{lecture}/normalize")
        self.assertEqual(response.status_code, 507)
        self.assertIn("storage budget", response.json()["detail"])
        self.assertEqual(client.delete("/api/demo/session").status_code, 200)
        self.assertFalse(visitor.settings.data_root.exists())

    def test_startup_removes_interrupted_uploads(self):
        application = create_demo(self.limits)
        with TestClient(application) as client:
            interrupted = stage(client, recording())
            cookie = client.cookies.get("recora_local")
            self.assertTrue(any(self.root.glob(f"*/**/uploads/{interrupted}")))
        with TestClient(create_demo(self.limits)) as client:
            self.assertFalse(any(self.root.glob(f"*/**/uploads/{interrupted}")))
            self.assertEqual(client.get(f"/api/uploads/{interrupted}", headers={
                "cookie": f"recora_local={cookie}",
            }).status_code, 404)


def compact_wav(seconds, *, pause=False):
    buffer = BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setparams((1, 1, 8000, 0, "NONE", "uncompressed"))
        tone = b"\x80\x9f\x80\x61" * 2000
        if pause:
            writer.writeframes(tone * 1498 + b"\x80" * (8000 * 4) + tone * (seconds - 1502))
        else:
            writer.writeframes(tone * seconds)
    return buffer.getvalue()


class BoundaryTests(unittest.TestCase):
    def test_storage_cannot_be_shared_between_workers(self):
        with TemporaryDirectory() as temp, exclusive_storage(Path(temp)):
            with self.assertRaises(OSError), exclusive_storage(Path(temp)):
                self.fail("Two workers opened the same storage")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    def test_tool_wall_timeout_kills_real_process(self):
        started = monotonic()
        marker = media_budget.set(MediaBudget(started + 0.5, 2))
        try:
            command = [shutil.which("ffmpeg"), "-v", "error", "-re", "-f", "lavfi", "-i", "anullsrc",
                       "-t", "20", "-f", "null", "-"]
            with self.assertRaises(subprocess.TimeoutExpired):
                run_media(command, timeout=10)
            self.assertLess(monotonic() - started, 5)
        finally:
            media_budget.reset(marker)

    def test_cleanup_refuses_links_and_preserves_target(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            owned = base / "owned"
            owned.mkdir()
            external = base / "external"
            external.write_text("keep", encoding="utf-8")
            try:
                (owned / "link").symlink_to(external)
            except OSError:
                self.skipTest("Symlinks are unavailable on this runner")
            with self.assertRaises(UploadError):
                remove_tree(owned)
            self.assertEqual(external.read_text(encoding="utf-8"), "keep")
