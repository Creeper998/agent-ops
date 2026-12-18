"""Unit tests for safe zero-token git baseline sync using real local bare remotes."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops import sync  # noqa: E402
from agent_ops.paths import WorkspacePaths  # noqa: E402


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class WorkspaceSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = self.root / "ws"
        self.remotes = self.root / "remotes"
        self.ws.mkdir()
        self.remotes.mkdir()
        self.paths = WorkspacePaths(self.ws, self.root / "pkg", self.root / "home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_repo_with_origin(self, rel_path: str) -> tuple[Path, Path]:
        bare = self.remotes / f"{rel_path.replace('/', '_')}.git"
        bare.mkdir(parents=True)
        _run_git(bare, "init", "--bare", "-b", "main")

        seed = self.root / f"seed_{rel_path.replace('/', '_')}"
        seed.mkdir(parents=True)
        _run_git(seed, "init", "-b", "main")
        _run_git(seed, "config", "user.email", "test@example.com")
        _run_git(seed, "config", "user.name", "Test")
        (seed / "README.md").write_text("v1\n", encoding="utf-8")
        _run_git(seed, "add", "README.md")
        _run_git(seed, "commit", "-m", "init")
        _run_git(seed, "remote", "add", "origin", str(bare))
        _run_git(seed, "push", "-u", "origin", "main")

        clone_dir = self.ws / rel_path
        clone_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", str(bare), str(clone_dir)], capture_output=True, text=True, check=True)
        _run_git(clone_dir, "config", "user.email", "test@example.com")
        _run_git(clone_dir, "config", "user.name", "Test")
        return clone_dir, seed

    def _push_upstream_commit(self, seed: Path, filename: str, content: str, msg: str) -> str:
        (seed / filename).write_text(content, encoding="utf-8")
        _run_git(seed, "add", filename)
        _run_git(seed, "commit", "-m", msg)
        _run_git(seed, "push", "origin", "main")
        return _run_git(seed, "rev-parse", "--short", "HEAD")

    def test_sync_fast_forwards_clean_main_and_protects_dirty_branch_and_diverged(self) -> None:
        # 1) Clean repo behind origin -> fast-forwarded
        clean_repo, clean_seed = self._make_repo_with_origin("repo-clean")
        new_sha = self._push_upstream_commit(clean_seed, "README.md", "v2\n", "upstream v2")

        # 2) Nested clean repo already up-to-date
        nested_repo, _ = self._make_repo_with_origin("group/repo-nested")

        # 3) Dirty repo on main -> fetched only, working tree untouched
        dirty_repo, dirty_seed = self._make_repo_with_origin("repo-dirty")
        self._push_upstream_commit(dirty_seed, "upstream.txt", "new\n", "upstream change")
        (dirty_repo / "README.md").write_text("local edit\n", encoding="utf-8")
        dirty_before = _run_git(dirty_repo, "rev-parse", "HEAD")

        # 4) Feature branch repo -> fetched only, branch preserved
        feat_repo, feat_seed = self._make_repo_with_origin("repo-feat")
        _run_git(feat_repo, "checkout", "-b", "feat/work")
        self._push_upstream_commit(feat_seed, "upstream.txt", "new\n", "upstream change")
        feat_before = _run_git(feat_repo, "rev-parse", "HEAD")

        # 5) Diverged local main -> fetched only, local commit preserved
        div_repo, div_seed = self._make_repo_with_origin("repo-diverged")
        self._push_upstream_commit(div_seed, "upstream.txt", "u\n", "upstream commit")
        (div_repo / "local.txt").write_text("l\n", encoding="utf-8")
        _run_git(div_repo, "add", "local.txt")
        _run_git(div_repo, "commit", "-m", "local commit")
        div_before = _run_git(div_repo, "rev-parse", "HEAD")

        # 6) Local-only repo without origin -> skipped cleanly
        local_only = self.ws / "agent-ops"
        local_only.mkdir()
        _run_git(local_only, "init", "-b", "main")

        results = {r.repo: r for r in sync.sync_workspace(paths=self.paths)}
        self.assertEqual(results["repo-clean"].status, "fast_forwarded")
        self.assertEqual(results["repo-clean"].after_sha, new_sha)
        self.assertEqual((clean_repo / "README.md").read_text(encoding="utf-8"), "v2\n")

        self.assertEqual(results["group/repo-nested"].status, "up_to_date")
        self.assertEqual(_run_git(nested_repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")

        self.assertEqual(results["repo-dirty"].status, "fetched_dirty")
        self.assertEqual(_run_git(dirty_repo, "rev-parse", "HEAD"), dirty_before)
        self.assertEqual((dirty_repo / "README.md").read_text(encoding="utf-8"), "local edit\n")

        self.assertEqual(results["repo-feat"].status, "fetched_branch")
        self.assertEqual(_run_git(feat_repo, "rev-parse", "--abbrev-ref", "HEAD"), "feat/work")
        self.assertEqual(_run_git(feat_repo, "rev-parse", "HEAD"), feat_before)

        self.assertEqual(results["repo-diverged"].status, "fetched_diverged")
        self.assertEqual(_run_git(div_repo, "rev-parse", "HEAD"), div_before)

        self.assertEqual(results["agent-ops"].status, "skipped_no_origin")

    def test_fetch_only_and_cli_json_output(self) -> None:
        clean_repo, clean_seed = self._make_repo_with_origin("repo-fetch-only")
        before = _run_git(clean_repo, "rev-parse", "HEAD")
        self._push_upstream_commit(clean_seed, "README.md", "v2\n", "upstream v2")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sync.main(["--fetch-only", "--repo", "repo-fetch-only", "--json"], paths=self.paths)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["status"], "fetched_only")
        self.assertEqual(_run_git(clean_repo, "rev-parse", "HEAD"), before)

    def test_repeated_excludes_match_name_and_exact_nested_path_before_git(self) -> None:
        self._make_repo_with_origin("other/demo-chain")
        self._make_repo_with_origin("group/repo-nested")
        included, _ = self._make_repo_with_origin("other/repo-nested")

        for name, path in (
            ("demo-chain", "group/repo-nested"),
            ("demo-chain/", "./group/repo-nested/"),
            ("./demo-chain", "group//repo-nested/"),
        ):
            with self.subTest(name=name, path=path):
                stdout = io.StringIO()
                with redirect_stdout(stdout), patch.object(sync, "_git", wraps=sync._git) as git:
                    rc = sync.main(["--exclude", name, "--exclude", path], paths=self.paths)

                self.assertEqual(rc, 0)
                output = stdout.getvalue()
                self.assertIn("up_to_date=1", output)
                self.assertIn("skipped=2 | errors=0", output)
                self.assertIn("[skipped_excluded] other/demo-chain: excluded by --exclude", output)
                self.assertIn("[skipped_excluded] group/repo-nested: excluded by --exclude", output)
                self.assertEqual({call.args[0] for call in git.call_args_list}, {included})
                self.assertTrue(any(call.args[1][0] == "fetch" for call in git.call_args_list))

    def test_missing_exclude_is_silently_ignored(self) -> None:
        self._make_repo_with_origin("repo-present")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = sync.main(["--fetch-only", "--exclude", "repo-removed"], paths=self.paths)

        self.assertEqual(rc, 0)
        self.assertIn("fetched_only=1 | skipped=0 | errors=0", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_invalid_filters_raise_value_error_and_return_usage_error(self) -> None:
        bad_values = (
            "",
            "  \t",
            "/",
            "/foo",
            ".",
            "./",
            "..",
            "../foo",
            "group/../foo",
            "demo-chain/.",
            "group/./repo-nested",
            "\\",
            "group\\repo-nested",
            "demo-chain\\",
            "..\\demo-chain",
            "\x00",
            "demo-chain\x00",
            "repo\nother",
            "demo-chain\n",
            "\x1fdemo-chain",
            "\x7f",
        )
        for option, parameter in (("--repo", "repo_filters"), ("--exclude", "exclude_repos")):
            with self.assertRaises(ValueError):
                sync.sync_workspace(paths=self.paths, **{parameter: "demo-chain"})  # type: ignore[arg-type]
            for value in bad_values:
                with self.subTest(option=option, value=value):
                    with self.assertRaises(ValueError) as error:
                        sync.sync_workspace(paths=self.paths, **{parameter: ["valid-name", value]})
                    message = str(error.exception)
                    if value.strip(" \t"):
                        self.assertIn(f"invalid {option} filter {value!r}", message)
                    else:
                        self.assertEqual(message, f"{option} filter cannot be empty")

                    if "\x00" not in value:
                        stderr = io.StringIO()
                        with redirect_stderr(stderr):
                            rc = sync.main([option, "valid-name", option, value], paths=self.paths)
                        self.assertEqual(rc, 2)
                        self.assertEqual(stderr.getvalue(), f"Error: {message}\n")

    def test_exclude_takes_precedence_after_repo_validation(self) -> None:
        self._make_repo_with_origin("group/demo-chain")
        self._make_repo_with_origin("repo-unselected")
        args = [
            "--repo", "demo-chain/",
            "--repo", "./group//demo-chain/",
            "--exclude", "./group/demo-chain/",
        ]
        stdout = io.StringIO()
        with redirect_stdout(stdout), patch.object(sync, "_git") as git:
            rc = sync.main([*args, "--json"], paths=self.paths)

        self.assertEqual(rc, 0)
        git.assert_not_called()
        data = json.loads(stdout.getvalue())
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["repo"], "group/demo-chain")
        self.assertEqual(data[0]["status"], "skipped_excluded")
        self.assertEqual(data[0]["detail"], "excluded by --exclude")

        stderr = io.StringIO()
        with redirect_stderr(stderr), patch.object(sync, "_git") as git:
            rc = sync.main([*args, "--repo", "repo-missing", "--exclude", "repo-missing"], paths=self.paths)

        self.assertEqual(rc, 2)
        self.assertEqual(stderr.getvalue(), "Error: no workspace repo matched --repo filter: repo-missing\n")
        git.assert_not_called()

    def test_sync_workspace_direct_api_exclude_and_combo(self) -> None:
        self._make_repo_with_origin("group/demo-chain")
        self._make_repo_with_origin("repo-keep")
        with patch.object(sync, "_git", wraps=sync._git) as git:
            results = sync.sync_workspace(
                paths=self.paths,
                exclude_repos=["demo-chain/", "missing-repo"],
                fetch_only=True,
            )
        by_repo = {r.repo: r for r in results}
        self.assertEqual(by_repo["group/demo-chain"].status, "skipped_excluded")
        self.assertEqual(by_repo["repo-keep"].status, "fetched_only")
        self.assertEqual({call.args[0].name for call in git.call_args_list}, {"repo-keep"})

        with patch.object(sync, "_git") as git:
            combo = sync.sync_workspace(
                paths=self.paths,
                repo_filters=["./group/demo-chain/"],
                exclude_repos=["demo-chain"],
            )
            self.assertEqual(len(combo), 1)
            self.assertEqual(combo[0].status, "skipped_excluded")
            git.assert_not_called()

            with self.assertRaises(LookupError):
                sync.sync_workspace(
                    paths=self.paths,
                    repo_filters=["repo-missing"],
                    exclude_repos=["repo-missing"],
                )
            git.assert_not_called()

    def test_leftover_rebase_head_does_not_block_but_active_rebase_does(self) -> None:
        repo, seed = self._make_repo_with_origin("repo-rebase")
        (repo / ".git" / "REBASE_HEAD").write_text(_run_git(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")
        self._push_upstream_commit(seed, "a.txt", "a\n", "a")
        self.assertEqual(sync.sync_single_repo(repo, self.ws).status, "fast_forwarded")

        self._push_upstream_commit(seed, "b.txt", "b\n", "b")
        for marker in ("rebase-merge", "rebase-apply"):
            (repo / ".git" / marker).mkdir()
            res = sync.sync_single_repo(repo, self.ws)
            self.assertEqual((res.status, res.detail), ("fetched_dirty", "merge/rebase in progress, skipped merge"))
            (repo / ".git" / marker).rmdir()

    def test_sync_calibrates_origin_head_only_when_wrong_and_writable(self) -> None:
        repo, _seed = self._make_repo_with_origin("repo-head")
        head = "refs/remotes/origin/HEAD"
        main = "refs/remotes/origin/main"
        real_git = sync._git
        writes: list[list[str]] = []

        def spy(repo_dir, args, **kwargs):
            if args[:2] == ["symbolic-ref", head]:
                writes.append(args)
            return real_git(repo_dir, args, **kwargs)

        with patch.object(sync, "_git", spy):
            sync.sync_single_repo(repo, self.ws)
            self.assertEqual(writes, [])

            _run_git(repo, "symbolic-ref", "--delete", head)
            sync.sync_single_repo(repo, self.ws, fetch_only=True)
            self.assertEqual(writes, [])
            with patch.object(sync, "_detect_default_branch", return_value="ghost"):
                sync.sync_single_repo(repo, self.ws)
            self.assertEqual(writes, [])
            sync.sync_single_repo(repo, self.ws)
            self.assertEqual(_run_git(repo, "symbolic-ref", head), main)

            # A stale target is corrected even when the checkout is not on the default branch.
            _run_git(repo, "symbolic-ref", head, "refs/remotes/origin/old")
            _run_git(repo, "checkout", "-b", "side")
            self.assertEqual(sync.sync_single_repo(repo, self.ws).status, "fetched_branch")
            self.assertEqual(_run_git(repo, "symbolic-ref", head), main)
            self.assertEqual(len(writes), 2)

    def test_sync_protects_ignored_file_and_rejects_empty_repo_and_nan_timeout(self) -> None:
        # 1) Local ignored .env file must NOT be overwritten when upstream starts tracking .env
        repo, seed = self._make_repo_with_origin("repo-ignored")
        (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
        _run_git(repo, "add", ".gitignore")
        _run_git(repo, "commit", "-m", "ignore env")
        _run_git(repo, "push", "origin", "main")
        (repo / ".env").write_text("SECRET=local_keep\n", encoding="utf-8")

        _run_git(seed, "pull", "--ff-only", "origin", "main")
        (seed / ".env").write_text("SECRET=upstream_overwrite\n", encoding="utf-8")
        _run_git(seed, "add", "-f", ".env")
        _run_git(seed, "commit", "-m", "track env upstream")
        _run_git(seed, "push", "origin", "main")

        res = sync.sync_single_repo(repo, self.ws)
        self.assertEqual(res.status, "error")
        self.assertEqual((repo / ".env").read_text(encoding="utf-8"), "SECRET=local_keep\n")

        # 2) Empty --repo, unmatched --repo, and nan/inf --timeout return exit code 2
        self.assertEqual(sync.main(["--repo", ""], paths=self.paths), 2)
        self.assertEqual(sync.main(["--repo", "nonexistent-repo"], paths=self.paths), 2)
        self.assertEqual(sync.main(["--timeout", "nan"], paths=self.paths), 2)
        self.assertEqual(sync.main(["--timeout", "inf"], paths=self.paths), 2)

        # 3) Local tag named origin/main cannot hijack refs/remotes/origin/main
        tag_repo, tag_seed = self._make_repo_with_origin("repo-tag")
        real_new = self._push_upstream_commit(tag_seed, "README.md", "real_v2\n", "real v2")
        _run_git(tag_repo, "tag", "origin/main", "HEAD")
        res_tag = sync.sync_single_repo(tag_repo, self.ws)
        self.assertEqual(res_tag.status, "fast_forwarded")
        self.assertEqual(res_tag.after_sha, real_new)
        self.assertEqual((tag_repo / "README.md").read_text(encoding="utf-8"), "real_v2\n")

        # 4) Custom forced remote.origin.fetch mapping into refs/heads/* cannot mutate local branches during fetch
        refmap_repo, refmap_seed = self._make_repo_with_origin("repo-refmap")
        _run_git(refmap_repo, "branch", "side", "HEAD")
        side_before = _run_git(refmap_repo, "rev-parse", "refs/heads/side")
        _run_git(refmap_repo, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/side")
        self._push_upstream_commit(refmap_seed, "up.txt", "changed\n", "upstream change")
        res_rm = sync.sync_single_repo(refmap_repo, self.ws, fetch_only=True)
        self.assertEqual(res_rm.status, "fetched_only")
        self.assertEqual(_run_git(refmap_repo, "rev-parse", "refs/heads/side"), side_before)

        # 5) Mixed valid + misspelled --repo filter fails before syncing with exit code 2
        self.assertEqual(sync.main(["--repo", "repo-tag", "--repo", "missing-repo"], paths=self.paths), 2)


if __name__ == "__main__":
    unittest.main()
