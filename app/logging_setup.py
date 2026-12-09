"""Bounded JSON events. Never include request bodies, filenames or exception text."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import sys
from logging.handlers import RotatingFileHandler
import time

from app.config import Settings
from app.storage import LECTURE_ID, UploadError, safe_path

LOGGER = logging.getLogger("recora")
LOGGER.addHandler(logging.NullHandler())


def event(name, *, level=logging.INFO, **fields):
    LOGGER.log(level, name, extra={"event_fields": fields})


class EventFormatter(logging.Formatter):
    def format(self, record):
        # Uvicorn records can contain request URLs, exception text and private
        # paths. Keep only severity/type for those, without rendering traceback.
        payload = {"timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                   "level": record.levelname,
                   "event": record.msg if record.name == "recora" else "server_event"}
        allowed = {"lecture_id", "run_id", "operation", "status", "error_type", "dependency",
                   "host", "port", "duration_ms", "archive_count"}
        for key, value in getattr(record, "event_fields", {}).items():
            if key in allowed and isinstance(value, (str, int, float, bool)):
                payload[key] = value
        if record.exc_info:
            payload["error_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


class BoundedFileHandler(RotatingFileHandler):
    def handleError(self, record):
        # Disk/rotation failures must not dump logging tracebacks or source paths.
        if sys.stderr is not None:
            sys.stderr.write(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(),
                                        "level": "CRITICAL", "event": "critical_dependency_failure",
                                        "dependency": "logging"}) + "\n")


def configure_logging(settings: Settings):
    """Called once by the normal runner, before application startup."""
    handlers = []
    # pythonw.exe has no console streams; file logging remains identical.
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(EventFormatter())
        handlers.append(console)
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        path = safe_path(settings.log_dir, "recora.log")
        # Also reject links in existing rotation targets before opening/writing.
        for index in range(1, settings.log_backup_count + 1):
            safe_path(settings.log_dir, f"recora.log.{index}")
        rotating = BoundedFileHandler(path, maxBytes=settings.log_max_bytes,
                                       backupCount=settings.log_backup_count, encoding="utf-8")
        rotating.setFormatter(EventFormatter())
        handlers.append(rotating)
    except (OSError, UploadError):
        LOGGER.handlers = handlers
        LOGGER.setLevel(logging.INFO)
        LOGGER.propagate = False
        event("critical_dependency_failure", level=logging.CRITICAL, dependency="logging")
        raise ValueError("Cannot safely open rotating logs. Check log_dir and local permissions.") from None
    for name in ("recora", "uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            handler.close()
        logger.handlers = handlers.copy()
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return handlers


@contextmanager
def processing_job(operation, lecture_id):
    """Log one operation and turn unexpected job exceptions into safe errors."""
    fields = {"operation": operation}
    if isinstance(lecture_id, str) and LECTURE_ID.fullmatch(lecture_id):
        fields["lecture_id"] = lecture_id
    started = time.monotonic()
    outcome = {"success": True}
    event("processing_start", **fields)
    try:
        yield outcome
    except Exception as exc:
        if isinstance(exc, OSError):
            event("critical_dependency_failure", level=logging.ERROR,
                  dependency="local_storage", error_type=type(exc).__name__)
        event("processing_failure", level=logging.ERROR, **fields,
              error_type=type(exc).__name__, duration_ms=round((time.monotonic() - started) * 1000))
        if isinstance(exc, (UploadError, OSError)):
            raise
        raise UploadError(503, "Lecture operation failed. Sources retained; check local logs and retry.") from None
    else:
        event("processing_completion" if outcome.get("success") else "processing_failure",
              level=logging.INFO if outcome.get("success") else logging.ERROR,
              **fields, status=outcome.get("status", "completed"),
              duration_ms=round((time.monotonic() - started) * 1000))
