"""额度子包共享原语：绿/黄/红水位阈值分类、时间戳归一化、排他文件锁与原子 JSON 落盘。"""

from __future__ import annotations

import math
import contextlib
import fcntl
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from agent_ops.paths import WorkspacePaths

_DEFAULT_PATHS = WorkspacePaths.from_env()
PROJECT_ROOT = _DEFAULT_PATHS.workspace_root
DEFAULT_CONFIG_PATH = _DEFAULT_PATHS.routing_config
COOLDOWN_PATH = _DEFAULT_PATHS.cooldown_file
CLAUDE_RATE_LIMITS_PATH = _DEFAULT_PATHS.claude_rate_limits_file
_INITIAL_CONFIG_PATH = DEFAULT_CONFIG_PATH
_INITIAL_COOLDOWN_PATH = COOLDOWN_PATH
_INITIAL_CLAUDE_RATE_LIMITS_PATH = CLAUDE_RATE_LIMITS_PATH
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\r")
TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")
# Routing score of a GREEN engine that reports no percentage (see effective_score).
UNMETERED_GREEN_SCORE = 50.0
_CLAUDE_WINDOW_MAX_AGE_S = {
    "five_hour": 5 * 3600,
    "seven_day": 7 * 86400,
}


def _resolve_runtime_path(explicit: Path | None, module_val: Path, initial_val: Path, attr: str) -> Path:
    if explicit is not None:
        return explicit
    if module_val != initial_val:
        return module_val
    return getattr(WorkspacePaths.from_env(), attr)


@contextlib.contextmanager
def _quota_file_lock(target: Path) -> Iterator[None]:
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / "quota.lock"
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def fmt_ts(ts_epoch: float | int | None) -> str | None:
    if ts_epoch is None:
        return None
    try:
        dt_utc = datetime.fromtimestamp(float(ts_epoch), tz=timezone.utc)
        dt_cn = dt_utc.astimezone(TZ_SHANGHAI)
        return f"{dt_cn.strftime('%Y-%m-%d %H:%M CST')} ({dt_utc.strftime('%m-%d %H:%M UTC')})"
    except Exception:
        return None


def parse_utc_str(s: str) -> float | None:
    s = s.strip()
    try:
        if "T" in s:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
        else:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        if dt.year <= 1971:
            return None
        return dt.timestamp()
    except Exception:
        return None


def classify_percent(
    remaining: float | None,
    green_min: float,
    yellow_min: float,
    hard_red: bool = False,
    unmetered_available: bool = False,
) -> str:
    if hard_red:
        return "RED"
    if remaining is None:
        return "GREEN" if unmetered_available else "RED"
    if remaining > green_min:
        return "GREEN"
    if remaining >= yellow_min:
        return "YELLOW"
    return "RED"


def _valid_epoch(val: float) -> float | None:
    if not math.isfinite(val) or val <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(val, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if dt.year <= 1971 or dt.year > 9999:
        return None
    return val


def parse_timestamp_arg(raw: str | int | float) -> float | None:
    """Parse epoch seconds, ISO-8601 (Z or offset), or 'YYYY-MM-DD HH:MM UTC' into UTC epoch seconds."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return _valid_epoch(float(raw))
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        return _valid_epoch(float(s))
    except ValueError:
        pass
    parsed = parse_utc_str(s)
    if parsed is not None:
        return _valid_epoch(parsed)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        if dt.year <= 1971 or dt.year > 9999:
            return None
        return dt.timestamp()
    except Exception:
        return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise



