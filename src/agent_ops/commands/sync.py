"""工作区多 Git 仓库 0 Token 安全基线同步（`agent-ops sync`）。

安全规则：
- 非阻塞排他文件锁（`git-sync.lock`）防止重叠定时任务堆积；子进程放入独立进程组，超时整组终止防僵尸；
- 对所有仓库执行 `git fetch --prune`，但**仅当工作区完全干净且当前位于远端默认主分支**时才执行 `--ff-only` 快进，
  绝不改写开发分支、脏工作区或产生合并提交。
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import math
import os
import signal
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator

from agent_ops.paths import WorkspacePaths

DEFAULT_TIMEOUT_SECONDS = 45.0


class SyncLockBusyError(Exception):
    """Raised when another agent-ops sync process already holds the lock."""


@dataclass(frozen=True)
class RepoSyncResult:
    repo: str
    status: str
    branch: str = ""
    default_branch: str = ""
    before_sha: str = ""
    after_sha: str = ""
    detail: str = ""


@contextlib.contextmanager
def _sync_lock(paths: WorkspacePaths) -> Iterator[None]:
    """Non-blocking exclusive lock so overlapping cron runs never pile up."""
    paths.local_dir.mkdir(parents=True, exist_ok=True)
    lock_file = paths.local_dir / "git-sync.lock"
    with lock_file.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise SyncLockBusyError("another agent-ops sync instance is already running") from exc
            raise
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def discover_git_repos(workspace_root: Path) -> list[Path]:
    """Find top-level and one-level nested git repositories (excluding hidden directories)."""
    if not workspace_root.exists():
        return []
    repos: list[Path] = []
    try:
        top_entries = sorted(workspace_root.iterdir())
    except OSError:
        return []
    for entry in top_entries:
        try:
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            if (entry / ".git").exists():
                repos.append(entry)
                continue
            sub_entries = sorted(entry.iterdir())
        except OSError:
            continue
        for sub in sub_entries:
            try:
                if sub.name.startswith(".") or sub.is_symlink() or not sub.is_dir():
                    continue
                if (sub / ".git").exists():
                    repos.append(sub)
            except OSError:
                continue
    return repos


def _non_interactive_git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["SSH_ASKPASS"] = ""
    env["SSH_ASKPASS_REQUIRE"] = "never"
    env["GCM_INTERACTIVE"] = "never"
    existing_ssh = env.get("GIT_SSH_COMMAND", "").strip()
    if not existing_ssh:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=10"
    elif "batchmode" not in existing_ssh.lower() and existing_ssh.split()[0] in ("ssh", "/usr/bin/ssh"):
        env["GIT_SSH_COMMAND"] = f"{existing_ssh} -o BatchMode=yes"
    return env


def _git(
    repo_dir: Path,
    args: list[str],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run git in its own process group so timeouts terminate SSH/helper descendants cleanly."""
    proc = subprocess.Popen(
        ["git", "-C", str(repo_dir), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_non_interactive_git_env(),
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _has_in_progress_git_op(repo_dir: Path, timeout_s: float) -> bool:
    p = _git(repo_dir, ["rev-parse", "--git-dir"], timeout_s=min(timeout_s, 10.0))
    if p.returncode != 0:
        return True
    git_dir = Path(p.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = repo_dir / git_dir
    markers = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")
    return any((git_dir / m).exists() for m in markers)


def _detect_default_branch(repo_dir: Path, timeout_s: float) -> str:
    """Verify remote default branch directly from origin HEAD; never fall back to stale cache or guess."""
    ls = _git(repo_dir, ["ls-remote", "--symref", "origin", "HEAD"], timeout_s=timeout_s)
    if ls.returncode != 0:
        return ""
    for line in ls.stdout.splitlines():
        # Format: "ref: refs/heads/main\tHEAD"
        if line.startswith("ref: refs/heads/") and "\tHEAD" in line:
            return line.split("\t", 1)[0][len("ref: refs/heads/"):].strip()
    return ""


def sync_single_repo(
    repo_dir: Path,
    workspace_root: Path,
    *,
    fetch_only: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
) -> RepoSyncResult:
    try:
        rel = str(repo_dir.relative_to(workspace_root))
    except ValueError:
        rel = repo_dir.name

    try:
        rem = _git(repo_dir, ["remote"], timeout_s=min(timeout_s, 10.0))
        if rem.returncode != 0:
            return RepoSyncResult(repo=rel, status="error", detail=f"git remote failed: {rem.stderr.strip()}")
        remotes = {ln.strip() for ln in rem.stdout.splitlines() if ln.strip()}
        if "origin" not in remotes:
            return RepoSyncResult(repo=rel, status="skipped_no_origin", detail="no origin remote")

        # Explicit safe refspec + empty --refmap= ignores remote.origin.fetch so local refs/heads/* or tags can never be mutated.
        fetch_proc = _git(
            repo_dir,
            [
                "fetch",
                "--prune",
                "--no-tags",
                "--recurse-submodules=no",
                "--refmap=",
                "origin",
                "+refs/heads/*:refs/remotes/origin/*",
            ],
            timeout_s=timeout_s,
        )
        if fetch_proc.returncode != 0:
            err_msg = (fetch_proc.stderr or fetch_proc.stdout).strip().splitlines()
            return RepoSyncResult(
                repo=rel,
                status="error",
                detail=f"fetch failed: {err_msg[0] if err_msg else 'unknown'}",
            )

        if fetch_only:
            br_proc = _git(repo_dir, ["symbolic-ref", "--quiet", "--short", "HEAD"], timeout_s=min(timeout_s, 10.0))
            branch = br_proc.stdout.strip() if br_proc.returncode == 0 else "HEAD"
            head_short_proc = _git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout_s=min(timeout_s, 10.0))
            before_sha = head_short_proc.stdout.strip() if head_short_proc.returncode == 0 else ""
            return RepoSyncResult(
                repo=rel,
                status="fetched_only",
                branch=branch,
                before_sha=before_sha,
                after_sha=before_sha,
                detail="fetch-only mode",
            )

        # Verify remote default branch BEFORE reading local branch/HEAD/status so no network wait sits between check and merge.
        default_br = _detect_default_branch(repo_dir, timeout_s)
        br_proc = _git(repo_dir, ["symbolic-ref", "--quiet", "HEAD"], timeout_s=min(timeout_s, 10.0))
        full_head_ref = br_proc.stdout.strip() if br_proc.returncode == 0 else ""
        branch = full_head_ref[len("refs/heads/"):] if full_head_ref.startswith("refs/heads/") else "HEAD"
        head_short_proc = _git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout_s=min(timeout_s, 10.0))
        before_sha = head_short_proc.stdout.strip() if head_short_proc.returncode == 0 else ""

        if not default_br:
            return RepoSyncResult(
                repo=rel,
                status="fetched_no_default",
                branch=branch,
                before_sha=before_sha,
                after_sha=before_sha,
                detail="origin default branch could not be verified, fetched only",
            )

        # Keep the offline origin/HEAD cache on the verified default branch (best effort, written only when wrong).
        tracking_ref = f"refs/remotes/origin/{default_br}"
        cached = _git(repo_dir, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], timeout_s=min(timeout_s, 10.0))
        if cached.stdout.strip() != tracking_ref:
            exists = _git(repo_dir, ["rev-parse", "--verify", "--quiet", f"{tracking_ref}^{{commit}}"], timeout_s=min(timeout_s, 10.0))
            if exists.returncode == 0:
                _git(repo_dir, ["symbolic-ref", "refs/remotes/origin/HEAD", tracking_ref], timeout_s=min(timeout_s, 10.0))

        expected_head_ref = f"refs/heads/{default_br}"
        if br_proc.returncode != 0 or full_head_ref != expected_head_ref:
            return RepoSyncResult(
                repo=rel,
                status="fetched_branch",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"on branch {branch} (default: {default_br}), skipped merge",
            )

        if _has_in_progress_git_op(repo_dir, timeout_s):
            return RepoSyncResult(
                repo=rel,
                status="fetched_dirty",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail="merge/rebase in progress, skipped merge",
            )

        st_proc = _git(
            repo_dir,
            ["status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"],
            timeout_s=min(timeout_s, 15.0),
        )
        if st_proc.returncode != 0:
            return RepoSyncResult(
                repo=rel,
                status="error",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"git status failed: {st_proc.stderr.strip()}",
            )
        dirty_lines = [ln for ln in st_proc.stdout.splitlines() if ln.strip()]
        if dirty_lines:
            return RepoSyncResult(
                repo=rel,
                status="fetched_dirty",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"dirty working tree ({len(dirty_lines)} item(s)), fetched only",
            )

        full_remote_ref = f"refs/remotes/origin/{default_br}"
        local_full = _git(repo_dir, ["rev-parse", "--verify", "HEAD^{commit}"], timeout_s=min(timeout_s, 10.0))
        remote_full = _git(
            repo_dir,
            ["rev-parse", "--verify", f"{full_remote_ref}^{{commit}}"],
            timeout_s=min(timeout_s, 10.0),
        )
        if local_full.returncode != 0 or remote_full.returncode != 0:
            return RepoSyncResult(
                repo=rel,
                status="error",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"failed to resolve HEAD or {full_remote_ref}",
            )

        local_sha = local_full.stdout.strip()
        remote_sha = remote_full.stdout.strip()
        if local_sha == remote_sha:
            return RepoSyncResult(
                repo=rel,
                status="up_to_date",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail="already at latest baseline",
            )

        anc = _git(
            repo_dir,
            ["merge-base", "--is-ancestor", local_sha, remote_sha],
            timeout_s=min(timeout_s, 10.0),
        )
        if anc.returncode == 1:
            return RepoSyncResult(
                repo=rel,
                status="fetched_diverged",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"local {branch} ahead or diverged from {full_remote_ref}, fetched only",
            )
        if anc.returncode != 0:
            return RepoSyncResult(
                repo=rel,
                status="error",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"merge-base check failed (rc={anc.returncode}): {anc.stderr.strip()}",
            )

        # Final pre-merge verification of full branch ref & verified local HEAD SHA right before merge.
        recheck_ref = _git(repo_dir, ["symbolic-ref", "--quiet", "HEAD"], timeout_s=min(timeout_s, 10.0))
        recheck_sha = _git(repo_dir, ["rev-parse", "--verify", "HEAD^{commit}"], timeout_s=min(timeout_s, 10.0))
        if (
            recheck_ref.returncode != 0
            or recheck_ref.stdout.strip() != expected_head_ref
            or recheck_sha.returncode != 0
            or recheck_sha.stdout.strip() != local_sha
        ):
            return RepoSyncResult(
                repo=rel,
                status="fetched_branch",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail="HEAD changed concurrently before merge, skipped merge",
            )

        # Merge verified commit SHA with --no-overwrite-ignore and --no-autostash using exact configured timeout.
        ff = _git(
            repo_dir,
            ["merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", remote_sha],
            timeout_s=timeout_s,
        )
        if ff.returncode != 0:
            err_msg = (ff.stderr or ff.stdout).strip().splitlines()
            return RepoSyncResult(
                repo=rel,
                status="error",
                branch=branch,
                default_branch=default_br,
                before_sha=before_sha,
                after_sha=before_sha,
                detail=f"ff-only merge failed: {err_msg[0] if err_msg else 'unknown'}",
            )

        after_short = _git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout_s=min(timeout_s, 10.0))
        after_sha = after_short.stdout.strip() if after_short.returncode == 0 else remote_sha[:7]
        return RepoSyncResult(
            repo=rel,
            status="fast_forwarded",
            branch=branch,
            default_branch=default_br,
            before_sha=before_sha,
            after_sha=after_sha,
            detail=f"{before_sha} -> {after_sha}",
        )
    except subprocess.TimeoutExpired:
        return RepoSyncResult(repo=rel, status="error", detail=f"git timed out after {timeout_s:.0f}s")
    except OSError as exc:
        return RepoSyncResult(repo=rel, status="error", detail=str(exc))


