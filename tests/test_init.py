"""Tests for first-run setup (`agent-ops init`)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agent_ops import health
from agent_ops import init as init_cmd
from agent_ops import quota
from agent_ops.paths import WorkspacePaths


class InitTests(unittest.TestCase):
    def _make_cli(self, root: Path, name: str, version: str = "9.9.9") -> Path:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / name
        script.write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
        script.chmod(0o755)
        return bin_dir

    def _paths(self, root: Path) -> WorkspacePaths:
        workspace = root / "ws"
        workspace.mkdir(exist_ok=True)
        return WorkspacePaths(workspace_root=workspace, package_root=root / "pkg", home_dir=root)

    def test_init_writes_config_and_local_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_cli(root, "claude")
            env = {"PATH": str(bin_dir)}
            wp = self._paths(root)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = init_cmd.run_init(wp, home_dir=root, env=env, assume_yes=True)
            self.assertEqual(code, 0)
            self.assertTrue(wp.local_dir.is_dir())
            cfg = json.loads(wp.routing_config.read_text(encoding="utf-8"))
            self.assertEqual(cfg["active_engines"], ["claude"])
            self.assertEqual(cfg["excluded_engines"], [])
            self.assertTrue(cfg["updated_at"])
            self.assertIn("将写入", buf.getvalue())
            self.assertTrue(wp.checklist_file.is_file())
            self.assertTrue(wp.root_agents_file.is_file())
            self.assertTrue((wp.workspace_root / "CLAUDE.md").is_symlink())
            for role in ("architect", "builder", "reviewer"):
                self.assertTrue((wp.workspace_root / "skills" / role / "SKILL.md").is_file())
            # Freshly scaffolded prompts & checklist pass anti-bloat health budgets with zero warnings
            h_lines, h_props = health.audit_file_budgets(wp)
            self.assertEqual(h_props, [])
            self.assertFalse(any("OVER" in ln or "WARN" in ln for ln in h_lines))

    def test_init_link_global_skills_preserves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bin_dir = self._make_cli(root, "claude")
            (root / ".claude").mkdir()
            (root / ".codex").mkdir()
            (root / ".gemini" / "config").mkdir(parents=True)
            custom_arch = root / ".agents" / "skills" / "architect" / "SKILL.md"
            custom_arch.parent.mkdir(parents=True)
            custom_arch.write_text("# Custom Architect\n", encoding="utf-8")
            wp = self._paths(root)
            with redirect_stdout(io.StringIO()):
                code = init_cmd.run_init(
                    wp,
                    home_dir=root,
                    env={"PATH": str(bin_dir)},
                    assume_yes=True,
                    link_global_skills=True,
                )
            self.assertEqual(code, 0)
            self.assertEqual(custom_arch.read_text(encoding="utf-8"), "# Custom Architect\n")
            for role in ("architect", "builder", "reviewer"):
                self.assertTrue((root / ".claude" / "skills" / role).is_symlink())
                self.assertTrue((root / ".codex" / "skills" / role).is_symlink())
                self.assertTrue((root / ".gemini" / "config" / "skills" / role).is_symlink())

    def test_init_keeps_existing_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_cli(root, "codex")
            env = {"PATH": str(bin_dir)}
            wp = self._paths(root)
            wp.routing_config.parent.mkdir(parents=True)
            sentinel = '{"keep": "me"}\n'
            wp.routing_config.write_text(sentinel, encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                code = init_cmd.run_init(wp, home_dir=root, env=env, assume_yes=True)
            self.assertEqual(code, 0)
            self.assertEqual(wp.routing_config.read_text(encoding="utf-8"), sentinel)

    def test_init_without_engines_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_bin = root / "bin"
            empty_bin.mkdir()
            env = {"PATH": str(empty_bin)}
            wp = self._paths(root)
            with redirect_stdout(io.StringIO()):
                code = init_cmd.run_init(wp, home_dir=root, env=env, assume_yes=True)
            self.assertEqual(code, 1)
            self.assertFalse(wp.routing_config.exists())

    def test_init_exclude_engine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_cli(root, "claude")
            self._make_cli(root, "codex")
            env = {"PATH": str(bin_dir)}
            wp = self._paths(root)
            with redirect_stdout(io.StringIO()):
                code = init_cmd.run_init(wp, home_dir=root, env=env, exclude=["codex"], assume_yes=True)
            self.assertEqual(code, 0)
            cfg = json.loads(wp.routing_config.read_text(encoding="utf-8"))
            self.assertEqual(cfg["active_engines"], ["claude"])
            self.assertEqual(cfg["excluded_engines"], ["codex"])

    def test_init_unknown_exclude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wp = self._paths(root)
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = init_cmd.run_init(wp, home_dir=root, env={"PATH": ""}, exclude=["nope"], assume_yes=True)
            self.assertEqual(code, 2)
            self.assertIn("未知引擎", err.getvalue())

    def test_normalize_engines_aliases(self) -> None:
        self.assertEqual(
            init_cmd.normalize_engines(["gemini", "agy", "gpt", "claude", "claude"]),
            ["antigravity", "codex", "claude"],
        )

    def test_template_is_a_complete_routing_config(self) -> None:
        cfg = init_cmd.load_template()
        probes = {
            key: {"engine": key, "status": "GREEN", "remaining_percent": 80.0}
            for key in ("antigravity", "claude", "codex")
        }
        routing = quota.resolve_routing(cfg, probes)
        self.assertEqual(routing["topology"], "3-alive")
        self.assertEqual(set(routing["assignments"]), {"T1-high", "T1-medium", "T2", "T3", "T4", "T5", "T6", "T7"})
        self.assertEqual(cfg["pilot_repos"], [])

    def test_init_does_not_hijack_parent_config_and_rejects_empty_workspace(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "config").mkdir()
            (root / "config" / "agent-routing.json").write_text('{"parent": true}\n', encoding="utf-8")
            child = root / "nested-ws"
            child.mkdir()
            prev = Path.cwd()
            try:
                os.chdir(child)
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGENT_OPS_WORKSPACE", None)
                    wp = init_cmd._init_workspace_paths()
                self.assertEqual(wp.workspace_root, child)
            finally:
                os.chdir(prev)

            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                self.assertEqual(init_cmd.main(["--workspace", "   "]), 2)
            self.assertIn("无效工作区路径", err.getvalue())


if __name__ == "__main__":
    unittest.main()
