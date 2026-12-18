import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_ops import audit, health, prune, worktrees
from agent_ops.paths import WorkspacePaths


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.wp = WorkspacePaths(base / "ws", base / "pkg", base / "home")
        self.repo = self.wp.workspace_root / "pilot"
        (self.repo / ".git").mkdir(parents=True)
        self.root = base / "managed"
        self.path = self.root / "feature"
        self.path.mkdir(parents=True)
        self.now = 2000000
        os.utime(self.path, (1, 1))
        self.head = "a" * 40
        self.parent = "b" * 40
        self.ref = "refs/remotes/origin/main"
        self.identifier = f"repo-id::{self.path}"
        self.managed = dict(path=str(self.path), id=self.identifier, repoId="repo-id",
                            hostId="local", isMainWorktree=False)
        self.session = dict(path=str(self.path), worktreeId=self.identifier, workspaceKind="git",
                            hostId="local", agents=[], status="inactive", isActive=False,
                            hasHostSidebarActivity=False, liveTerminalCount=0,
                            hasAttachedPty=False, unverifiableTerminalCount=0)
        self.responses = {
            "rev-parse": (0, self.head), "show": (0, "1"), "status": (0, ""),
            "symbolic-ref": (0, self.ref), "merge-base": (0, ""),
            "cherry": (0, f"- {self.head}\n"), "rev-list": (0, f"{self.head} {self.parent}"),
            "diff": (1, ""), "rm": (0, "")
        }
        self.calls = []

    def run_command(self, cmd):
        self.calls.append(cmd)
        key = cmd[4] if cmd[0] == "git" else cmd[2]
        if key in self.responses:
            return self.responses[key]
        if key == "worktree":
            return 0, f"worktree {self.repo}\0branch refs/heads/main\0\0worktree {self.path}\0HEAD {self.head}\0branch refs/heads/topic\0\0"
        if key == "list":
            rows = [dict(path=str(self.repo), repoId="repo-id", hostId="local", isMainWorktree=True), self.managed]
        elif key == "ps":
            rows = [self.session]
        else:
            self.fail(cmd)
        return 0, json.dumps({"ok": True, "result": {"truncated": False, "worktrees": rows}})

    def scan(self, apply=True, **kwargs):
        self.calls.clear()
        return worktrees.scan_worktrees(self.wp, ["pilot"], root=self.root, now=self.now,
                                        run=self.run_command, apply=apply, **kwargs)[0]

    def assert_skipped(self, reason):
        self.assertEqual(self.scan().reason, reason)
        self.assertFalse(any(cmd[:3] == ["orca", "worktree", "rm"] for cmd in self.calls))

    def test_dry_run_and_only_exact_local_orca_removal(self):
        self.assertEqual(self.scan(False).reason, "eligible")
        self.assertFalse(any("rm" in cmd for cmd in self.calls))
        self.assertEqual(self.scan().reason, "removed")
        self.assertEqual(self.calls[-1], ["orca", "worktree", "rm", "--environment", "local",
                                          "--worktree", "id:" + self.identifier, "--delete-branch"])
        self.responses["rm"] = 1, "refused"
        self.assertEqual(self.scan().reason, "remove-failed")
        self.assertEqual(sum("rm" in cmd for cmd in self.calls), 1)

    def test_path_boundary(self):
        original = self.path
        link = self.root / "alias"
        link.symlink_to(original)
        alias_dir = self.root / "parent-link"
        alias_dir.symlink_to(self.root)
        for path in [self.repo, self.root, link, alias_dir / original.name, self.root.parent / "managed2",
                     self.root / ".worktrees" / "manual"]:
            with self.subTest(path=path):
                self.path = path
                self.assert_skipped("unmanaged-path")

    def test_idle_requires_explicit_complete_matching_local_evidence(self):
        changes = {"agents": [{}], "liveTerminalCount": 1, "hasAttachedPty": True,
                   "unverifiableTerminalCount": 1, "worktreeId": "other", "status": "working",
                   "isActive": True, "hasHostSidebarActivity": True, "workspaceKind": "folder-workspace",
                   "hostId": "remote"}
        for key, value in changes.items():
            with self.subTest(key=key), patch.dict(self.session, {key: value}):
                self.assert_skipped("active-agent-or-unknown")
            with patch.dict(self.session):
                del self.session[key]
                self.assert_skipped("active-agent-or-unknown")
        for key in ["id", "isMainWorktree", "repoId", "path", "hostId"]:
            with self.subTest(key=key), patch.dict(self.managed, {key: "wrong"}):
                self.assert_skipped("unknown-id")

    def test_unavailable_orca_bad_json_and_partial_inventory(self):
        for key, reason in [("list", "unknown-id"), ("ps", "active-agent-or-unknown")]:
            for result in [(1, ""), (0, "oops"), (0, "{}"), (0, '{"ok":true,"result":{"truncated":true,"worktrees":[]}}')]:
                with self.subTest(key=key, result=result), patch.dict(self.responses, {key: result}):
                    self.assert_skipped(reason)

    def test_changes_during_inspection_block_removal(self):
        original = self.run_command
        for key, reason in [("worktree", "checkout-changed"), ("status", "dirty")]:
            seen = []
            def changed(cmd):
                rc, out = original(cmd)
                if cmd[0] == "git" and cmd[4] == key:
                    seen.append(cmd)
                    if len(seen) == 2:
                        if key == "worktree":
                            return 0, out.replace(self.head, "c" * 40)
                        return 0, "?? new-file"
                return rc, out
            with self.subTest(key=key), patch.object(self, "run_command", changed):
                self.assert_skipped(reason)

    def test_old_unmanaged_worktree_gets_read_only_health_warning(self):
        self.path = self.repo.parent / ".worktrees" / "manual"
        self.path.mkdir(parents=True)
        os.utime(self.path, (1, 1))
        self.responses["status"] = 0, " M file"
        result = self.scan(False, audit_unmanaged=True)
        self.assertTrue(result.stale)
        self.assertEqual(result.reason, "dirty")
        self.assert_skipped("unmanaged-path")

    def test_locked_and_default_branches_are_protected(self):
        original = self.run_command
        for field, reason in [("locked manually", "locked-or-prunable"), ("prunable", "locked-or-prunable"),
                              ("branch refs/heads/main", "default-branch")]:
            def inventory(cmd):
                rc, out = original(cmd)
                return rc, out.replace("branch refs/heads/topic", field)
            with self.subTest(field=field), patch.object(self, "run_command", inventory):
                self.assert_skipped(reason)

    def test_ancestor_on_detached_or_unknown_branch_is_never_eligible(self):
        original = self.run_command
        for field in ["detached", "", "branch refs/remotes/origin/main", "branch refs/heads/",
                      "detached\0branch refs/heads/topic", "branch refs/heads/topic\0branch refs/heads/other"]:
            def inventory(cmd):
                rc, out = original(cmd)
                return rc, out.replace("branch refs/heads/topic", field)
            with self.subTest(field=field), patch.object(self, "run_command", inventory):
                self.assertEqual(self.scan(False, audit_unmanaged=True).reason, "detached-head")
                self.assert_skipped("detached-head")

    def test_stale_dirty_or_unmerged_detached_head_warns_without_deleting(self):
        original = self.run_command
        os.utime(self.path, (1, 1))
        self.responses["show"] = (0, "1")

        def inventory(cmd):
            rc, out = original(cmd)
            return rc, out.replace("branch refs/heads/topic", "detached")

        with patch.object(self, "run_command", inventory):
            with patch.dict(self.responses, {"status": (0, " M file")}):
                finding = self.scan(False, audit_unmanaged=True)
                self.assertEqual(finding.reason, "detached-head")
                self.assertTrue(finding.stale)
                self.assert_skipped("detached-head")
            with patch.dict(self.responses, {"merge-base": (1, ""), "cherry": (0, "")}):
                finding = self.scan(False, audit_unmanaged=True)
                self.assertEqual(finding.reason, "detached-head")
                self.assertTrue(finding.stale)
                self.assert_skipped("detached-head")

    def test_orca_branch_must_match_when_present(self):
        for metadata in [{"branch": "different"}, {"branch": ""}, {"git": {"branch": "other"}},
                         {"branch": "topic", "git": {"branch": "other"}}]:
            with self.subTest(metadata=metadata), patch.dict(self.managed, metadata):
                self.assert_skipped("unknown-id")
        with patch.dict(self.managed, branch="topic", git={"branch": "refs/heads/topic"}):
            self.assertEqual(self.scan(False).reason, "eligible")

    def test_relative_workspace_and_final_local_check_after_ps(self):
        with contextlib.chdir(self.wp.workspace_root):
            self.wp = WorkspacePaths(Path("."), self.wp.package_root, self.wp.home_dir)
            self.assertEqual(self.scan().reason, "removed")
        self.assertEqual([c[4] if c[0] == "git" else c[2] for c in self.calls[-4:]],
                         ["ps", "worktree", "status", "rm"])

    def test_removal_failure_counts_as_eligible_and_failed(self):
        findings = [worktrees.Finding(self.path, reason) for reason in ("remove-failed", "removed", "dirty")]
        with patch.object(worktrees, "scan_worktrees", return_value=findings), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(prune.main(["--worktrees", "--apply"], self.wp), 1)
        self.assertIn("candidates=3, eligible=2, removed=1, failed=1, skipped=1", out.getvalue())

    def test_git_failures_and_unclean_states(self):
        for key, reason in [("worktree", "inventory-error"), ("rev-parse", "unknown-head"),
                            ("status", "status-error"), ("show", "unknown-age"),
                            ("symbolic-ref", "unknown-default"), ("merge-base", "unmerged")]:
            with self.subTest(key=key), patch.dict(self.responses, {key: (128, "")}):
                self.assert_skipped(reason)
        for status in [" M a", "A  staged", "?? untracked", " "]:
            with patch.dict(self.responses, {"status": (0, status)}):
                self.assert_skipped("dirty")

    def test_cherry_requires_complete_nonempty_equivalent_history(self):
        self.responses["merge-base"] = (1, "")
        self.assertEqual(self.scan().reason, "removed")
        for key, result in [
            ("cherry", (0, "")), ("cherry", (1, f"- {self.head}")),
            ("cherry", (0, f"- {self.head}\n+ {self.parent}")),
            ("rev-list", (1, "")), ("rev-list", (0, "")),
            ("rev-list", (0, f"{self.head} {self.parent} {self.parent}")),
            ("diff", (0, "")), ("diff", (128, ""))
        ]:
            with self.subTest(key=key, result=result), patch.dict(self.responses, {key: result}):
                self.assert_skipped("unmerged")

    def test_commit_and_directory_grace_period(self):
        for stamp, mtime in [(self.now, 1), (1, self.now)]:
            os.utime(self.path, (mtime, mtime))
            self.responses["show"] = 0, str(stamp)
            self.assert_skipped("too-recent")
            self.assertEqual(self.scan(hours=0).reason, "removed")
        with self.assertRaises(ValueError):
            self.scan(hours=-1)

    def test_health_and_audit_only_propose_removal(self):
        now = datetime.fromtimestamp(self.now, timezone.utc)
        for change, label in [({}, "已合并残留"), ({"status": (0, "?? file")}, "不可自动删除"),
                              ({"merge-base": (1, ""), "cherry": (0, "")}, "不可自动删除")]:
            with patch.dict(self.responses, change), patch.object(worktrees, "scan_worktrees",
                                                                 return_value=[self.scan(False)]) as scan:
                lines, proposals = health.audit_file_budgets(self.wp, now)
                self.assertIn(label, "\n".join(lines))
                self.assertEqual(any("prune --worktrees --apply" in p for p in proposals), not change)
                report = audit.generate_audit_report(paths=self.wp, now=now, include_ci=False,
                                                     include_quota=False, write_report=False)
                self.assertIn(label, report)
                if not change:
                    self.assertIn("[L1] 托管 worktree", report)
                self.assertFalse(any("apply" in call.kwargs for call in scan.call_args_list))

    def test_cli_defaults_and_invalid_combinations(self):
        with patch.object(worktrees, "scan_worktrees", return_value=[]) as scan, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(prune.main(["--worktrees"], self.wp), 0)
            self.assertEqual(scan.call_args.kwargs, {"hours": 2, "apply": False})
            self.assertEqual(prune.main(["--worktrees", "--min-age-hours", "0", "--apply"], self.wp), 0)
            self.assertEqual(scan.call_args.kwargs, {"hours": 0, "apply": True})
            for args in [["--photos"], ["--dry-run", "--apply"], ["--min-age-hours", "-1"],
                         ["--min-age-hours", "nan"], ["--min-age-hours", "inf"], ["--days", "0"]]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as exc, contextlib.redirect_stderr(io.StringIO()):
                    prune.main(["--worktrees", *args], self.wp)
                self.assertEqual(exc.exception.code, 2)
