"""托管 Git Worktree 六重护栏巡检与安全清理（必须同时通过本地 Git 与 Orca 双重实时证据）。

仅当附属 worktree 同时满足以下 6 项条件时才判定为 `eligible`（`--apply` 时调用 `orca worktree rm --delete-branch`）：
1. 路径边界：位于 `~/orca/workspaces` 托管根下、真实路径无软链别名、不含手工 `.worktrees`；
2. 分支状态：非 `locked`/`prunable`、非 `detached HEAD`、且非远端默认主分支；
3. 干净工作区：`git status --porcelain --untracked-files=all` 完全为空（零修改、零未跟踪文件）；
4. 已完整合入：提交已是 `origin/HEAD` 祖先，或经 `git cherry` + 非空补丁完整覆盖验证已等价合入（支持 squash/rebase）；
5. 宽限期：目录 `mtime` 与 `HEAD` 提交时间距今均已超过 `--min-age-hours`（默认 2 小时）；
6. 空闲证明与防竞态：Orca `worktree list` / `ps` 精确匹配本地 ID 且零活跃 Agent/终端/PTY，删除前二次复核状态未变（防 TOCTOU）。
"""

import json
import math
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from agent_ops.paths import WorkspacePaths, resolve_cli_binary

MANAGED_ROOT = (Path.home() / "orca" / "workspaces").resolve()


def run_command(args):
    try:
        cmd = [resolve_cli_binary(args[0]), *args[1:]] if args else args
        result = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
        return result.returncode, result.stdout.decode()
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return -1, ""


@dataclass(frozen=True)
class Finding:
    path: Path
    reason: str
    stale: bool = False


def _orca_rows(run, cmd):
    rc, out = run(["orca", "worktree", cmd, "--environment", "local", "--limit", "10000", "--json"])
    if rc == 0:
        try:
            data = json.loads(out)
            rows = data["result"]["worktrees"]
            if data["ok"] is True and data["result"]["truncated"] is False and isinstance(rows, list):
                if all(isinstance(row, dict) for row in rows):
                    return rows
        except (KeyError, ValueError, TypeError):
            pass
    return []


def _local_row(rows, path):
    matches = [row for row in rows if row.get("path") == str(path) and row.get("hostId") == "local"]
    return matches[0] if len(matches) == 1 else {}


def _managed_id(run, repo, path, branch):
    rows = _orca_rows(run, "list")
    root = _local_row(rows, repo)
    row = _local_row(rows, path)
    repo_id = root.get("repoId")
    if (not isinstance(repo_id, str) or not repo_id or root.get("isMainWorktree") is not True
            or row.get("repoId") != repo_id or row.get("isMainWorktree") is not False
            or row.get("id") != f"{repo_id}::{path}"):
        return ""
    git_row = row.get("git", {})
    if not isinstance(git_row, dict):
        return ""
    for info in (row, git_row):
        if "branch" in info and info["branch"] not in (branch, "refs/heads/" + branch):
            return ""
    return row["id"]


def _idle(run, path, identity):
    row = _local_row(_orca_rows(run, "ps"), path)
    def explicitly_zero(key):
        return type(row.get(key)) is int and row[key] == 0

    return (row.get("worktreeId") == identity and row.get("workspaceKind") == "git"
            and row.get("status") == "inactive" and row.get("agents") == []
            and row.get("isActive") is False and row.get("hasHostSidebarActivity") is False
            and explicitly_zero("liveTerminalCount") and row.get("hasAttachedPty") is False
            and explicitly_zero("unverifiableTerminalCount"))


def _merged(git, base, head):
    rc, _ = git("merge-base", "--is-ancestor", head, base)
    if rc != 1:
        return rc == 0
    rc, out = git("cherry", base, head)
    lines = out.splitlines()
    if rc or not lines or not all(re.fullmatch(r"- [0-9a-f]{40,64}", line) for line in lines):
        return False
    # cherry omits merges. Require complete coverage and a nonempty patch for every commit.
    rc, commits = git("rev-list", "--parents", f"{base}..{head}")
    parents = [line.split() for line in commits.splitlines()]
    if rc or any(len(pair) != 2 for pair in parents):
        return False
    if {pair[0] for pair in parents} != {line[2:] for line in lines}:
        return False
    return all(git("diff", "--quiet", parent, commit, "--")[0] == 1 for commit, parent in parents)


