"""Local media preparation, verified audio parts, and factual manifest endpoints."""

from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
import logging

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings, load_settings
from app.diagnostics import system_status
from app.logging_setup import event, processing_job
from app.storage import (LECTURE_ID, UploadError, read_session, safe_path, save_probe, save_processing,
                         save_segmentation, save_exports, save_state, TRANSIENT_STATES)
from app.audio import analyze_segmentation
from app.audio import probe_audio
from app.normalization import normalize_audio, file_hash
from app.uploads import receive_lecture
from app.exports import export_audio_parts, part_download
from app.storage import save_audio_start_time, save_visual_clock_offset
from app.clock_offset import MAX_OFFSET_SECONDS
from app.manifests import generate_manifests
from app.storage import START_METADATA_LOCK
from app.packages import assemble_packages
from app.archives import export_archives
from app.results import prepare_results, results_view, download_result
from app.resumable_uploads import create_upload, upload_status, put_chunk, finalize_upload, recover_uploads
from app.storage_cleanup import cleanup_temporary


class AudioStartTimeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    time: str | None = Field(..., description="HH:MM[:SS]; null explicitly clears the effective time", max_length=8)
    date: str | None = Field(None, description="Omit to use lecture_date", max_length=10)
    timezone_offset: str | None = Field(None, description="Explicit UTC offset; omitted means unknown", max_length=6)


class VisualClockOffsetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    visual_clock_offset_seconds: int = Field(..., ge=-MAX_OFFSET_SECONDS, le=MAX_OFFSET_SECONDS,
                                             description="Adjusted photo time = raw photo time + these integer seconds")


class UploadFileSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    filename: str = Field(..., min_length=1, max_length=255)
    content_type: str = Field(..., max_length=128)
    size_bytes: int = Field(..., gt=0)


class UploadSessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    course_name: str = Field(..., min_length=1, max_length=200)
    lecture_date: str = Field(..., min_length=10, max_length=10)
    files: list[UploadFileSpec] = Field(..., min_length=1)


