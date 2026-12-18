"""Tests for the read-only environment check (`agent-ops doctor`)."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agent_ops import doctor
from agent_ops.paths import WorkspacePaths


class DoctorTests(unittest.TestCase):
    def _make_cli(self, root: Path, name: str, version: str = "9.9.9") -> Path:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / name
        script.write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
        script.chmod(0o755)
        return bin_dir

    def test_find_cli_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_cli(root, "claude", "2.1.351")
            env = {"PATH": str(bin_dir)}
            binary = doctor._find_cli("claude", root / "home", env)
            self.assertEqual(binary, str(bin_dir / "claude"))
            self.assertEqual(doctor._cli_version(binary, env), "2.1.351")

    def test_find_cli_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "bin").mkdir()
            env = {"PATH": str(root / "bin")}
            self.assertIsNone(doctor._find_cli("codex", root, env))

    def test_count_git_repos_depth_two(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a" / ".git").mkdir(parents=True)
            (root / "group" / "b" / ".git").mkdir(parents=True)
            (root / "plain").mkdir()
            (root / ".hidden" / ".git").mkdir(parents=True)
            self.assertEqual(doctor.count_git_repos(root), 2)

    def test_collect_engine_hints_with_injected_probes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_cli(root, "claude")
            env = {"PATH": str(bin_dir)}
            workspace = root / "ws"
            workspace.mkdir()
            wp = WorkspacePaths(workspace_root=workspace, package_root=root / "pkg", home_dir=root)
            report = doctor.collect(
                wp,
                home_dir=root,
                env=env,
                probes={
                    "claude": {"status": "RED", "remaining_percent": 0.0, "note": "Claude 凭证掉线（Sign in again）"},
                    "codex": {"status": "GREEN", "remaining_percent": 80.0, "note": ""},
                    "antigravity": {"status": "GREEN", "remaining_percent": 50.0, "note": ""},
                },
            )
            text = doctor.render(report)

        claude = next(e for e in report.engines if e.key == "claude")
        self.assertEqual(claude.quota_status, "RED")
        self.assertIn("登录", claude.hint)
        codex = next(e for e in report.engines if e.key == "codex")
        self.assertIsNone(codex.cli.binary)
        self.assertIn("未安装", codex.hint)
        antigravity = next(e for e in report.engines if e.key == "antigravity")
        self.assertIsNone(antigravity.quota_status)
        self.assertIn("agent-ops doctor", text)
        self.assertIn("1 家引擎全部不可用", text)

    def test_thresholds_fall_back_to_defaults(self) -> None:
        wp = WorkspacePaths(
            workspace_root=Path("/nonexistent-agent-ops-ws"),
            package_root=Path("/nonexistent-agent-ops-pkg"),
            home_dir=Path("/nonexistent-agent-ops-home"),
        )
        self.assertEqual(doctor._thresholds(wp), (doctor.DEFAULT_GREEN_MIN, doctor.DEFAULT_YELLOW_MIN))

    def test_cli_display_avoids_duplicate_command(self) -> None:
        self.assertEqual(doctor.cli_display(doctor.CliCheck("codex", "codex", "codex-cli 0.178.0")), "codex-cli 0.178.0")
        self.assertEqual(doctor.cli_display(doctor.CliCheck("agy", "agy", "1.5.32")), "agy 1.5.32")
        self.assertEqual(doctor.cli_display(doctor.CliCheck("claude", None, None)), "未安装")

    def test_main_no_quota_runs_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wp = WorkspacePaths(workspace_root=root, package_root=root, home_dir=root)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = doctor.main(["--no-quota"], paths=wp)
            self.assertEqual(code, 0)
            self.assertIn("agent-ops doctor", buf.getvalue())
            self.assertIn("宿主", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