def _inspect(repo, path, fields, root, now, hours, run, apply, audit_unmanaged):
    def git(*args):
        return run(["git", "--no-optional-locks", "-C", str(path), *args])

    try:
        managed = path.is_relative_to(root) and path != root and ".worktrees" not in path.parts
        if (path == repo or path.resolve(strict=True) != path or not path.is_dir()
                or not managed and (apply or not audit_unmanaged)):
            return Finding(path, "unmanaged-path")
        mtime = path.stat().st_mtime
    except (RuntimeError, OSError):
        return Finding(path, "unmanaged-path")
    if any(field.startswith(("locked", "prunable")) for field in fields):
        return Finding(path, "locked-or-prunable")
    branches = [field.removeprefix("branch ") for field in fields if field.startswith("branch ")]
    if ("detached" in fields or len(branches) != 1 or not branches[0].startswith("refs/heads/")
            or branches[0] == "refs/heads/"):
        rc_s, stamp_s = git("show", "-s", "--format=%ct", "HEAD")
        latest = max(mtime, int(stamp_s.strip())) if (rc_s == 0 and re.fullmatch(r"[0-9]+", stamp_s.strip())) else mtime
        stale_detached = (now - latest) > 7 * 86400
        if stale_detached:
            rc_st, st_out = git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
            is_dirty = rc_st == 0 and bool(st_out)
            rc_ref, ref_s = git("symbolic-ref", "refs/remotes/origin/HEAD")
            ref_s = ref_s.strip()
            rc_h, h_s = git("rev-parse", "--verify", "HEAD")
            h_s = h_s.strip()
            is_merged = (
                rc_ref == 0
                and ref_s.startswith("refs/remotes/origin/")
                and ref_s != "refs/remotes/origin/HEAD"
                and rc_h == 0
                and bool(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", h_s))
                and _merged(git, ref_s, h_s)
            )
            stale_detached = is_dirty or not is_merged
        return Finding(path, "detached-head", stale_detached)
    branch = branches[0].removeprefix("refs/heads/")
    rc, head = git("rev-parse", "--verify", "HEAD")
    head = head.strip()
    if rc or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head) or "HEAD " + head not in fields:
        return Finding(path, "unknown-head")
    rc, stamp = git("show", "-s", "--format=%ct", head)
    if rc or not re.fullmatch(r"[0-9]+", stamp.strip()):
        return Finding(path, "unknown-age")
    age = now - max(mtime, int(stamp))
    stale = age > 7 * 86400
    rc, status = git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    if rc or status:
        return Finding(path, "status-error" if rc else "dirty", stale and not rc)
    rc, ref = git("symbolic-ref", "refs/remotes/origin/HEAD")
    ref = ref.strip()
    if rc or not ref.startswith("refs/remotes/origin/") or ref == "refs/remotes/origin/HEAD":
        return Finding(path, "unknown-default")
    if branch == ref.removeprefix("refs/remotes/origin/"):
        return Finding(path, "default-branch")
    if not _merged(git, ref, head):
        return Finding(path, "unmerged", stale)
    if not managed:
        return Finding(path, "unmanaged-path")
    if age < hours * 3600:
        return Finding(path, "too-recent")
    identity = _managed_id(run, repo, path, branch)
    if not identity:
        return Finding(path, "unknown-id")
    if not _idle(run, path, identity):
        return Finding(path, "active-agent-or-unknown")
    if apply:
        # Recheck local state after the last Orca lookup, immediately before removal.
        rc, fresh = run(["git", "--no-optional-locks", "-C", str(repo), "worktree", "list", "--porcelain", "-z"])
        record = "\0".join([f"worktree {path}", *fields])
        if rc or record not in fresh.rstrip("\0").split("\0\0"):
            return Finding(path, "checkout-changed")
        try:
            if path.resolve(strict=True) != path or path.stat().st_mtime != mtime:
                return Finding(path, "checkout-changed")
        except (OSError, RuntimeError):
            return Finding(path, "checkout-changed")
        rc, status = git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
        if rc or status:
            return Finding(path, "status-error" if rc else "dirty")
        rc, _ = run(["orca", "worktree", "rm", "--environment", "local", "--worktree",
                     "id:" + identity, "--delete-branch"])
        return Finding(path, "remove-failed" if rc else "removed")
    return Finding(path, "eligible")


def scan_worktrees(paths: WorkspacePaths, repos, *, hours=2, apply=False, run=run_command,
                   root=None, now=None, audit_unmanaged=False):
    if not math.isfinite(hours) or hours < 0:
        raise ValueError("--min-age-hours must be finite and >= 0")
    root = (Path(root) if root is not None else (paths.home_dir / "orca" / "workspaces")).resolve()
    now = time.time() if now is None else now
    findings = []
    workspace = paths.workspace_root.resolve()
    for name in repos:
        repo = workspace / name
        if not (repo / ".git").exists():
            continue
        rc, out = run(["git", "--no-optional-locks", "-C", str(repo), "worktree", "list", "--porcelain", "-z"])
        records = out.rstrip("\0").split("\0\0")
        if rc or records[0].split("\0")[0] != f"worktree {repo}":
            findings.append(Finding(repo, "inventory-error"))
            continue
        for record in records[1:]:
            header, *fields = record.split("\0")
            if not header.startswith("worktree "):
                findings.append(Finding(repo, "inventory-error"))
                continue
            path = Path(header[9:])
            findings.append(_inspect(repo, path, fields, root, now, hours, run, apply, audit_unmanaged))
    return findings
