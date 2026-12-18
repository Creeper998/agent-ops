"""Unit tests for safe periodic session log and Agent-photo pruner (dry-run default, O_NOFOLLOW safety)."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops import cli, prune  # noqa: E402
from agent_ops.paths import WorkspacePaths  # noqa: E402


class PruneSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = WorkspacePaths(root / "ws", root / "pkg", root / "home")
        self.old_dir = self.paths.codex_sessions_dir / "2026" / "11" / "01"
        self.new_dir = self.paths.codex_sessions_dir / "2026" / "12" / "03"
        self.old_dir.mkdir(parents=True)
        self.new_dir.mkdir(parents=True)

        self.now_ts = 1_700_000_000.0
        self.old_file = self.old_dir / "expired.jsonl"
        self.new_file = self.new_dir / "recent.jsonl"
        self.old_file.write_text('{"old": true}\n' * 10, encoding="utf-8")
        self.new_file.write_text('{"new": true}\n', encoding="utf-8")
        os.utime(self.old_file, (self.now_ts - 20 * 86400, self.now_ts - 20 * 86400))
        os.utime(self.new_file, (self.now_ts - 2 * 86400, self.now_ts - 2 * 86400))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dry_run_never_deletes(self) -> None:
        res = prune.prune_codex_sessions(days=14, apply=False, paths=self.paths, now_ts=self.now_ts)
        self.assertTrue(res.dry_run)
        self.assertEqual(res.candidates, 1)
        self.assertEqual(res.deleted, 0)
        self.assertEqual(res.kept, 1)
        self.assertTrue(self.old_file.exists())
        self.assertTrue(self.new_file.exists())

    def test_apply_deletes_only_expired_and_cleans_emptied_dir(self) -> None:
        res = prune.prune_codex_sessions(days=14, apply=True, paths=self.paths, now_ts=self.now_ts)
        self.assertFalse(res.dry_run)
        self.assertEqual(res.candidates, 1)
        self.assertEqual(res.deleted, 1)
        self.assertEqual(res.kept, 1)
        self.assertFalse(self.old_file.exists())
        self.assertFalse(self.old_dir.exists())
        self.assertTrue(self.new_file.exists())


class PruneAgentPhotosTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = WorkspacePaths(self.root / "ws", self.root / "pkg", self.root / "home")
        self.old_dir = self.paths.agent_photo_dir / "old-task"
        self.new_dir = self.paths.agent_photo_dir / "recent-task"
        self.preexisting_empty = self.paths.agent_photo_dir / "preexisting-empty"
        self.old_dir.mkdir(parents=True)
        self.new_dir.mkdir(parents=True)
        self.preexisting_empty.mkdir(parents=True)

        self.now_ts = 1_700_000_000.0
        self.old_png = self.old_dir / "shot-old.png"
        self.exact_cutoff_png = self.new_dir / "shot-exact-cutoff.png"
        self.new_png = self.new_dir / "shot-new.png"
        self.old_attachment = self.old_dir / "notes.txt"
        self.user_original = self.old_dir / "设计原图.png"
        self.old_png.write_bytes(b"PNG" * 100)
        self.exact_cutoff_png.write_bytes(b"CUT" * 20)
        self.new_png.write_bytes(b"PNG" * 50)
        self.old_attachment.write_text("do not delete attachment", encoding="utf-8")
        self.user_original.write_bytes(b"ORIG" * 20)

        old_t = self.now_ts - 10 * 86400
        os.utime(self.old_png, (old_t, old_t))
        os.utime(self.old_attachment, (old_t, old_t))
        os.utime(self.user_original, (old_t, old_t))
        # Exact cutoff boundary (now_ts - 7*86400) must be KEPT
        cutoff_t = self.now_ts - 7 * 86400
        os.utime(self.exact_cutoff_png, (cutoff_t, cutoff_t))
        os.utime(self.new_png, (self.now_ts - 2 * 86400, self.now_ts - 2 * 86400))

        # External target for symlink escape tests
        self.outside_dir = self.root / "outside-dir"
        self.outside_dir.mkdir()
        self.outside_file = self.outside_dir / "secret.png"
        self.outside_file.write_bytes(b"KEEP")
        os.utime(self.outside_file, (old_t, old_t))

        self.file_link = self.old_dir / "escape-file.png"
        self.file_link.symlink_to(self.outside_file)
        self.dir_link = self.paths.agent_photo_dir / "escape-dir"
        self.dir_link.symlink_to(self.outside_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_photos_dry_run_is_readonly_and_protects_attachments_and_originals(self) -> None:
        res = prune.prune_agent_photos(days=7, apply=False, paths=self.paths, now_ts=self.now_ts)
        self.assertTrue(res.dry_run)
        self.assertEqual(res.candidates, 1)
        self.assertEqual(res.deleted, 0)
        self.assertEqual(res.kept, 2)  # new_png + exact_cutoff_png
        self.assertEqual(res.skipped_protected, 2)  # notes.txt + 设计原图.png
        self.assertEqual(res.errors, ())
        self.assertTrue(self.old_png.exists())
        self.assertTrue(self.outside_file.exists())

    def test_photos_apply_deletes_only_expired_screenshots_and_preserves_protected_and_preexisting_empty(self) -> None:
        res = prune.prune_agent_photos(days=7, apply=True, paths=self.paths, now_ts=self.now_ts)
        self.assertFalse(res.dry_run)
        self.assertEqual(res.candidates, 1)
        self.assertEqual(res.deleted, 1)
        self.assertEqual(res.kept, 2)
        self.assertEqual(res.skipped_protected, 2)
        self.assertFalse(self.old_png.exists())
        self.assertTrue(self.exact_cutoff_png.exists())
        self.assertTrue(self.new_png.exists())
        self.assertTrue(self.old_attachment.exists())
        self.assertTrue(self.user_original.exists())
        self.assertTrue(self.outside_file.exists())
        # Pre-existing empty directory was NOT emptied by this run -> preserved!
        self.assertTrue(self.preexisting_empty.exists())

    def test_root_symlink_refused_without_touching_external_files(self) -> None:
        ws2 = self.root / "ws2"
        ws2.mkdir()
        link_root = ws2 / "Agent-photo"
        link_root.symlink_to(self.outside_dir)
        paths2 = WorkspacePaths(ws2, self.root / "pkg", self.root / "home")
        res = prune.prune_agent_photos(days=7, apply=True, paths=paths2, now_ts=self.now_ts)
        self.assertEqual(res.deleted, 0)
        self.assertTrue(res.errors)
        self.assertTrue(self.outside_file.exists())

    def test_concurrent_removal_and_permission_error_handled_gracefully(self) -> None:
        # Simulate FileNotFoundError (concurrent deletion)
        with mock.patch("agent_ops.commands.prune.os.unlink", side_effect=FileNotFoundError("gone")):
            res = prune.prune_agent_photos(days=7, apply=True, paths=self.paths, now_ts=self.now_ts)
        self.assertEqual(res.deleted, 0)
        self.assertEqual(res.skipped_missing, 1)
        self.assertEqual(res.errors, ())

        # Simulate PermissionError -> captured in errors, CLI exits 1
        with mock.patch("agent_ops.commands.prune.os.unlink", side_effect=PermissionError("denied")):
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = prune.main(["--photos", "--days", "0", "--apply"], paths=self.paths)
        self.assertEqual(rc, 1)
        self.assertIn("denied", buf_err.getvalue())

    def test_keep_marker_io_error_fails_closed_and_protects_directory(self) -> None:
        real_lstat = os.lstat

        def flaky_lstat(path, *args, **kwargs):
            if path == ".keep":
                raise OSError(5, "Input/output error")
            return real_lstat(path, *args, **kwargs)

        with mock.patch("agent_ops.commands.prune.os.lstat", side_effect=flaky_lstat):
            res = prune.prune_agent_photos(days=4, apply=True, paths=self.paths, now_ts=self.now_ts)
        self.assertEqual(res.deleted, 0)
        self.assertTrue(res.errors)
        self.assertTrue(self.old_png.exists())

    def test_unified_cli_supports_default_explicit_dry_run_and_rejects_mutual_exclusion(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_OPS_WORKSPACE": str(self.paths.workspace_root)}):
            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                self.assertEqual(cli.main(["prune", "--photos", "--days", "7"]), 0)
            self.assertIn("[DRY-RUN]", buf1.getvalue())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                self.assertEqual(cli.main(["prune", "--photos", "--days", "7", "--dry-run"]), 0)
            self.assertIn("[DRY-RUN]", buf2.getvalue())

            err = io.StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                cli.main(["prune", "--photos", "--dry-run", "--apply"])
            self.assertEqual(cm.exception.code, 2)

            err2 = io.StringIO()
            with redirect_stderr(err2):
                self.assertEqual(prune.main(["--photos", "--days", "-1"], paths=self.paths), 2)


if __name__ == "__main__":
    unittest.main()
