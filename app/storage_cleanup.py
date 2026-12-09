"""Conservative age-based cleanup of explicitly named temporary artifacts."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import re
import shutil
import sys

from app.config import Settings, load_settings
from app.logging_setup import event
from app.resumable_uploads import _read as read_upload
from app.storage import (LECTURE_ID, TRANSIENT_STATES, UploadError, _check_cleanup_tree,
                         _is_link, read_session, safe_path)
from app.windows_instance import windows_instance

PENDING_RUN = re.compile(r"^pending_[0-9a-f]{32}$")
PACKAGE_PENDING = re.compile(r"^packages_pending_[0-9a-f]{32}$")
SESSION_PENDING = re.compile(r"^session_[0-9a-f]{32}\.pending\.json$")
PART_PENDING = re.compile(r"^part_[0-9]+\.pending\.(?:m4a|mp3)$")
ROOT_PENDING = frozenset({"session.pending.json", "probe.pending.json",
                          "processing.pending.json", "segmentation.pending.json",
                          "exports.pending.json", "start-time.pending.json",
                          "clock-offset.pending.json"})


@dataclass(frozen=True)
class CleanupCandidate:
    relative: str
    role: str
    lecture_id: str | None = None


def _tree_latest(path: Path, *, upload: bool = False) -> tuple[float, bool]:
    """Inspect without following links; report newest activity and protected ZIPs."""
    if _is_link(path):
        raise UploadError(503, "Unsafe storage link.")
    info = path.lstat()
    if not path.is_dir():
        ignored = upload and (path.name == "upload.json" or
                              re.fullmatch(r"upload_[0-9a-f]{32}\.pending\.json", path.name))
        return (float("-inf") if ignored else info.st_mtime,
                path.name == "full_archive.zip")
    latest = float("-inf") if upload else info.st_mtime
    protected = False
    for child in path.iterdir():
        modified, full_archive = _tree_latest(child, upload=upload)
        latest = max(latest, modified)
        protected = protected or full_archive
    return latest, protected


def _eligible(settings: Settings, parts: tuple[str, ...], cutoff: float, *,
              role: str, lecture_id: str | None = None,
              upload_activity: float | None = None) -> CleanupCandidate | None:
    try:
        path = safe_path(settings.data_root, *parts)
        if not path.exists():
            return None
        latest, protected_archive = _tree_latest(path, upload=role == "interrupted_upload")
        if protected_archive:
            return None
        if upload_activity is not None:
            latest = max(latest, upload_activity)
        if latest > cutoff:
            return None
        return CleanupCandidate("/".join(parts), role, lecture_id)
    except (UploadError, OSError, ValueError):
        # An uncertain tree is retained. A link/junction is never traversed.
        return None


def scan_temporary(settings: Settings, *, now: datetime | None = None,
                   active_lectures: set[str] | None = None,
                   active_uploads: set[str] | None = None) -> list[CleanupCandidate]:
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=settings.temporary_retention_days)).timestamp()
    active_lectures = active_lectures or set()
    active_uploads = active_uploads or set()
    candidates: list[CleanupCandidate] = []

    try:
        uploads = safe_path(settings.data_root, "uploads")
        upload_dirs = list(uploads.iterdir()) if uploads.is_dir() else []
    except (UploadError, OSError):
        upload_dirs = []
    for directory in upload_dirs:
        upload_id = directory.name
        if not LECTURE_ID.fullmatch(upload_id) or upload_id in active_uploads:
            continue
        try:
            upload = read_upload(settings, upload_id)
            # Receiving may be paused between chunks; it remains active work.
            if upload["status"] != "interrupted":
                continue
            if safe_path(settings.data_root, "lectures", upload_id, "session.json").exists():
                continue
            updated = datetime.fromisoformat(upload["updated_at"])
            if updated.tzinfo is None:
                continue
            candidate = _eligible(settings, ("uploads", upload_id), cutoff,
                                  role="interrupted_upload", upload_activity=updated.timestamp())
            if candidate:
                candidates.append(candidate)
        except (UploadError, OSError, ValueError, TypeError, KeyError):
            continue

    try:
        lectures = safe_path(settings.data_root, "lectures")
        lecture_dirs = list(lectures.iterdir()) if lectures.is_dir() else []
    except (UploadError, OSError):
        lecture_dirs = []
    for directory in lecture_dirs:
        lecture_id = directory.name
        if not LECTURE_ID.fullmatch(lecture_id) or lecture_id in active_lectures:
            continue
        try:
            session = read_session(settings, lecture_id)
            if session["processing_status"] in TRANSIENT_STATES:
                continue
            base = ("lectures", lecture_id)
            for name in ROOT_PENDING:
                candidate = _eligible(settings, (*base, name), cutoff,
                                      role="pending_session_metadata", lecture_id=lecture_id)
                if candidate:
                    candidates.append(candidate)
            for child in directory.iterdir():
                if SESSION_PENDING.fullmatch(child.name):
                    candidate = _eligible(settings, (*base, child.name), cutoff,
                                          role="pending_session_metadata", lecture_id=lecture_id)
                    if candidate:
                        candidates.append(candidate)
            processed = safe_path(settings.data_root, *base, "processed")
            for run in list(processed.iterdir()) if processed.is_dir() else []:
                if LECTURE_ID.fullmatch(run.name):
                    candidate = _eligible(settings, (*base, "processed", run.name,
                                                      "normalized.pending.m4a"), cutoff,
                                          role="pending_normalization", lecture_id=lecture_id)
                    if candidate:
                        candidates.append(candidate)
            generated = safe_path(settings.data_root, *base, "generated")
            for child in list(generated.iterdir()) if generated.is_dir() else []:
                if PACKAGE_PENDING.fullmatch(child.name):
                    candidate = _eligible(settings, (*base, "generated", child.name), cutoff,
                                          role="pending_package", lecture_id=lecture_id)
                    if candidate:
                        candidates.append(candidate)
                if LECTURE_ID.fullmatch(child.name):
                    candidate = _eligible(settings, (*base, "generated", child.name,
                                                      "segmentation.pending.json"), cutoff,
                                          role="pending_segmentation", lecture_id=lecture_id)
                    if candidate:
                        candidates.append(candidate)
                    parts = safe_path(settings.data_root, *base, "generated", child.name, "audio_parts")
                    for part in list(parts.iterdir()) if parts.is_dir() else []:
                        if PART_PENDING.fullmatch(part.name):
                            candidate = _eligible(settings, (*base, "generated", child.name,
                                                              "audio_parts", part.name), cutoff,
                                                  role="pending_audio_part", lecture_id=lecture_id)
                            if candidate:
                                candidates.append(candidate)
            for group in ("manifests", "archives", "results"):
                parent = safe_path(settings.data_root, *base, "generated", group)
                for run in list(parent.iterdir()) if parent.is_dir() else []:
                    if PENDING_RUN.fullmatch(run.name):
                        candidate = _eligible(settings, (*base, "generated", group, run.name), cutoff,
                                              role=f"pending_{group}", lecture_id=lecture_id)
                        if candidate:
                            candidates.append(candidate)
        except (UploadError, OSError, ValueError):
            continue
    return sorted(candidates, key=lambda candidate: candidate.relative)


def cleanup_temporary(settings: Settings, *, dry_run: bool = True,
                      now: datetime | None = None,
                      active_lectures: set[str] | None = None,
                      active_uploads: set[str] | None = None) -> list[CleanupCandidate]:
    candidates = scan_temporary(settings, now=now, active_lectures=active_lectures,
                                active_uploads=active_uploads)
    if dry_run:
        return candidates
    removed = []
    for candidate in candidates:
        try:
            path = safe_path(settings.data_root, *candidate.relative.split("/"))
            if path.is_dir():
                _check_cleanup_tree(path)
                shutil.rmtree(path)
            else:
                if _is_link(path):
                    continue
                path.unlink(missing_ok=True)
            removed.append(candidate)
            event("storage_cleanup", status="removed", operation=candidate.role,
                  **({"lecture_id": candidate.lecture_id} if candidate.lecture_id else {}))
        except (UploadError, OSError):
            event("storage_cleanup", level=logging.ERROR, status="retained",
                  operation=candidate.role,
                  **({"lecture_id": candidate.lecture_id} if candidate.lecture_id else {}))
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List old temporary Recora files; dry run by default.")
    parser.add_argument("--execute", action="store_true", help="remove eligible temporary files")
    args = parser.parse_args(argv)
    settings = load_settings()
    if args.execute:
        # The normal Windows runner holds this guard for its whole lifetime.
        with windows_instance(settings.data_root) as acquired:
            if not acquired:
                print("Cleanup refused while Recora is running.", file=sys.stderr)
                return 2
            candidates = cleanup_temporary(settings, dry_run=False)
    else:
        candidates = cleanup_temporary(settings, dry_run=True)
    verb = "Removed" if args.execute else "Would remove"
    for candidate in candidates:
        print(f"{verb}: {candidate.relative} ({candidate.role})")
    print(f"{len(candidates)} temporary item(s) {'removed' if args.execute else 'eligible'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
