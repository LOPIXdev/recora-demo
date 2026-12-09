from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.resumable_uploads import create_upload
from app.storage import SessionWriter, read_session, save_state
from app.storage_cleanup import cleanup_temporary, scan_temporary


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = Settings(data_root=self.root / "data")
        writer = SessionWriter(self.settings)
        writer.begin_file("audio", "lecture.wav", "audio/wav")
        writer.write_file(b"preserved original")
        writer.end_file()
        self.session = writer.commit("Physics", "2026-09-28")
        self.lecture_id = self.session["lecture_id"]
        self.lecture = self.settings.data_root / "lectures" / self.lecture_id
        self.old = datetime.now(timezone.utc) - timedelta(days=45)

    def age(self, path):
        for child in list(path.rglob("*")) if path.is_dir() else []:
            if not child.is_symlink():
                os.utime(child, (self.old.timestamp(), self.old.timestamp()))
        os.utime(path, (self.old.timestamp(), self.old.timestamp()))

    def test_old_explicit_temp_removed_recent_temp_and_original_retained(self):
        # Build paths explicitly to keep the archive parent structure visible.
        old = self.lecture / "generated" / "archives" / ("pending_" + "a" * 32)
        old.mkdir(parents=True)
        (old / "part_01.zip").write_bytes(b"incomplete")
        self.age(old)
        recent = self.lecture / "generated" / "archives" / ("pending_" + "b" * 32)
        recent.mkdir()
        (recent / "part_01.zip").write_bytes(b"recent")
        original = self.lecture / "original/audio/lecture.wav"
        self.age(original)
        self.age(self.lecture / "session.json")
        listed = scan_temporary(self.settings)
        self.assertEqual([item.relative for item in listed],
                         [f"lectures/{self.lecture_id}/generated/archives/pending_{'a' * 32}"])
        self.assertTrue(old.exists())  # Dry run has no side effects.
        with patch("app.storage_cleanup.event") as log:
            cleanup_temporary(self.settings, dry_run=False)
        log.assert_called_once()
        self.assertEqual(log.call_args.args[0], "storage_cleanup")
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertEqual(original.read_bytes(), b"preserved original")
        self.assertTrue((self.lecture / "session.json").is_file())

    def test_completed_archive_and_pending_full_archive_are_protected(self):
        parent = self.lecture / "generated/archives"
        completed = parent / ("c" * 32)
        protected_pending = parent / ("pending_" + "d" * 32)
        for run in (completed, protected_pending):
            run.mkdir(parents=True)
            (run / "part_01.zip").write_bytes(b"regenerable sibling")
            (run / "full_archive.zip").write_bytes(b"protected full archive")
            self.age(run)
        self.assertEqual(scan_temporary(self.settings), [])
        cleanup_temporary(self.settings, dry_run=False)
        for run in (completed, protected_pending):
            self.assertEqual((run / "full_archive.zip").read_bytes(), b"protected full archive")
            self.assertTrue((run / "part_01.zip").exists())

    def test_active_lecture_and_receiving_upload_are_retained(self):
        pending = self.lecture / "processed" / ("e" * 32) / "normalized.pending.m4a"
        pending.parent.mkdir(parents=True)
        pending.write_bytes(b"partial")
        self.age(pending)
        save_state(self.settings, read_session(self.settings, self.lecture_id),
                   "processing", operation="normalize")
        upload_id = create_upload(self.settings, "Physics", "2026-09-28", [{"filename": "lecture.wav",
            "content_type": "audio/wav", "size_bytes": 100}])["upload_id"]
        metadata = self.settings.data_root / "uploads" / upload_id / "upload.json"
        upload = json.loads(metadata.read_text())
        upload["updated_at"] = self.old.isoformat()
        metadata.write_text(json.dumps(upload))
        self.assertEqual(scan_temporary(self.settings), [])
        cleanup_temporary(self.settings, dry_run=False)
        self.assertTrue(pending.exists())
        self.assertTrue(metadata.exists())

    def test_interrupted_upload_ages_out_only_when_inactive(self):
        upload_id = create_upload(self.settings, "Physics", "2026-09-28", [{"filename": "lecture.wav",
            "content_type": "audio/wav", "size_bytes": 100}])["upload_id"]
        upload_root = self.settings.data_root / "uploads" / upload_id
        metadata = upload_root / "upload.json"
        upload = json.loads(metadata.read_text())
        upload.update(status="interrupted", updated_at=self.old.isoformat())
        metadata.write_text(json.dumps(upload))
        staged = upload_root / "part_000"
        staged.write_bytes(b"partial")
        self.age(staged)
        self.assertEqual(scan_temporary(self.settings, active_uploads={upload_id}), [])
        self.assertEqual(len(scan_temporary(self.settings)), 1)
        cleanup_temporary(self.settings, dry_run=False)
        self.assertFalse(upload_root.exists())
        self.assertTrue((self.lecture / "original/audio/lecture.wav").exists())

    def test_unsafe_link_and_unknown_names_are_retained(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        linked = self.lecture / "generated/manifests" / ("pending_" + "f" * 32)
        linked.mkdir(parents=True)
        try:
            (linked / "escape").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.age(linked)
        unknown = self.lecture / "generated/archives/pending_not_an_id"
        unknown.mkdir(parents=True)
        self.age(unknown)
        self.assertEqual(scan_temporary(self.settings), [])
        cleanup_temporary(self.settings, dry_run=False)
        self.assertEqual((outside / "keep.txt").read_text(), "keep")
        self.assertTrue(linked.exists())
        self.assertTrue(unknown.exists())

    def test_startup_runs_temporary_cleanup_before_serving(self):
        pending = self.lecture / "generated/results" / ("pending_" + "1" * 32)
        pending.mkdir(parents=True)
        (pending / "results.json").write_text("incomplete")
        self.age(pending)
        with TestClient(create_app(self.settings)) as client:
            self.assertEqual(client.get("/health").status_code, 200)
        self.assertFalse(pending.exists())
        self.assertTrue((self.lecture / "session.json").exists())


if __name__ == "__main__":
    unittest.main()
