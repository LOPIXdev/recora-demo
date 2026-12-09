import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import pillow_heif

from app.images import normalize_capture_time, read_image_metadata


def image_bytes(format="JPEG", tags=None):
    """Generate actual nested EXIF, as used by cameras, rather than mock tags."""
    exif = Image.Exif()
    if tags:
        exif[34665] = tags
    image = Image.new("RGB", (8, 6), "white")
    stream = io.BytesIO()
    if format == "HEIF":
        pillow_heif.from_pillow(image).save(stream, exif=exif.tobytes())
    else:
        image.save(stream, format=format, exif=exif)
    return stream.getvalue()


class ImageMetadataTests(unittest.TestCase):
    def read(self, payload, filename="board.jpg"):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / filename
            path.write_bytes(payload)
            before = path.stat().st_mtime_ns
            record = read_image_metadata(path, {
                "filename": filename, "original_filename": "Board!.JPG",
                "size_bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
            }, "img_001")
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(path.stat().st_mtime_ns, before)
            self.assertTrue(record["integrity_verified"])
            return record

    def test_jpeg_datetime_original_nested_ifd_and_priority(self):
        record = self.read(image_bytes(tags={36867: "2026:09:28 10:13:34", 36868: "2025:01:01 01:00:00"}))
        self.assertTrue(record["parse_success"])
        self.assertEqual(record["capture_time_local"], "2026-09-28T10:13:34")
        self.assertEqual(record["capture_time_source"], "DateTimeOriginal")
        self.assertEqual((record["width"], record["height"]), (8, 6))
        self.assertEqual(record["image_format"], "JPEG")
        self.assertEqual(record["original_filename"], "Board!.JPG")
        self.assertFalse(record["timezone_known"])
        self.assertIsNone(record["capture_time_aware"])
        self.assertIsNone(record["file_modification_fallback"])

    def test_jpeg_missing_and_png_without_exif(self):
        for format, filename in (("JPEG", "board.jpg"), ("PNG", "board.png")):
            with self.subTest(format=format):
                record = self.read(image_bytes(format), filename)
                self.assertTrue(record["parse_success"])
                self.assertEqual(record["metadata_status"], "missing")
                self.assertTrue(record["manual_timing_required"])
                self.assertIsNone(record["capture_time"])
                self.assertFalse(record["file_modification_fallback"]["usable_as_capture_time"])

    def test_malformed_exif_time(self):
        for value in ("nonsense", "2026:02:30 10:00:00", "2026:09:28 25:00:00"):
            record = self.read(image_bytes(tags={36867: value}))
            self.assertEqual(record["metadata_status"], "invalid")
            self.assertEqual(record["raw_metadata"]["DateTimeOriginal"], value)
            self.assertIsNone(record["capture_time"])
            self.assertTrue(record["manual_timing_required"])

    def test_png_with_exif(self):
        record = self.read(image_bytes("PNG", {36867: "2026:09:28 10:13:34"}), "board.png")
        self.assertEqual(record["image_format"], "PNG")
        self.assertEqual(record["capture_time_local"], "2026-09-28T10:13:34")

    def test_truncated_exif_does_not_reject_image(self):
        stream = io.BytesIO()
        Image.new("RGB", (8, 6)).save(stream, "JPEG", exif=b"Exif\x00\x00broken")
        record = self.read(stream.getvalue())
        self.assertEqual(record["metadata_status"], "failed")
        self.assertTrue(record["manual_timing_required"])
        self.assertIsNone(record["capture_time"])

    def test_offsets_and_subseconds(self):
        for offset in ("+03:00", "-04:30", "+00:00"):
            record = self.read(image_bytes(tags={36867: "2026:09:28 10:13:34", 36881: offset, 37521: "123"}))
            self.assertEqual(record["capture_time_local"], "2026-09-28T10:13:34.123000")
            self.assertEqual(record["capture_time_aware"], record["capture_time_local"] + offset)
            self.assertTrue(record["timezone_known"])
        for offset in ("+24:00", "+03:60", "Europe/Istanbul", "bad"):
            record = self.read(image_bytes(tags={36867: "2026:09:28 10:13:34", 36881: offset}))
            self.assertFalse(record["timezone_known"])
            self.assertIsNone(record["timezone_offset"])
            self.assertIn("Invalid OffsetTimeOriginal", " ".join(record["warnings"]))

    def test_digitized_fallback_uses_only_matching_offset(self):
        record = self.read(image_bytes(tags={36867: "bad", 36868: "2026:09:28 10:00:00", 36881: "+03:00"}))
        self.assertEqual(record["capture_time_source"], "DateTimeDigitized")
        self.assertFalse(record["timezone_known"])
        self.assertIn("fallback", " ".join(record["warnings"]))
        record = normalize_capture_time({"DateTimeDigitized": "2026:09:28 10:00:00", "OffsetTimeDigitized": "-02:00"})
        self.assertTrue(record["timezone_known"])

    def test_general_datetime_is_diagnostic_only(self):
        record = normalize_capture_time({"DateTime": "2026:09:28 10:00:00", "OffsetTime": "+03:00"})
        self.assertIsNone(record["capture_time"])
        self.assertTrue(record["manual_timing_required"])

    def test_heic_and_heif_real_metadata_without_pixel_decoding(self):
        payload = image_bytes("HEIF", {36867: "2026:09:28 10:13:34", 36881: "+03:00"})
        for filename in ("photo.heic", "photo.heif"):
            with patch("pillow_heif.heif.BaseImage.load", side_effect=AssertionError("Must not decode pixels")):
                record = self.read(payload, filename)
            self.assertTrue(record["parse_success"], record)
            self.assertEqual(record["capture_time"], "2026-09-28T10:13:34+03:00")
            self.assertEqual(record["metadata_reader"], "pillow-heif")
            self.assertEqual((record["width"], record["height"]), (8, 6))

    def test_corrupt_image_and_library_errors_do_not_escape(self):
        record = self.read(b"not an image")
        self.assertEqual(record["metadata_status"], "failed")
        self.assertFalse(record["parse_success"])
        with patch("app.images.Image.open", side_effect=RuntimeError("private path")):
            record = self.read(image_bytes())
        self.assertNotIn("private path", str(record))

    def test_tampered_original_fails_integrity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.jpg"
            payload = image_bytes()
            path.write_bytes(payload)
            record = read_image_metadata(path, {"filename": path.name, "size_bytes": len(payload), "sha256": "0" * 64}, "img_001")
            self.assertFalse(record["integrity_verified"])
            self.assertEqual(record["metadata_status"], "failed")
            self.assertEqual(path.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
