import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_ops.commands import dispatch


class DispatchTests(unittest.TestCase):
    def test_build_cli_commands_for_all_three_engines(self) -> None:
        repo = Path("/tmp/demo-repo")
        with mock.patch.object(dispatch, "resolve_cli_binary", side_effect=lambda name: f"/usr/bin/{name}"):
            self.assertEqual(
                dispatch.build_cli_command("claude", repo, "claude-opus-5-5"),
                ["/usr/bin/claude", "-p", "--model", "claude-opus-5-5"],
            )
            self.assertEqual(
                dispatch.build_cli_command("codex", repo, "gpt-6.3-astra"),
                ["/usr/bin/codex", "exec", "--full-auto", "-C", str(repo), "-m", "gpt-6.3-astra", "-"],
            )
            self.assertEqual(
                dispatch.build_cli_command("antigravity", repo, "gemini-4-carbon"),
                ["/usr/bin/agy", "-p", "--model", "gemini-4-carbon"],
            )

    def test_print_only_with_explicit_engine_and_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "web"
            repo.mkdir()
            (repo / "DONE.md").write_text("# Done\n- tests pass\n", encoding="utf-8")
            with mock.patch.object(dispatch, "resolve_cli_binary", side_effect=lambda name: name):
                rc = dispatch.main([
                    "--repo", str(repo),
                    "--task", "修复登录超时",
                    "--engine", "codex",
                    "--review",
                    "--print-only",
                ])
            self.assertEqual(rc, 0)

    def test_dispatch_with_review_excludes_writer_engine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "web"
            repo.mkdir()
            fake_proc = mock.Mock(returncode=0)
            with (
                mock.patch.object(dispatch, "resolve_cli_binary", side_effect=lambda name: name),
                mock.patch.object(dispatch.subprocess, "run", return_value=fake_proc) as run_mock,
                mock.patch.object(dispatch.review, "main", return_value=0) as review_mock,
            ):
                rc = dispatch.main([
                    "--repo", str(repo),
                    "--task", "补齐单测",
                    "--engine", "claude",
                    "--review",
                    "--review-slot", "T4",
                ])
            self.assertEqual(rc, 0)
            run_mock.assert_called_once()
            review_mock.assert_called_once_with(
                ["--repo", str(repo.resolve()), "--slot", "T4", "--exclude", "claude"]
            )


if __name__ == "__main__":
    unittest.main()
