"""Tests for host-agnostic cross-CLI diff reviewer (`agent-ops review-diff`)."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agent_ops import cli, review


class ReviewDiffTests(unittest.TestCase):
    def _init_repo(self, root: Path) -> Path:
        subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
        (root / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)
        return root

    def test_collect_git_diff_prefers_working_tree_and_falls_back_to_last_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(Path(td))
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            label, diff = review.collect_git_diff(repo)
            self.assertIn("working-tree", label)
            self.assertIn("+x = 2", diff)

            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "update"], check=True, capture_output=True)
            label2, diff2 = review.collect_git_diff(repo)
            self.assertEqual(label2, "HEAD~1..HEAD")
            self.assertIn("+x = 2", diff2)

    def test_build_review_prompt_includes_done_and_checklist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "DONE.md").write_text("- pnpm test exits 0\n", encoding="utf-8")
            checklist = repo / "checklist.md"
            checklist.write_text("- [ ] check boundary\n", encoding="utf-8")
            prompt = review.build_review_prompt(repo, "HEAD~1..HEAD", "+foo\n", checklist_path=checklist)
            self.assertIn("DONE.md", prompt)
            self.assertIn("pnpm test exits 0", prompt)
            self.assertIn("check boundary", prompt)
            self.assertIn("+foo", prompt)
            self.assertLess(prompt.index("check boundary"), prompt.index("目标仓库与 Diff 范围"))

    def test_build_cli_command_supports_all_three_engines(self) -> None:
        with mock.patch("agent_ops.commands.review.resolve_cli_binary", side_effect=lambda name: f"/bin/{name}"):
            self.assertEqual(review.build_cli_command("claude", "claude-sonnet-5-5"), ["/bin/claude", "-p", "--model", "claude-sonnet-5-5"])
            self.assertEqual(review.build_cli_command("codex", "gpt-6.3-astra"), ["/bin/codex", "exec", "--sandbox", "read-only", "-m", "gpt-6.3-astra", "-"])
            self.assertEqual(review.build_cli_command("antigravity", "gemini-4-neon"), ["/bin/agy", "-p", "--model", "gemini-4-neon"])

    def test_cli_review_diff_print_only_and_blocked_when_all_red(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(Path(td))
            (repo / "app.py").write_text("x = 3\n", encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["review-diff", "--repo", str(repo), "--engine", "codex", "--model", "gpt-6.3-astra", "--print-only"])
            self.assertEqual(rc, 0)
            self.assertIn("agent=codex", buf.getvalue())
            self.assertIn("gpt-6.3-astra", buf.getvalue())

            err = io.StringIO()
            with mock.patch("agent_ops.commands.review.pick_reviewer", return_value=None), redirect_stderr(err):
                rc2 = cli.main(["review-diff", "--repo", str(repo), "--print-only"])
            self.assertEqual(rc2, 2)
            self.assertIn("BLOCKED", err.getvalue())


if __name__ == "__main__":
    unittest.main()
