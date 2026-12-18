"""周期性磁盘与工作区清理工具（`agent-ops prune`，默认严格只读 dry-run，显式 `--apply` 才执行删除）。

覆盖三类安全清理：
1. 超期 Codex 会话日志（默认保留 14 天，校验非软链普通文件）；
2. 超期 `Agent-photo/` 历史截图（默认保留 4 天，自动保护含“参考/原图/keep”及同目录 `.keep` 的文件）；
3. 六重护栏核验通过的已合并空闲托管 Git Worktree（`--worktrees`）。
"""

from __future__ import annotations

import argparse
import errno
import math
from collections import Counter
import os
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_ops.commands import worktrees
from agent_ops.paths import WorkspacePaths

PHOTO_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
PROTECTED_NAME_MARKERS = ("原图", "original", "reference", "参考", "keep")


@dataclass(frozen=True)
class PruneResult:
    candidates: int
    deleted: int
    freed_bytes: int
    kept: int
    dry_run: bool
    skipped_protected: int = 0
    skipped_missing: int = 0
    errors: tuple[str, ...] = field(default_factory=tuple)
    candidate_paths: tuple[str, ...] = field(default_factory=tuple)
    protected_paths: tuple[str, ...] = field(default_factory=tuple)


def _is_protected_name(name: str) -> bool:
    low = name.lower()
    return any(marker in low for marker in PROTECTED_NAME_MARKERS)


def _dir_has_keep_marker(dir_fd: int) -> tuple[bool, str | None]:
    """Fail-closed .keep detection: only FileNotFoundError means absent; any other OSError protects the dir."""
    try:
        os.lstat(".keep", dir_fd=dir_fd)
        return True, None
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return True, f"读取 .keep 标记失败，已按受保护目录跳过：{exc}"


