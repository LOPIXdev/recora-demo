"""Media restrictions activated for public requests only."""

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from time import monotonic
import subprocess


MIB = 1024 * 1024
MEDIA_OUTPUT_BYTES = 64 * MIB
MEDIA_ALLOCATION_BYTES = 32 * MIB
DIAGNOSTIC_BYTES = MIB
AUDIO_FORMATS = {".wav": "wav", ".mp3": "mp3", ".m4a": "mov", ".aac": "aac"}


@dataclass(frozen=True)
class MediaBudget:
    deadline: float
    max_seconds: int


media_budget: ContextVar[MediaBudget | None] = ContextVar("media_budget", default=None)


def run_media(args, **options):
    budget = media_budget.get()
    if budget is None:
        return subprocess.run(args, **options)

    timeout = min(options["timeout"], budget.deadline - monotonic())
    if timeout <= 0:
        raise subprocess.TimeoutExpired(args, options["timeout"])

    command = [args[0], "-max_alloc", str(MEDIA_ALLOCATION_BYTES), *args[1:]]
    if "-i" in command:
        position = command.index("-i")
        command[position:position] = ["-threads", "1", "-max_streams", "2"]
    if options.get("stderr") is not None or "-progress" in command:
        # All engine encodes and analyses have exactly one output.
        command[3:3] = ["-filter_threads", "1", "-filter_complex_threads", "1"]
        output = command[-1]
        if output != "-":
            command[-1:-1] = ["-threads", "1", "-fs", str(MEDIA_OUTPUT_BYTES)]
        if "-t" not in command:
            command[-1:-1] = ["-t", str(budget.max_seconds + 1)]

    stdout, stderr = bytearray(), bytearray()
    with subprocess.Popen(
        command, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=options.get("creationflags", 0),
    ) as process:
        def drain(pipe, buffer):
            while block := pipe.read(65536):
                buffer.extend(block)
                if len(buffer) > DIAGNOSTIC_BYTES:
                    if process.poll() is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    break

        readers = [Thread(target=drain, args=(pipe, buffer), daemon=True)
                   for pipe, buffer in ((process.stdout, stdout), (process.stderr, stderr))]
        for reader in readers:
            reader.start()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        finally:
            for reader in readers:
                reader.join()

    if options.get("stderr") is not None:
        options["stderr"].write(stderr[:DIAGNOSTIC_BYTES])
    if max(len(stdout), len(stderr)) > DIAGNOSTIC_BYTES:
        raise ValueError("Media tool returned excessive diagnostics.")
    if options.get("text"):
        return subprocess.CompletedProcess(command, process.returncode,
                                           stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace"))
    return subprocess.CompletedProcess(command, process.returncode, bytes(stdout), bytes(stderr))


def validate_staged(settings, files, root: Path, max_seconds: int):
    """Reject misleading containers, overlong streams and invalid pictures before publication."""
    from PIL import Image
    from app.audio import probe_local_media
    from app.normalization import _executable, _input_args
    from app.storage import UploadError, safe_path

    path = safe_path(root, "part_000")
    try:
        media = probe_local_media(settings, path)
        duration = media["duration_seconds"]
        if any((media[key] or 0) > max_seconds + 0.000001 for key in
               ("duration_seconds", "container_duration_seconds", "stream_duration_seconds", "time_base_duration_seconds")):
            raise UploadError(413, "The recording exceeds the demo duration limit. Try a shorter recording or the sample.")
        codec = media["audio_codec"]
        expected = AUDIO_FORMATS[Path(files[0]["filename"]).suffix]
        allowed = {"mov": {"aac", "alac"}, "mp3": {"mp3"}, "aac": {"aac"},
                   "wav": {"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8"}}
        if (not duration or any("disagree" in note for note in media["warnings"])
                or expected not in (media["container_format"] or "").split(",")
                or codec not in allowed[expected] or media["stream_count"] != 1
                or not 8000 <= (media["sample_rate"] or 0) <= 48000 or media["channels"] not in {1, 2}):
            raise ValueError("Unsupported recording properties.")
        command = [_executable(settings.ffmpeg_path), "-hide_banner", "-nostdin", "-nostats", "-v", "error",
                   "-xerror", "-progress", "pipe:1", *_input_args(path, media),
                   "-af", "asetpts=PTS-STARTPTS", "-t", str(max_seconds + 1), "-f", "null", "-"]
        decoded = run_media(command, timeout=60, text=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        times = [int(line.split("=", 1)[1]) for line in decoded.stdout.splitlines()
                 if line.startswith("out_time_us=") and line.split("=", 1)[1].isdecimal()]
        if decoded.returncode or not times or max(times) <= 0:
            raise ValueError("The recording did not decode successfully.")
        decoded_seconds = max(times) / 1_000_000
        if decoded_seconds > max_seconds + 0.1:
            raise UploadError(413, "The recording exceeds the demo duration limit. Try a shorter recording or the sample.")
        if abs(decoded_seconds - duration) > max(1.0, duration * 0.02):
            raise ValueError("Audio timeline differs from the reported duration.")
    except subprocess.TimeoutExpired as exc:
        raise UploadError(408, "Media validation timed out. Try a shorter recording or the sample.") from exc
    except (ValueError, OSError) as exc:
        raise UploadError(415, "Use a valid mono or stereo M4A, MP3, WAV or AAC recording at 8–48 kHz.") from exc

    for index, record in enumerate(files[1:], 1):
        image_path = safe_path(root, f"part_{index:03d}")
        format_name = "PNG" if Path(record["filename"]).suffix == ".png" else "JPEG"
        try:
            with Image.open(image_path, formats=(format_name,)) as image:
                if image.width * image.height > 16_000_000 or image.n_frames != 1:
                    raise ValueError("Image dimensions or frame count exceed demo limits.")
                image.verify()
            # verify() alone does not check JPEG entropy data.
            with Image.open(image_path, formats=(format_name,)) as image:
                image.load()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise UploadError(415, "Use single-frame JPG or PNG photos up to 16 megapixels.") from exc
