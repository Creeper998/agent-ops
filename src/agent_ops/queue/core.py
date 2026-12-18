"""任务队列底层存储原语：状态机常量、`flock` 排他锁与 `tempfile + fsync + os.replace` 崩溃安全原子写。"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from agent_ops.paths import WorkspacePaths

VALID_PRIORITIES = ("P0", "P1", "P2")
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
VALID_AUTH_TIERS = ("A", "B")
VALID_STOP_POINTS = ("S0", "S1", "S2", "S3")
VALID_STATUSES = ("queued", "running", "blocked", "done", "cancelled")
DEFAULT_LIST_STATUSES = ("queued", "running", "blocked")
STATUS_ORDER = {"running": 0, "blocked": 1, "queued": 2, "done": 3, "cancelled": 4}
ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "start": ("queued", "blocked"),
    "done": ("running",),
    "block": ("queued", "running"),
    "cancel": ("queued", "running", "blocked"),
}
ID_RE = re.compile(r"^Q-(\d{8})-(\d+)$")
ACTIVE_WORKER_STATES = frozenset({"starting", "running", "waiting", "queued", "active"})
BUSY_CHAT_STATES = frozenset({"running", "busy", "active", "in_progress", "working"})
PENDING_NOTIFY_TTL_SECONDS = 30.0


class QueueError(Exception):
    """Base error for task queue operations."""


class QueueNotFoundError(QueueError):
    """Raised when a task id or spec file cannot be found."""


class QueueConflictError(QueueError):
    """Raised when a state transition violates serial-group mutex or lifecycle rules."""


class QueueCorruptError(QueueError):
    """Raised when the persisted queue JSONL contains malformed or invalid records."""


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _fsync_dir(directory: Path) -> None:
    try:
        dfd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


@contextlib.contextmanager
def _queue_lock(paths: WorkspacePaths) -> Iterator[None]:
    paths.local_dir.mkdir(parents=True, exist_ok=True)
    with paths.task_queue_lock_file.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def read_queue_snapshot(paths: WorkspacePaths) -> list[dict[str, Any]]:
    """Read JSONL strictly by physical LF (`\\n`) so U+2028/U+2029 inside JSON strings never split lines.
    Raises QueueCorruptError on malformed JSON, duplicate IDs, or invalid statuses."""
    try:
        raw_text = paths.task_queue_file.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as exc:
        raise QueueCorruptError(f"队列文件包含非法 UTF-8 字节：{exc}") from exc
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for lineno, raw in enumerate(raw_text.split("\n"), start=1):
        line = raw.rstrip("\r")
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise QueueCorruptError(f"队列文件第 {lineno} 行 JSON 解析失败：{exc.msg}") from exc
        if not isinstance(obj, dict):
            raise QueueCorruptError(f"队列文件第 {lineno} 行不是 JSON 对象")
        tid = obj.get("id")
        if not isinstance(tid, str) or not tid.strip():
            raise QueueCorruptError(f"队列文件第 {lineno} 行缺少有效 id")
        if tid in seen_ids:
            raise QueueCorruptError(f"队列文件第 {lineno} 行出现重复工单 id：{tid}")
        status = obj.get("status")
        if status not in VALID_STATUSES:
            raise QueueCorruptError(f"队列文件第 {lineno} 行工单 {tid} 状态非法：{status!r}")
        raw_sp = obj.get("stop_point")
        if raw_sp is not None and raw_sp != "":
            if not isinstance(raw_sp, str) or raw_sp not in VALID_STOP_POINTS:
                raise QueueCorruptError(f"队列文件第 {lineno} 行工单 {tid} stop_point 非法：{raw_sp!r}")
        seen_ids.add(tid)
        items.append(obj)
    return items


_read_items_unlocked = read_queue_snapshot


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        _fsync_dir(target.parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_items_atomic(paths: WorkspacePaths, items: list[dict[str, Any]]) -> None:
    content = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items)
    _atomic_write_text(paths.task_queue_file, content)


def _read_notify_state_unlocked(paths: WorkspacePaths) -> dict[str, Any]:
    if not paths.task_queue_notify_file.exists():
        return {}
    try:
        data = json.loads(paths.task_queue_notify_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_notify_state_unlocked(paths: WorkspacePaths, state: dict[str, Any]) -> None:
    _atomic_write_text(paths.task_queue_notify_file, json.dumps(state, ensure_ascii=False) + "\n")


def _clear_notify_cycle_unlocked(paths: WorkspacePaths) -> None:
    if paths.task_queue_notify_file.exists():
        try:
            paths.task_queue_notify_file.unlink()
            _fsync_dir(paths.local_dir)
        except OSError:
            pass


def load_queue(paths: WorkspacePaths | None = None) -> list[dict[str, Any]]:
    wp = paths or WorkspacePaths.from_env()
    if not wp.task_queue_file.exists():
        return []
    with _queue_lock(wp):
        return read_queue_snapshot(wp)

def sort_queued_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stable priority-then-FIFO ordering based on persisted append order (safe beyond seq 999)."""
    indexed = list(enumerate(items))
    indexed.sort(key=lambda pair: (PRIORITY_RANK.get(str(pair[1].get("priority", "P1")), 1), pair[0]))
    return [it for _, it in indexed]


def sort_tasks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    indexed = list(enumerate(items))
    running = [pair for pair in indexed if pair[1].get("status") == "running"]
    blocked = [pair for pair in indexed if pair[1].get("status") == "blocked"]
    queued = [pair for pair in indexed if pair[1].get("status") == "queued"]
    settled = [pair for pair in indexed if pair[1].get("status") in ("done", "cancelled")]

    def _prio_fifo(pair: tuple[int, dict[str, Any]]) -> tuple[int, int]:
        return (PRIORITY_RANK.get(str(pair[1].get("priority", "P1")), 1), pair[0])

    running.sort(key=_prio_fifo)
    blocked.sort(key=_prio_fifo)
    queued.sort(key=_prio_fifo)
    settled.sort(key=lambda pair: (str(pair[1].get("updated_at", "")), pair[0]), reverse=True)
    return [it for _, it in (running + blocked + queued + settled)]


def pick_next_item(items: list[dict[str, Any]], repo: str | None = None) -> dict[str, Any] | None:
    busy_groups = {
        str(it.get("serial_group") or it.get("repo") or "")
        for it in items
        if it.get("status") in ("running", "blocked")
    }
    candidates = [
        it
        for it in items
        if it.get("status") == "queued"
        and str(it.get("serial_group") or it.get("repo") or "") not in busy_groups
        and (not repo or it.get("repo") == repo)
    ]
    if not candidates:
        return None
    return sort_queued_items(candidates)[0]
