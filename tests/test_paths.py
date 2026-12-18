"""Tests for workspace path resolution."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_ops.paths import WorkspacePaths, _parse_github_url, discover_workspace_root
from agent_ops.signals.scan import _discover_workspace_skills


class WorkspacePathsTests(unittest.TestCase):
    def _paths(self, root: Path) -> WorkspacePaths:
        return WorkspacePaths(workspace_root=root / "ws", package_root=root / "pkg", home_dir=root)

    def test_routing_config_is_always_workspace_owned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wp = self._paths(root)
            (wp.package_root / "config").mkdir(parents=True)
            (wp.package_root / "config" / "agent-routing.json").write_text("{}", encoding="utf-8")
            self.assertEqual(wp.routing_config, wp.workspace_root / "config" / "agent-routing.json")

    def test_checklist_prefers_workspace_then_package(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wp = self._paths(root)
            pkg_checklist = wp.package_root / "config" / "review-checklist.md"
            pkg_checklist.parent.mkdir(parents=True)
            pkg_checklist.write_text("pkg", encoding="utf-8")
            self.assertEqual(wp.checklist_file, pkg_checklist)

            ws_checklist = wp.workspace_root / "config" / "review-checklist.md"
            ws_checklist.parent.mkdir(parents=True)
            ws_checklist.write_text("ws", encoding="utf-8")
            self.assertEqual(wp.checklist_file, ws_checklist)

    def test_checklist_defaults_to_workspace_path_when_nothing_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wp = self._paths(root)
            self.assertEqual(wp.checklist_file, wp.workspace_root / "config" / "review-checklist.md")

    def test_discover_workspace_root_upward_package_parent_and_init_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            nested = ws / "apps" / "web" / "src"
            nested.mkdir(parents=True)
            (ws / "config").mkdir(parents=True)
            (ws / "config" / "agent-routing.json").write_text("{}", encoding="utf-8")

            # Upward walk from nested subdir finds workspace
            self.assertEqual(discover_workspace_root(cwd=nested, package_root=root / "ext-pkg"), ws)

            # Outside workspace (e.g. Orca bot home): falls back to package_root.parent when configured
            bot_home = root / "bot-home"
            bot_home.mkdir()
            in_ws_pkg = ws / "agent-ops"
            (in_ws_pkg / "config").mkdir(parents=True)
            (in_ws_pkg / "config" / "agent-routing.json").write_text('{"pkg": true}', encoding="utf-8")
            (in_ws_pkg / "src" / "agent_ops").mkdir(parents=True)
            self.assertEqual(discover_workspace_root(cwd=bot_home, package_root=in_ws_pkg), ws)
            # Running inside <workspace>/agent-ops or its src/ skips package's own config/agent-routing.json
            self.assertEqual(discover_workspace_root(cwd=in_ws_pkg, package_root=in_ws_pkg), ws)
            self.assertEqual(discover_workspace_root(cwd=in_ws_pkg / "src" / "agent_ops", package_root=in_ws_pkg), ws)

            # Running inside a separate worktree checkout of agent-ops also skips checkout's tracked config
            wt_pkg = root / "orca-wt" / "agent-ops"
            (wt_pkg / "bin").mkdir(parents=True)
            (wt_pkg / "bin" / "agent-ops").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            (wt_pkg / "src" / "agent_ops").mkdir(parents=True)
            (wt_pkg / "src" / "agent_ops" / "paths.py").write_text("# marker\n", encoding="utf-8")
            (wt_pkg / "config").mkdir(parents=True)
            (wt_pkg / "config" / "agent-routing.json").write_text('{"wt": true}', encoding="utf-8")
            self.assertEqual(discover_workspace_root(cwd=wt_pkg, package_root=in_ws_pkg), ws)

            # init mode (include_package_parent=False) initializes current dir instead of jumping to package parent
            fresh_dir = root / "fresh-cluster"
            fresh_dir.mkdir()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_OPS_WORKSPACE", None)
                wp_init = WorkspacePaths.from_env(
                    package_root=in_ws_pkg,
                    home_dir=root,
                    cwd=fresh_dir,
                    include_package_parent=False,
                )
            self.assertEqual(wp_init.workspace_root, fresh_dir)

    def test_local_and_github_repos_auto_discover_and_respect_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "ws"
            pkg = ws / "agent-ops"
            (pkg / ".git").mkdir(parents=True)
            (ws / ".hidden-repo" / ".git").mkdir(parents=True)
            (ws / "web" / ".git").mkdir(parents=True)
            (ws / "services" / "api.js" / ".git").mkdir(parents=True)
            (ws / "web" / ".git" / "config").write_text(
                '[remote "origin"]\n\turl = https://github.com/acme/web.git\n',
                encoding="utf-8",
            )
            (ws / "services" / "api.js" / ".git" / "config").write_text(
                '[remote "origin"]\n\turl = git@github.com:acme/api.js.git\n',
                encoding="utf-8",
            )

            wp = WorkspacePaths(workspace_root=ws, package_root=pkg, home_dir=root)
            # Zero-config auto-discovery (skips agent-ops itself and hidden dirs)
            self.assertEqual(wp.local_repos(), ("services/api.js", "web"))
            self.assertEqual(wp.github_repos(), ("acme/api.js", "acme/web"))

            # Empty pilot_repos (fresh `agent-ops init`) also auto-discovers
            wp.routing_config.parent.mkdir(parents=True, exist_ok=True)
            wp.routing_config.write_text(json.dumps({"pilot_repos": []}), encoding="utf-8")
            self.assertEqual(wp.local_repos(), ("services/api.js", "web"))
            self.assertEqual(wp.github_repos(), ("acme/api.js", "acme/web"))

            # Explicit pilot_repos overrides auto-discovery
            wp.routing_config.write_text(
                json.dumps({
                    "pilot_repos": [
                        {"name": "web", "path": str(ws / "web"), "github": "custom-org/web-app"}
                    ]
                }),
                encoding="utf-8",
            )
            self.assertEqual(wp.local_repos(), ("web",))
            self.assertEqual(wp.github_repos(), ("custom-org/web-app",))

    def test_discover_workspace_skills_supports_generic_and_prefixed_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "ws"
            (ws / "skills" / "deploy-check").mkdir(parents=True)
            (ws / "skills" / "deploy-check" / "SKILL.md").write_text("# Deploy\n", encoding="utf-8")
            (ws / "team-skills" / "skills" / "ui-audit").mkdir(parents=True)
            (ws / "team-skills" / "skills" / "ui-audit" / "SKILL.md").write_text("# UI\n", encoding="utf-8")
            wp = WorkspacePaths(workspace_root=ws, package_root=root / "pkg", home_dir=root)
            self.assertEqual(
                _discover_workspace_skills(wp),
                {
                    "deploy-check": "skills/deploy-check/SKILL.md",
                    "ui-audit": "team-skills/skills/ui-audit/SKILL.md",
                },
            )
            # Hidden .*-skills directories are ignored
            (ws / ".archived-skills" / "skills" / "old").mkdir(parents=True)
            (ws / ".archived-skills" / "skills" / "old" / "SKILL.md").write_text("# Old\n", encoding="utf-8")
            self.assertNotIn("old", _discover_workspace_skills(wp))

    def test_github_url_strict_host_and_gitfile_multi_fetch_config(self) -> None:
        # Reject host spoofing, port-as-owner, and traversal segments
        for bad in (
            "https://evilgithub.com/acme/web.git",
            "git@evilgithub.com:acme/web.git",
            "https://gitlab.example.com/github.com/acme/web.git",
            "https://github.com:8443/acme",
            "https://github.com/../web.git",
            "git@github.com:acme/..",
        ):
            self.assertIsNone(_parse_github_url(bad), bad)
        self.assertEqual(_parse_github_url("ssh://git@github.com:22/acme/web.git"), "acme/web")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "ws"
            # Main gitdir with boolean `bare` and duplicate `fetch` keys + worktree `.git` file + commondir
            common_git = root / "bare-store" / "sub.git"
            wt_git = common_git / "worktrees" / "sub-wt"
            wt_git.mkdir(parents=True)
            (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
            (common_git / "config").write_text(
                "[core]\n\tbare\n"
                '[remote "origin"]\n'
                "\turl = ssh://git@github.com:22/acme/sub.repo.git\n"
                "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
                "\tfetch = +refs/tags/*:refs/tags/*\n",
                encoding="utf-8",
            )
            sub = ws / "sub"
            sub.mkdir(parents=True)
            (sub / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")

            # Outside symlink inside workspace must be rejected; symlinked workspace entry must succeed
            outside = root / "outside-repo"
            (outside / ".git").mkdir(parents=True)
            (ws / "escape").symlink_to(outside)
            ws_alias = root / "ws-link"
            ws_alias.symlink_to(ws)

            wp = WorkspacePaths(workspace_root=ws.resolve(), package_root=root / "pkg", home_dir=root)
            wp.routing_config.parent.mkdir(parents=True, exist_ok=True)
            wp.routing_config.write_text(
                json.dumps({
                    "pilot_repos": [
                        {"name": "escape", "path": str(ws / "escape")},
                        {"name": "sub", "path": str(ws_alias / "sub")},
                        {"name": "explicit", "path": "explicit", "github": "acme/explicit"},
                    ]
                }),
                encoding="utf-8",
            )
            self.assertEqual(wp.local_repos(), ("sub", "explicit"))
            self.assertEqual(wp.github_repos(), ("acme/sub.repo", "acme/explicit"))


if __name__ == "__main__":
    unittest.main()
