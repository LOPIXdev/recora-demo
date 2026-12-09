"""Generate original, fictional teaching materials for the live demo."""

from array import array
from math import pi, sin
from pathlib import Path
import sys
import wave

from PIL import Image, ImageDraw

from app.resumable_uploads import create_upload, finalize_upload
from app.storage import safe_path, save_audio_start_time


COURSE = "Wave Basics"
LECTURE_DATE = "2025-04-03"


def create_sample(settings, validate):
    temp = safe_path(settings.data_root, "sample")
    temp.mkdir(exist_ok=False)
    audio, photo = temp / "wave-exercise.wav", temp / "wave-diagram.png"
    try:
        make_audio(audio)
        make_diagram(photo)
        files = [{"filename": file.name, "size_bytes": file.stat().st_size, "content_type": content_type}
                 for file, content_type in ((audio, "audio/wav"), (photo, "image/png"))]
        status = create_upload(settings, COURSE, LECTURE_DATE, files)
        upload_id = status["upload_id"]
        stage = safe_path(settings.data_root, "uploads", upload_id)
        # Use the same staged file layout as resumable uploads with server-owned bytes.
        from app.resumable_uploads import _read, _save
        from app.normalization import file_hash
        upload = _read(settings, upload_id)
        for index, (file, record) in enumerate(zip((audio, photo), upload["files"], strict=True)):
            record["first_chunk_sha256"] = file_hash(file)
            record["offset"] = record["size_bytes"]
            file.rename(stage / f"part_{index:03d}")
        _save(settings, upload)
        finalize_upload(settings, upload_id, validate=validate)
        return save_audio_start_time(settings, upload_id, "10:00:00", None, "+00:00")
    finally:
        audio.unlink(missing_ok=True)
        photo.unlink(missing_ok=True)
        temp.rmdir()


def make_audio(path: Path):
    rate = 16000
    samples = array("h")
    for frequency in (220, 440, 660):
        for index in range(rate * 6):
            time = index / rate
            envelope = min(1, time * 5, max(0, (4.5 - time) * 5))
            samples.append(round(2400 * envelope * sin(2 * pi * frequency * time)))
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as recording:
        recording.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        recording.writeframes(samples.tobytes())


def make_diagram(path: Path):
    diagram = Image.new("RGB", (720, 420), "#f5f3ec")
    pen = ImageDraw.Draw(diagram)
    ink = "#233e32"
    pen.text((48, 40), "WAVE BASICS", fill=ink, font_size=32)
    pen.text((48, 90), "Frequency counts cycles per second.", fill=ink, font_size=22)
    for cycles, center in ((2, 185), (5, 290)):
        pen.line((48, center, 668, center), fill="#9caea1", width=2)
        pen.line([(x, center - 33 * sin((x - 48) * 2 * pi * cycles / 620))
                  for x in range(48, 669)], fill=ink, width=4)
    pen.text((48, 355), "Same time span, different frequencies.", fill=ink, font_size=21)
    exif = Image.Exif()
    exif[36867] = f"{LECTURE_DATE.replace('-', ':')} 10:00:07"
    exif[36881] = "+00:00"
    diagram.save(path, exif=exif)
