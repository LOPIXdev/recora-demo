"""Read-only image headers/EXIF. No pixel decoding, timing alignment, or conversion."""

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
import warnings

from PIL import Image
import pillow_heif


TAGS = {
    36867: "DateTimeOriginal", 36868: "DateTimeDigitized",
    36881: "OffsetTimeOriginal", 36882: "OffsetTimeDigitized",
    37521: "SubSecTimeOriginal", 37522: "SubSecTimeDigitized",
    306: "DateTime", 36880: "OffsetTime",
}


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text(value) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value)[:1024].rstrip("\x00").strip()


def _validate_exif_header(data: bytes | None) -> None:
    if not data:
        return
    body = data[6:] if data.startswith(b"Exif\x00\x00") else data
    if len(body) < 8 or body[:4] not in {b"II*\x00", b"MM\x00*"}:
        raise ValueError("Malformed EXIF TIFF header")


def normalize_capture_time(raw: dict) -> dict:
    """Keep wall time separate from any explicitly recorded UTC offset."""
    result = {"capture_time": None, "capture_time_local": None,
              "capture_time_aware": None, "capture_time_source": None,
              "timezone_offset": None, "timezone_known": False,
              "timestamp_kind": "missing", "manual_timing_required": True,
              "metadata_status": "missing", "warnings": []}
    notes = result["warnings"]
    for name, offset_name, subsec_name in (
        ("DateTimeOriginal", "OffsetTimeOriginal", "SubSecTimeOriginal"),
        ("DateTimeDigitized", "OffsetTimeDigitized", "SubSecTimeDigitized"),
    ):
        value = raw.get(name)
        if not value:
            continue
        try:
            if not re.fullmatch(r"\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2}", value):
                raise ValueError
            local = datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
        except ValueError:
            notes.append(f"Invalid {name}; raw value retained in raw_metadata.")
            result["metadata_status"] = "invalid"
            continue
        subsec = raw.get(subsec_name)
        if subsec:
            if re.fullmatch(r"\d{1,9}", subsec):
                local = local.replace(microsecond=int((subsec + "000000")[:6]))
                if len(subsec) > 6:
                    notes.append("Subsecond precision truncated to microseconds; raw value retained.")
            else:
                notes.append(f"Invalid {subsec_name}; ignored.")
        offset = raw.get(offset_name)
        aware = None
        if offset:
            match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", offset)
            if match and int(match[2]) <= 23 and int(match[3]) <= 59:
                minutes = (int(match[2]) * 60 + int(match[3])) * (1 if match[1] == "+" else -1)
                aware = local.replace(tzinfo=timezone(timedelta(minutes=minutes)))
                result.update(timezone_offset=offset, timezone_known=True)
            else:
                notes.append(f"Invalid {offset_name}; timezone remains unknown.")
        if aware is None:
            notes.append("Timezone unknown; capture time is local wall-clock time only.")
        if name == "DateTimeDigitized":
            notes.append("DateTimeDigitized fallback used; digitization time may differ from capture time.")
        result.update(capture_time=(aware or local).isoformat(),
                      capture_time_local=local.isoformat(),
                      capture_time_aware=aware.isoformat() if aware else None,
                      capture_time_source=name,
                      timestamp_kind="timezone_aware" if aware else "timezone_unknown_local",
                      manual_timing_required=False, metadata_status="ok")
        return result
    notes.append("No valid capture time; manual timing required.")
    return result


def read_image_metadata(path: Path, uploaded: dict, image_id: str) -> dict:
    """Parser failures are per-image diagnostics and never reject saved uploads."""
    record = {"image_id": image_id, "filename": uploaded["filename"],
              "original_filename": uploaded.get("original_filename"),
              "stored_filename": uploaded["filename"], "size_bytes": uploaded["size_bytes"],
              "image_format": None, "width": None, "height": None,
              "metadata_reader": None, "raw_metadata": {}, "parse_success": False,
              "file_modification_fallback": None, "integrity_verified": False}
    notes = []
    raw = {}
    failed = False
    try:
        if path.stat().st_size != uploaded["size_bytes"] or _hash(path) != uploaded["sha256"]:
            raise ValueError("Original integrity mismatch")
        # Native codec parsing opens the container lazily; never access .data,
        # load(), thumbnails, or the Pillow HEIF plugin's orientation conversion.
        with warnings.catch_warnings(record=True) as parser_warnings:
            warnings.simplefilter("always")
            with path.open("rb") as stream:
                if path.suffix.lower() in {".heic", ".heif"}:
                    mime = pillow_heif.get_file_mimetype(stream)
                    if mime not in {"image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"}:
                        raise ValueError("Unsupported HEIF container")
                    stream.seek(0)
                    container = pillow_heif.open_heif(stream)
                    record.update(image_format="HEIC" if "heic" in mime else "HEIF",
                                  width=container.size[0], height=container.size[1],
                                  metadata_reader="pillow-heif")
                    exif = Image.Exif()
                    if container.info.get("exif"):
                        _validate_exif_header(container.info["exif"])
                        exif.load(container.info["exif"])
                else:
                    with Image.open(stream, formats=("JPEG", "PNG")) as image:
                        record.update(image_format=image.format, width=image.width,
                                      height=image.height, metadata_reader="Pillow")
                        _validate_exif_header(image.info.get("exif"))
                        exif = image.getexif()
                        # Read the nested EXIF IFD while the file remains open.
                        values = dict(exif)
                        values.update(exif.get_ifd(34665))
                        raw = {name: _text(values[tag]) for tag, name in TAGS.items() if tag in values}
                if record["metadata_reader"] == "pillow-heif":
                    values = dict(exif)
                    values.update(exif.get_ifd(34665))
                    raw = {name: _text(values[tag]) for tag, name in TAGS.items() if tag in values}
            if parser_warnings:
                notes.append("Image parser reported a metadata/header warning; inspect the source image.")
        record["parse_success"] = True
    except Exception as exc:
        # Native/library errors may include private paths. Expose only the class.
        failed = True
        notes.append(f"Image metadata parsing failed ({type(exc).__name__}); original retained.")
    record.update(normalize_capture_time(raw))
    record["raw_metadata"] = raw
    record["warnings"] = notes + record["warnings"]
    try:
        record["integrity_verified"] = (
            path.stat().st_size == uploaded["size_bytes"] and _hash(path) == uploaded["sha256"])
        if record["capture_time"] is None:
            record["file_modification_fallback"] = {
                "timestamp": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
                "source": "stored_file_mtime", "is_fallback": True,
                "usable_as_capture_time": False,
            }
            record["warnings"].append("Stored-file mtime is an upload/storage fallback signal, not capture time.")
    except (OSError, ValueError, OverflowError):
        record["integrity_verified"] = False
    if not record["integrity_verified"]:
        failed = True
        record["warnings"].append("Original image integrity check failed.")
    if failed:
        record.update(metadata_status="failed", parse_success=False, manual_timing_required=True)
    return record