def _open_root_nofollow(root: Path) -> tuple[int | None, str | None]:
    """Open `root` strictly without following symlinks on `root` itself.
    Returns (dir_fd, error_message). (None, None) means root does not exist."""
    parent = root.parent
    try:
        parent_fd = os.open(str(parent), os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"无法打开父目录 {parent}: {exc}"

    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        root_fd = os.open(root.name, flags, dir_fd=parent_fd)
        return root_fd, None
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return None, f"安全拦截：目标根目录是软链接或非目录，已拒绝清理（{root}）"
        return None, f"无法安全打开目录 {root}: {exc}"
    finally:
        os.close(parent_fd)


def _prune_tree_secure(
    root: Path,
    *,
    mode: str,
    days: int,
    apply: bool,
    now_ts: float | None = None,
) -> PruneResult:
    if days < 0:
        raise ValueError(f"days must be >= 0, got {days}")

    root_fd, open_err = _open_root_nofollow(root)
    if open_err is not None:
        return PruneResult(
            candidates=0,
            deleted=0,
            freed_bytes=0,
            kept=0,
            dry_run=not apply,
            errors=(open_err,),
        )
    if root_fd is None:
        return PruneResult(candidates=0, deleted=0, freed_bytes=0, kept=0, dry_run=not apply)

    cutoff = (now_ts if now_ts is not None else time.time()) - days * 86400
    candidates = 0
    deleted = 0
    freed_bytes = 0
    kept = 0
    skipped_protected = 0
    skipped_missing = 0
    errors: list[str] = []
    candidate_paths: list[str] = []
    protected_paths: list[str] = []

    def _walk(dir_fd: int, rel_prefix: str, protected_ancestor: bool) -> bool:
        """Walk relative to `dir_fd` using O_NOFOLLOW; return True iff >=1 file was deleted in this subtree."""
        nonlocal candidates, deleted, freed_bytes, kept, skipped_protected, skipped_missing
        keep_here = False
        if mode == "photos" and not protected_ancestor:
            keep_here, keep_err = _dir_has_keep_marker(dir_fd)
            if keep_err is not None:
                errors.append(f"{rel_prefix or '.'}: {keep_err}")
        is_protected_dir = protected_ancestor or keep_here
        deleted_here = False

        try:
            entries = sorted(os.listdir(dir_fd))
        except OSError as exc:
            errors.append(f"{rel_prefix or '.'}: {exc}")
            return False

        for name in entries:
            rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except FileNotFoundError:
                skipped_missing += 1
                continue
            except OSError as exc:
                errors.append(f"{rel_path}: {exc}")
                continue

            if stat.S_ISLNK(st.st_mode):
                continue

            if stat.S_ISDIR(st.st_mode):
                flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
                try:
                    child_fd = os.open(name, flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    skipped_missing += 1
                    continue
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        errors.append(f"{rel_path}: 检测到软链接目录替换，已跳过")
                    else:
                        errors.append(f"{rel_path}: {exc}")
                    continue
                try:
                    child_protected = is_protected_dir or (mode == "photos" and _is_protected_name(name))
                    child_deleted = _walk(child_fd, rel_path, child_protected)
                finally:
                    os.close(child_fd)

                if apply and child_deleted:
                    deleted_here = True
                    try:
                        os.rmdir(name, dir_fd=dir_fd)
                    except OSError:
                        pass
                continue

            if not stat.S_ISREG(st.st_mode):
                continue

            suffix = Path(name).suffix.lower()
            if mode == "codex":
                if suffix != ".jsonl":
                    continue
            else:
                if name == ".keep":
                    continue
                if is_protected_dir or suffix not in PHOTO_EXTENSIONS or _is_protected_name(name):
                    skipped_protected += 1
                    protected_paths.append(rel_path)
                    continue

            if st.st_mtime < cutoff:
                candidates += 1
                candidate_paths.append(rel_path)
                if apply:
                    try:
                        os.unlink(name, dir_fd=dir_fd)
                        deleted += 1
                        freed_bytes += st.st_size
                        deleted_here = True
                    except FileNotFoundError:
                        skipped_missing += 1
                    except OSError as exc:
                        errors.append(f"{rel_path}: {exc}")
                else:
                    freed_bytes += st.st_size
            else:
                kept += 1

        return deleted_here

    try:
        _walk(root_fd, "", False)
    finally:
        os.close(root_fd)

    return PruneResult(
        candidates=candidates,
        deleted=deleted,
        freed_bytes=freed_bytes,
        kept=kept,
        dry_run=not apply,
        skipped_protected=skipped_protected,
        skipped_missing=skipped_missing,
        errors=tuple(errors),
        candidate_paths=tuple(candidate_paths),
        protected_paths=tuple(protected_paths),
    )


def prune_codex_sessions(
    days: int = 14,
    apply: bool = False,
    paths: WorkspacePaths | None = None,
    now_ts: float | None = None,
) -> PruneResult:
    wp = paths or WorkspacePaths.from_env()
    return _prune_tree_secure(wp.codex_sessions_dir, mode="codex", days=days, apply=apply, now_ts=now_ts)


def prune_agent_photos(
    days: int = 4,
    apply: bool = False,
    paths: WorkspacePaths | None = None,
    now_ts: float | None = None,
) -> PruneResult:
    wp = paths or WorkspacePaths.from_env()
    return _prune_tree_secure(wp.agent_photo_dir, mode="photos", days=days, apply=apply, now_ts=now_ts)


def main(argv: list[str] | None = None, paths: WorkspacePaths | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safe periodic cleaner for expired Codex session logs or Agent-photo screenshots"
    )
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--worktrees", action="store_true", help="Inspect merged Orca pilot worktrees")
    parser.add_argument("--min-age-hours", type=float, help="Worktree grace period (default: 2 hours)")
    targets.add_argument(
        "--photos",
        action="store_true",
        help="Target Agent-photo/ screenshots instead of Codex session logs (default retention: 4d)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Retention window in days (default: 4 for --photos, 14 for Codex sessions)",
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        help="Read-only preview without deleting any files (default)",
    )
    mode_grp.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete expired files (default is strictly read-only dry-run)",
    )
    args = parser.parse_args(argv)
    if args.min_age_hours is not None and not args.worktrees:
        parser.error("--min-age-hours requires --worktrees")
    if args.worktrees:
        hours = 2 if args.min_age_hours is None else args.min_age_hours
        if args.days is not None or not math.isfinite(hours) or hours < 0:
            parser.error("--worktrees requires finite nonnegative --min-age-hours and does not accept --days")
        wp = paths or WorkspacePaths.from_env()
        findings = worktrees.scan_worktrees(wp, wp.local_repos(),
                                            hours=hours, apply=args.apply)
        counts = Counter(item.reason for item in findings)
        failed = counts["remove-failed"]
        eligible = counts["eligible"] + counts["removed"] + failed
        skipped = len(findings) - eligible
        print(f"[{'APPLY' if args.apply else 'DRY-RUN'}] worktrees: candidates={len(findings)}, "
              f"eligible={eligible}, removed={counts['removed']}, failed={failed}, skipped={skipped}")
        for item in findings:
            print(f"  {item.reason}: {item.path}")
        return 1 if counts["remove-failed"] else 0
    days = args.days if args.days is not None else (4 if args.photos else 14)
    if days < 0:
        print(f"Error: --days must be >= 0 (got {days})", file=sys.stderr)
        return 2

    if args.photos:
        res = prune_agent_photos(days=days, apply=args.apply, paths=paths)
        label = f"Agent-photo (> {days}d)"
    else:
        res = prune_codex_sessions(days=days, apply=args.apply, paths=paths)
        label = f"Codex sessions (> {days}d)"

    mode = "APPLY" if args.apply else "DRY-RUN"
    mib = res.freed_bytes / (1024 * 1024)
    extra = ""
    if res.skipped_protected:
        extra += f", protected_skipped={res.skipped_protected}"
    if res.skipped_missing:
        extra += f", missing_skipped={res.skipped_missing}"
    print(
        f"[{mode}] {label}: "
        f"candidates={res.candidates}, deleted={res.deleted}, "
        f"reclaimable={mib:.1f} MiB, kept_recent={res.kept}{extra}"
    )
    if res.protected_paths:
        preview = ", ".join(res.protected_paths[:5])
        suffix = f" 等 {len(res.protected_paths)} 项" if len(res.protected_paths) > 5 else ""
        print(f"  保留非截图/受保护文件：{preview}{suffix}")
    if res.errors:
        for err in res.errors:
            print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0