def _normalize_repo_filters(values: list[str] | None, option: str) -> set[str]:
    if values is None:
        return set()
    if isinstance(values, (str, bytes)):
        raise ValueError(f"invalid {option} filter {values!r}: expected a list of relative repo paths")
    filters: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError(f"invalid {option} filter {raw!r}: expected string")
        if raw.strip(" \t") == "":
            raise ValueError(f"{option} filter cannot be empty")
        if "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 or not ch.isprintable() for ch in raw):
            raise ValueError(
                f"invalid {option} filter {raw!r}: backslashes and control characters are not allowed"
            )
        value = raw.strip()
        stripped = value
        while stripped.startswith("./"):
            stripped = stripped[2:]
        segments = [seg for seg in stripped.split("/") if seg]
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or ".." in path.parts or "." in segments:
            raise ValueError(
                f"invalid {option} filter {value!r}: expected a relative repo path without '..' or '.' segments"
            )
        filters.add(path.as_posix())
    return filters


def sync_workspace(
    *,
    paths: WorkspacePaths | None = None,
    repo_filters: list[str] | None = None,
    exclude_repos: list[str] | None = None,
    fetch_only: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[RepoSyncResult]:
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError(f"timeout_s must be finite and > 0, got {timeout_s!r}")
    wp = paths or WorkspacePaths.from_env()
    filters = _normalize_repo_filters(repo_filters, "--repo")
    excludes = _normalize_repo_filters(exclude_repos, "--exclude")

    with _sync_lock(wp):
        unmatched = filters.copy()
        selected: list[tuple[Path, str, bool]] = []
        for repo_dir in discover_git_repos(wp.workspace_root):
            rel = str(repo_dir.relative_to(wp.workspace_root))
            names = {rel, repo_dir.name}
            if filters and filters.isdisjoint(names):
                continue
            unmatched.difference_update(names)
            selected.append((repo_dir, rel, not excludes.isdisjoint(names)))

        if unmatched:
            raise LookupError(f"no workspace repo matched --repo filter: {', '.join(sorted(unmatched))}")

        results = []
        for repo_dir, rel, excluded in selected:
            if excluded:
                results.append(RepoSyncResult(repo=rel, status="skipped_excluded", detail="excluded by --exclude"))
                continue
            results.append(
                sync_single_repo(
                    repo_dir,
                    wp.workspace_root,
                    fetch_only=fetch_only,
                    timeout_s=timeout_s,
                )
            )
        return results


def main(argv: list[str] | None = None, paths: WorkspacePaths | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely sync workspace git repos (fetch all; ff-only merge on clean default branch only)"
    )
    parser.add_argument(
        "--repo",
        action="append",
        dest="repos",
        default=[],
        help="Restrict sync to specific repo name/relative path (repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        dest="excludes",
        default=[],
        help="Skip a repo name/relative path after --repo selection (repeatable)",
    )
    parser.add_argument(
        "--fetch-only",
        action="store_true",
        help="Run safe git fetch --prune origin only without fast-forwarding any local branch",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Per-git-command timeout in seconds (default: {int(DEFAULT_TIMEOUT_SECONDS)})",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print(f"Error: --timeout must be finite and > 0 (got {args.timeout})", file=sys.stderr)
        return 2

    try:
        results = sync_workspace(
            paths=paths,
            repo_filters=args.repos or None,
            exclude_repos=args.excludes or None,
            fetch_only=args.fetch_only,
            timeout_s=args.timeout,
        )
    except (ValueError, LookupError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except SyncLockBusyError as exc:
        print(f"[SYNC] skipped: {exc}", file=sys.stderr)
        return 0

    if args.as_json:
        print(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2))
    else:
        ff_cnt = sum(1 for r in results if r.status == "fast_forwarded")
        up_cnt = sum(1 for r in results if r.status == "up_to_date")
        fetch_cnt = sum(1 for r in results if r.status.startswith("fetched_"))
        skip_cnt = sum(1 for r in results if r.status.startswith("skipped_"))
        err_cnt = sum(1 for r in results if r.status == "error")
        print(
            f"[SYNC] total={len(results)} | fast_forwarded={ff_cnt} | up_to_date={up_cnt} | "
            f"fetched_only={fetch_cnt} | skipped={skip_cnt} | errors={err_cnt}"
        )
        for r in results:
            if r.status in ("fast_forwarded", "error", "skipped_excluded") or r.status.startswith("fetched_"):
                print(f"  - [{r.status}] {r.repo}: {r.detail}")
    return 1 if any(r.status == "error" for r in results) else 0