def create_app(settings: Settings | None = None) -> FastAPI:
    def check_readiness(application):
        checks = system_status(application.state.settings)
        failed = {name for name, ready in (
            ("python", checks["python"]["supported"]),
            ("ffmpeg", checks["ffmpeg"]["available"]),
            ("ffprobe", checks["ffprobe"]["available"]),
            ("data", checks["data"]["writable"]),
        ) if not ready}
        previous = getattr(application.state, "failed_dependencies", set())
        for name in sorted(failed - previous):
            event("critical_dependency_failure", level=logging.ERROR, dependency=name)
        application.state.failed_dependencies = failed
        return checks

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.settings = settings if settings is not None else load_settings()
        # Keep diagnostics reachable even when data permissions need attention.
        checks = check_readiness(application)
        event("startup", host=application.state.settings.host, port=application.state.settings.port,
              status=checks["status"])
        application.state.processing_lock = Lock()
        application.state.upload_lock = Lock()
        try:
            recover_uploads(application.state.settings)
        except (UploadError, OSError) as exc:
            event("critical_dependency_failure", level=logging.ERROR,
                  dependency="upload_recovery", error_type=type(exc).__name__)
        # A local worker cannot survive restart. Never silently resume or claim
        # success for a previously running normalization request.
        try:
            lectures = safe_path(application.state.settings.data_root, "lectures")
            directories = list(lectures.iterdir()) if lectures.is_dir() else []
        except (UploadError, OSError) as exc:
            event("critical_dependency_failure", level=logging.ERROR,
                  dependency="lecture_recovery", error_type=type(exc).__name__)
            directories = []
        for directory in directories:
            if LECTURE_ID.fullmatch(directory.name):
                try:
                    session = read_session(application.state.settings, directory.name)
                    processing = session.get("audio_processing")
                    if isinstance(processing, dict) and processing.get("status") == "running":
                        session = save_processing(application.state.settings, session, {
                            **processing, "status": "interrupted", "success": False,
                            "error": "Audio processing was interrupted by server restart. Original retained.",
                        })
                        event("processing_failure", level=logging.WARNING, lecture_id=directory.name,
                              operation="normalize", status="interrupted")
                    analysis = session.get("audio_segmentation")
                    if isinstance(analysis, dict) and analysis.get("status") == "running":
                        session = save_segmentation(application.state.settings, session, {
                            **analysis, "status": "interrupted", "success": False,
                            "error": "Quiet analysis was interrupted by server restart. Audio retained.",
                        })
                        event("processing_failure", level=logging.WARNING, lecture_id=directory.name,
                              operation="plan_segments", status="interrupted")
                    exports = session.get("audio_exports")
                    if isinstance(exports, dict) and exports.get("status") == "running":
                        session = save_exports(application.state.settings, session, {
                            **exports, "status": "interrupted", "success": False,
                            "error": "Audio part export was interrupted by server restart. Source audio retained.",
                        })
                        event("processing_failure", level=logging.WARNING, lecture_id=directory.name,
                              operation="export_parts", status="interrupted")
                    if session["processing_status"] in TRANSIENT_STATES:
                        operation = session.get("active_operation") or {"probing": "probe", "processing": "normalize",
                                     "planning_segments": "plan_segments", "exporting_segments": "export_parts",
                                     "generating_manifests": "generate_manifests",
                                     "generating_archives": "export_archives"}[session["processing_status"]]
                        failure = {"probe": "probe_failed", "normalize": "processing_failed",
                                   "plan_segments": "planning_failed", "export_parts": "export_failed",
                                   "generate_manifests": "manifests_failed",
                                   "export_archives": "archives_failed",
                                   "prepare_results": "archives_failed"}[operation]
                        save_state(application.state.settings, session, failure,
                                   error="Processing was interrupted by server restart. Sources retained.",
                                   operation=operation, retryable=True)
                        event("processing_failure", level=logging.WARNING, lecture_id=directory.name,
                              operation=operation, status="interrupted")
                except Exception as exc:
                    event("processing_failure", level=logging.ERROR, lecture_id=directory.name,
                          operation="restart_recovery", error_type=type(exc).__name__)
        # Only explicit old temporary paths; startup precedes any active request.
        try:
            cleanup_temporary(application.state.settings, dry_run=False)
        except (UploadError, OSError) as exc:
            event("critical_dependency_failure", level=logging.ERROR,
                  dependency="temporary_cleanup", error_type=type(exc).__name__)
        try:
            yield
        finally:
            event("shutdown")

    application = FastAPI(title="Recora", lifespan=lifespan)
    static_root = Path(__file__).resolve().parent / "static"
    application.mount("/static", StaticFiles(directory=static_root), name="static")

    @application.get("/", include_in_schema=False)
    def home():
        return FileResponse(static_root / "index.html", headers={"Cache-Control": "no-cache"})

    @application.get("/lectures/{lecture_id}", include_in_schema=False)
    def results_page(lecture_id: str):
        read_session(application.state.settings, lecture_id)
        return FileResponse(static_root / "results.html", headers={"Cache-Control": "no-store"})

    @application.get("/api/lectures/{lecture_id}/results")
    def results_status(lecture_id: str):
        try:
            current_settings = application.state.settings
            return JSONResponse(results_view(current_settings, read_session(current_settings, lecture_id)),
                                headers={"Cache-Control": "no-store"})
        except OSError as exc:
            raise UploadError(503, "Lecture downloads are unavailable. Check local storage.") from exc

    @application.post("/api/lectures/{lecture_id}/prepare-results")
    def prepare_downloads(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another processing request is active. Prepare downloads when it finishes.")
        try:
            with processing_job("prepare_results", lecture_id), START_METADATA_LOCK:
                current_settings = application.state.settings
                session = read_session(current_settings, lecture_id)
                running = save_state(current_settings, session, "generating_archives", operation="prepare_results")
                try:
                    result = prepare_results(current_settings, running)
                except Exception:
                    save_state(current_settings, session, "archives_failed",
                               error="Download preparation failed. Sources retained; check local logs and retry.",
                               operation="prepare_results", retryable=True)
                    raise
                save_state(current_settings, session, "ready")
                return result
        except OSError as exc:
            raise UploadError(503, "Downloads could not be prepared. Check local storage; sources retained.") from exc
        finally:
            lock.release()

    def result_response(lecture_id, result_id, index, kind, visual_id=None):
        path, media_type, filename = download_result(application.state.settings, lecture_id, result_id, index, kind, visual_id)
        return FileResponse(path, media_type=media_type, filename=filename,
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @application.get("/api/lectures/{lecture_id}/results/{result_id}/full-archive")
    def full_archive_download(lecture_id: str, result_id: str):
        return result_response(lecture_id, result_id, None, "full-archive")

    @application.get("/api/lectures/{lecture_id}/results/{result_id}/parts/{part_index}/visuals/{visual_id}")
    def result_visual(lecture_id: str, result_id: str, part_index: int, visual_id: str):
        return result_response(lecture_id, result_id, part_index, "visual", visual_id)

    @application.get("/api/lectures/{lecture_id}/results/{result_id}/parts/{part_index}/{kind}")
    def result_download(lecture_id: str, result_id: str, part_index: int, kind: str):
        if kind not in {"audio", "manifest", "manifest-json", "zip"}:
            raise UploadError(404, "Lecture download not found.")
        return result_response(lecture_id, result_id, part_index, kind)

    @application.exception_handler(UploadError)
    async def upload_error(request: Request, exc: UploadError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @application.get("/health")
    def health():
        return {"status": "ok", "app": "recora"}

    @application.get("/ready")
    def ready():
        checks = check_readiness(application)
        available = checks["status"] == "ok"
        return JSONResponse({"status": "ready" if available else "not_ready", "app": "recora",
                             "checks": {"python": checks["python"]["supported"],
                                        "ffmpeg": checks["ffmpeg"]["available"],
                                        "ffprobe": checks["ffprobe"]["available"],
                                        "data": checks["data"]["writable"]}},
                            status_code=200 if available else 503,
                            headers={"Cache-Control": "no-store"})

    @application.get("/api/system/status")
    def status():
        return check_readiness(application)

    @application.post("/api/lectures", status_code=201, openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": {
                "type": "object", "required": ["course_name", "lecture_date", "audio"],
                "properties": {
                    "course_name": {"type": "string", "minLength": 1, "maxLength": 200},
                    "lecture_date": {"type": "string", "format": "date"},
                    "audio": {"type": "string", "format": "binary"},
                    "images": {"type": "array", "items": {"type": "string", "format": "binary"}},
                },
            }}},
        },
    })
    async def upload_lecture(request: Request):
        return await receive_lecture(request, application.state.settings)

    @application.post("/api/uploads", status_code=201)
    def start_upload(payload: UploadSessionCreate):
        files = [file.model_dump() for file in payload.files]
        return create_upload(application.state.settings, payload.course_name, payload.lecture_date, files)

    @application.get("/api/uploads/{upload_id}")
    def get_upload(upload_id: str):
        return JSONResponse(upload_status(application.state.settings, upload_id),
                            headers={"Cache-Control": "no-store"})

    @application.put("/api/uploads/{upload_id}/files/{index}")
    async def upload_file_chunk(upload_id: str, index: int, request: Request):
        lock = application.state.upload_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another upload chunk is active. Retry shortly.")
        try:
            return await put_chunk(application.state.settings, upload_id, index, request)
        finally:
            lock.release()

    @application.post("/api/uploads/{upload_id}/finalize")
    def finish_upload(upload_id: str):
        lock = application.state.upload_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another upload chunk is active. Retry shortly.")
        try:
            return finalize_upload(application.state.settings, upload_id)
        finally:
            lock.release()

    def run_audio_job(lecture_id, operation, generate, publish):
        with processing_job(operation, lecture_id) as outcome:
            current_settings = application.state.settings
            session = read_session(current_settings, lecture_id)
            if session["processing_status"] == "probing":
                raise UploadError(409, "Audio probing is still active. Try again when it finishes.")
            try:
                publish(current_settings, session, {"status": "running", "success": False, "error": None})
                # Use the previous snapshot for established export reuse behavior.
                result = generate(current_settings, session)
                saved = publish(current_settings, session, result)
            except Exception:
                try:
                    publish(current_settings, session, {"status": "failed", "success": False,
                            "error": "Lecture operation failed. Sources retained; check local logs and retry."})
                except Exception as exc:
                    event("critical_dependency_failure", level=logging.ERROR,
                          dependency="processing_metadata", error_type=type(exc).__name__)
                raise
            outcome.update(success=bool(result.get("success")), status=result.get("status", "failed"))
            return saved

    def run_probe(lecture_id):
        current_settings = application.state.settings
        session = read_session(current_settings, lecture_id)
        with processing_job("probe_audio", lecture_id) as outcome:
            save_state(current_settings, session, "probing", operation="probe")
            try:
                result = probe_audio(current_settings, session)
            except Exception:
                result = {"status": "failed", "success": False, "media_metadata": None,
                          "error": "Audio probe failed. Original retained; check local logs and retry."}
            saved = save_probe(current_settings, session, result)
            outcome.update(success=bool(result.get("success")), status=result.get("status", "failed"))
            return saved

    def run_generated(lecture_id, operation, running, completed, failed, generate):
        current_settings = application.state.settings
        with processing_job(operation, lecture_id), START_METADATA_LOCK:
            session = read_session(current_settings, lecture_id)
            started = save_state(current_settings, session, running, operation=operation)
            try:
                result = generate(current_settings, started)
            except Exception:
                save_state(current_settings, session, failed,
                           error="Generation failed. Sources retained; check local logs and retry.",
                           operation=operation, retryable=True)
                raise
            save_state(current_settings, session, completed)
            return result

    @application.get("/api/lectures/{lecture_id}")
    def lecture(lecture_id: str):
        return read_session(application.state.settings, lecture_id)

    @application.post("/api/lectures/{lecture_id}/retry")
    def retry(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another processing request is active. Try again when it finishes.")
        try:
            session = read_session(application.state.settings, lecture_id)
            if not session["retryable"]:
                raise UploadError(409, "This lecture has no interrupted or failed operation to retry.")
            operation = session["failed_operation"]
            if operation == "probe":
                return run_probe(lecture_id)
            if operation == "normalize":
                return run_audio_job(lecture_id, operation, normalize_audio, save_processing)
            if operation == "plan_segments":
                return run_audio_job(lecture_id, operation, analyze_segmentation, save_segmentation)
            if operation == "export_parts":
                return run_audio_job(lecture_id, operation, export_audio_parts, save_exports)
            if operation == "generate_manifests":
                return run_generated(lecture_id, operation, "generating_manifests",
                                     "manifests_ready", "manifests_failed", generate_manifests)
            if operation == "export_archives":
                return run_generated(lecture_id, operation, "generating_archives",
                                     "ready", "archives_failed", export_archives)
            if operation == "prepare_results":
                current_settings = application.state.settings
                with processing_job(operation, lecture_id), START_METADATA_LOCK:
                    running = save_state(current_settings, session, "generating_archives", operation=operation)
                    try:
                        result = prepare_results(current_settings, running)
                    except Exception:
                        save_state(current_settings, session, "archives_failed",
                                   error="Download preparation failed. Sources retained; check local logs and retry.",
                                   operation=operation, retryable=True)
                        raise
                    save_state(current_settings, session, "ready")
                    return result
            raise UploadError(409, "The failed operation cannot be retried automatically.")
        except OSError as exc:
            raise UploadError(503, "Retry could not access local storage. Sources retained.") from exc
        finally:
            lock.release()

    @application.post("/api/lectures/{lecture_id}/restart-processing")
    def restart_processing(lecture_id: str):
        """Start a fresh normalization run; existing originals and runs stay intact."""
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another processing request is active. Try again when it finishes.")
        try:
            session = read_session(application.state.settings, lecture_id)
            probe = session.get("audio_probe")
            if not isinstance(probe, dict) or not probe.get("success"):
                raise UploadError(409, "A successful audio probe is required before restarting processing.")
            return run_audio_job(lecture_id, "normalize", normalize_audio, save_processing)
        except OSError as exc:
            raise UploadError(503, "Processing could not access local storage. Original retained.") from exc
        finally:
            lock.release()

    @application.patch("/api/lectures/{lecture_id}/audio-start-time")
    def update_audio_start_time(lecture_id: str, payload: AudioStartTimeUpdate):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another audio processing request is active. Save start time when it finishes.")
        try:
            return save_audio_start_time(application.state.settings, lecture_id,
                                         payload.time, payload.date, payload.timezone_offset)
        except OSError as exc:
            raise UploadError(503, "Start time could not be saved. Check local storage.") from exc
        finally:
            lock.release()

    @application.patch("/api/lectures/{lecture_id}/visual-clock-offset")
    def update_visual_clock_offset(lecture_id: str, payload: VisualClockOffsetUpdate):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another audio processing request is active. Save clock correction when it finishes.")
        try:
            return save_visual_clock_offset(application.state.settings, lecture_id,
                                             payload.visual_clock_offset_seconds)
        except OSError as exc:
            raise UploadError(503, "Clock correction could not be saved. Check local storage.") from exc
        finally:
            lock.release()

    @application.post("/api/lectures/{lecture_id}/normalize")
    def normalize(lecture_id: str):
        # FastAPI executes this synchronous handler in its existing threadpool.
        # GET status remains responsive; no durable queue/background framework.
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another audio processing request is active. Try again when it finishes.")
        try:
            return run_audio_job(lecture_id, "normalize", normalize_audio, save_processing)
        except OSError as exc:
            raise UploadError(503, "Processing metadata could not be saved. Original retained; check local storage.") from exc
        finally:
            lock.release()

    @application.get("/api/lectures/{lecture_id}/processed-audio")
    def processed_audio(lecture_id: str):
        current_settings = application.state.settings
        session = read_session(current_settings, lecture_id)
        processing = session.get("audio_processing", {})
        if not isinstance(processing, dict):
            raise UploadError(404, "No verified processed audio is available.")
        run_id = processing.get("run_id", "")
        if not processing.get("success") or not isinstance(run_id, str) or not LECTURE_ID.fullmatch(run_id):
            raise UploadError(404, "No verified processed audio is available.")
        if processing.get("status") == "not_needed" and processing.get("output_source") == "original":
            filename = session.get("original_audio_filename")
            if not isinstance(filename, str):
                raise UploadError(503, "Original audio metadata is unavailable.")
            original = safe_path(current_settings.data_root, "lectures", lecture_id, "original", "audio", filename)
            try:
                if file_hash(original) != processing.get("output_sha256"):
                    raise UploadError(503, "Original integrity check failed. Download refused.")
            except OSError as exc:
                raise UploadError(404, "Original audio is unavailable.") from exc
            return FileResponse(original, media_type="application/octet-stream", filename=filename)
        path = safe_path(current_settings.data_root, "lectures", lecture_id, "processed", run_id, "normalized.m4a")
        if not path.is_file():
            raise UploadError(404, "Processed audio is unavailable.")
        return FileResponse(path, media_type="audio/mp4", filename="normalized.m4a")

    @application.post("/api/lectures/{lecture_id}/plan-segments")
    def plan_segments(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another audio processing request is active. Try again when it finishes.")
        try:
            return run_audio_job(lecture_id, "plan_segments", analyze_segmentation, save_segmentation)
        except OSError as exc:
            raise UploadError(503, "Segmentation metadata could not be saved. Audio retained; check local storage.") from exc
        finally:
            lock.release()

    @application.post("/api/lectures/{lecture_id}/export-parts")
    def export_parts(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another audio processing request is active. Try again when it finishes.")
        try:
            return run_audio_job(lecture_id, "export_parts", export_audio_parts, save_exports)
        except OSError as exc:
            raise UploadError(503, "Export metadata could not be saved. Source retained; check local storage.") from exc
        finally:
            lock.release()

    @application.get("/api/lectures/{lecture_id}/audio-parts/{run_id}/{part_index}")
    def download_part(lecture_id: str, run_id: str, part_index: int):
        path, media_type = part_download(application.state.settings, lecture_id, run_id, part_index)
        return FileResponse(path, media_type=media_type, filename=path.name)

    @application.post("/api/lectures/{lecture_id}/generate-manifests")
    def manifests(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another audio processing request is active. Generate manifests when it finishes.")
        try:
            return run_generated(lecture_id, "generate_manifests", "generating_manifests",
                                 "manifests_ready", "manifests_failed", generate_manifests)
        except OSError as exc:
            raise UploadError(503, "Manifest files could not be published. Check local storage.") from exc
        finally:
            lock.release()

    @application.post("/api/lectures/{lecture_id}/assemble-packages")
    def packages(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another processing request is active. Assemble packages when it finishes.")
        try:
            with processing_job("assemble_packages", lecture_id), START_METADATA_LOCK:
                current_settings = application.state.settings
                return assemble_packages(current_settings, read_session(current_settings, lecture_id))
        except OSError as exc:
            raise UploadError(503, "Packages could not be published. Check local storage; sources retained.") from exc
        finally:
            lock.release()

    @application.post("/api/lectures/{lecture_id}/export-archives")
    def archives(lecture_id: str):
        lock = application.state.processing_lock
        if not lock.acquire(blocking=False):
            raise UploadError(409, "Another processing request is active. Export archives when it finishes.")
        try:
            return run_generated(lecture_id, "export_archives", "generating_archives",
                                 "ready", "archives_failed", export_archives)
        except OSError as exc:
            raise UploadError(503, "Archives could not be published. Check local storage; sources retained.") from exc
        finally:
            lock.release()

    return application


app = create_app()
