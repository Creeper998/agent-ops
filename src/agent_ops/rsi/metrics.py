"""RSI 遥测活跃窗口管理与按周压缩归档（`.local/rsi-metrics.jsonl` -> `rsi-archive-weekly.jsonl`）。

防膨胀机制：
活跃文件仅保留最近 14 天且不超过 100 条记录；淘汰记录自动按 ISO 周聚合成统计摘要与短期请求指纹（14 天后清除指纹），
确保遥测文件体积恒定且不丢失跨周质量对比与防重放能力。
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from agent_ops import delivery
from agent_ops.paths import WorkspacePaths
from agent_ops.commands.health import MAX_ACTIVE_RECORDS, RETENTION_DAYS, parse_iso_ts
from .core import NON_CODE_REPOS, _write_text_atomic, utc_now_iso

_LOCK_GUARD = threading.Lock()
_PATH_RLOCKS: dict[str, threading.RLock] = {}
_HELD_FLOCKS = threading.local()


def _get_path_rlock(key: str) -> threading.RLock:
    with _LOCK_GUARD:
        lock = _PATH_RLOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_RLOCKS[key] = lock
        return lock


@contextlib.contextmanager
def metrics_lock(wp: WorkspacePaths):
    wp.local_dir.mkdir(parents=True, exist_ok=True)
    lock_path = wp.local_dir / "rsi.lock"
    key = str(lock_path.resolve())
    rlock = _get_path_rlock(key)
    held: dict[str, list[Any]] = getattr(_HELD_FLOCKS, "held", None)
    if held is None:
        held = {}
        _HELD_FLOCKS.held = held
    with rlock:
        entry = held.get(key)
        if entry is None:
            fh = lock_path.open("a")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                fh.close()
                raise
            held[key] = [fh, 1]
        else:
            entry[1] += 1
        try:
            yield
        finally:
            cur = held[key]
            cur[1] -= 1
            if cur[1] == 0:
                held.pop(key, None)
                try:
                    fcntl.flock(cur[0].fileno(), fcntl.LOCK_UN)
                finally:
                    cur[0].close()


def prune_metrics(paths=None, now=None, retention_days=RETENTION_DAYS, max_active_records=MAX_ACTIVE_RECORDS):
    wp = paths or WorkspacePaths.from_env()
    with metrics_lock(wp):
        return _prune_metrics(wp, now, retention_days, max_active_records)


def _parse_jsonl_bytes(raw: bytes) -> list[tuple[int, dict | None]]:
    out: list[tuple[int, dict | None]] = []
    idx = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            obj = None
        out.append((idx, obj if isinstance(obj, dict) else None))
        idx += 1
    return out


def metric_rows(path):
    """Yield None for a malformed physical row without retaining or echoing its payload."""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return
    with stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else None


def _recover_pending_prune_locked(wp: WorkspacePaths) -> bool:
    """Finish an interrupted prune commit where archive was written before metrics_file was trimmed."""
    if not wp.weekly_archive_file.exists():
        return False
    arch_rows = list(metric_rows(wp.weekly_archive_file))
    if not arch_rows or any(r is None for r in arch_rows):
        return False
    pending_rows = [r for r in arch_rows if isinstance(r.get("_pending_prune"), dict)]
    if not pending_rows:
        return False
    if wp.metrics_file.exists():
        raw = wp.metrics_file.read_bytes()
        cur_sha = hashlib.sha256(raw).hexdigest()
        for r in pending_rows:
            pend = r["_pending_prune"]
            if pend.get("sha256") == cur_sha:
                drop_set = set(pend.get("drop_lines") or [])
                kept = [
                    json.dumps(obj, ensure_ascii=False) + "\n"
                    for idx, obj in _parse_jsonl_bytes(raw)
                    if idx not in drop_set and isinstance(obj, dict)
                ]
                _write_text_atomic(wp.metrics_file, "".join(kept))
                break
    for r in pending_rows:
        r.pop("_pending_prune", None)
    write_archive(wp, arch_rows)
    return True


def _file_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return None


def consistent_metrics_snapshot(wp: WorkspacePaths) -> tuple[list[dict], int, list[dict | None]]:
    """Read a mutually consistent (active_rows, active_malformed, archive_rows) snapshot without creating lock files."""
    lock_path = wp.local_dir / "rsi.lock"
    key = str(lock_path.resolve())
    rlock = _get_path_rlock(key)
    held = getattr(_HELD_FLOCKS, "held", None) or {}
    arch_bytes = b""
    met_bytes = b""
    with rlock:
        sh_fd: int | None = None
        try:
            for _ in range(64):
                if sh_fd is None and key not in held and lock_path.is_file():
                    try:
                        fd = os.open(lock_path, os.O_RDONLY)
                        fcntl.flock(fd, fcntl.LOCK_SH)
                        sh_fd = fd
                    except OSError:
                        pass
                sig_before = (_file_sig(wp.weekly_archive_file), _file_sig(wp.metrics_file))
                try:
                    arch_bytes = wp.weekly_archive_file.read_bytes() if sig_before[0] is not None else b""
                except FileNotFoundError:
                    arch_bytes = b""
                try:
                    met_bytes = wp.metrics_file.read_bytes() if sig_before[1] is not None else b""
                except FileNotFoundError:
                    met_bytes = b""
                sig_after = (_file_sig(wp.weekly_archive_file), _file_sig(wp.metrics_file))
                if sig_before == sig_after:
                    break
        finally:
            if sh_fd is not None:
                try:
                    fcntl.flock(sh_fd, fcntl.LOCK_UN)
                finally:
                    os.close(sh_fd)
    archive_rows = [obj for _, obj in _parse_jsonl_bytes(arch_bytes)]
    drop_set: set[int] = set()
    if met_bytes and archive_rows and all(r is not None for r in archive_rows):
        met_sha = hashlib.sha256(met_bytes).hexdigest()
        for r in archive_rows:
            pend = r.get("_pending_prune") if isinstance(r, dict) else None
            if isinstance(pend, dict) and pend.get("sha256") == met_sha:
                drop_set.update(pend.get("drop_lines") or [])
    cleaned_archive: list[dict | None] = []
    for r in archive_rows:
        if isinstance(r, dict) and "_pending_prune" in r:
            r = dict(r)
            r.pop("_pending_prune", None)
        cleaned_archive.append(r)
    valid: list[dict] = []
    malformed = 0
    for idx, row in _parse_jsonl_bytes(met_bytes):
        if idx in drop_set:
            continue
        if row is None:
            malformed += 1
        elif row.get("kind") == "malformed-count":
            count = row.get("count")
            malformed += count if type(count) is int and count > 0 else 1
        else:
            valid.append(row)
    return valid, malformed, cleaned_archive


def active_metrics(wp):
    valid, malformed = [], 0
    drop_set: set[int] = set()
    try:
        met_bytes = wp.metrics_file.read_bytes()
    except FileNotFoundError:
        return valid, malformed
    if wp.weekly_archive_file.exists():
        arch_rows = list(metric_rows(wp.weekly_archive_file))
        if arch_rows and all(r is not None for r in arch_rows):
            met_sha = hashlib.sha256(met_bytes).hexdigest()
            for r in arch_rows:
                pend = r.get("_pending_prune")
                if isinstance(pend, dict) and pend.get("sha256") == met_sha:
                    drop_set.update(pend.get("drop_lines") or [])
    for idx, row in _parse_jsonl_bytes(met_bytes):
        if idx in drop_set:
            continue
        if row is None:
            malformed += 1
        elif row.get("kind") == "malformed-count":
            count = row.get("count")
            malformed += count if type(count) is int and count > 0 else 1
        else:
            valid.append(row)
    return valid, malformed


def replay_archive(wp, now):
    """Return compact replay fingerprints only while their original receipts remain admissible."""
    rows, changed = [], False
    for row in metric_rows(wp.weekly_archive_file):
        if row is None:
            raise ValueError("归档格式损坏，无法核对重放")
        if "_pending_prune" in row:
            row = dict(row)
            row.pop("_pending_prune", None)
        if "usage_replay" in row:
            entries = row["usage_replay"]
            retained = {at:ids for at,ids in entries.items() if parse_iso_ts(at) >= now-timedelta(days=RETENTION_DAYS)}
            if len(retained) != len(entries):
                row["usage_replay"] = retained
                changed = True
            if not retained and isinstance(row.get("usage_tasks"), dict):
                for t_info in row["usage_tasks"].values():
                    if isinstance(t_info, dict):
                        for rec in t_info.get("receipts") or ():
                            if isinstance(rec, dict) and "partial" in rec:
                                rec.pop("partial", None)
                                changed = True
        rows.append(row)
    return rows,changed


def write_archive(wp, rows):
    _write_text_atomic(wp.weekly_archive_file, "".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows))


def _prune_metrics(
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    retention_days: int = RETENTION_DAYS,
    max_active_records: int = MAX_ACTIVE_RECORDS,
    *, archive_snapshot=None,
) -> tuple[int, int]:
    """Keep active jsonl bounded (<= retention_days and <= max_active_records);
    roll expired rows into 1-line ISO weekly summaries."""
    wp = paths or WorkspacePaths.from_env()
    if archive_snapshot is None:
        _recover_pending_prune_locked(wp)
    if not wp.metrics_file.exists():
        return (0, 0)
    now_dt = now or datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(days=retention_days)
    raw_metrics = wp.metrics_file.read_bytes()
    metrics_sha = hashlib.sha256(raw_metrics).hexdigest()
    indexed_records: list[tuple[int, dict]] = []
    malformed = 0
    malformed_lines: list[int] = []
    for idx, row in _parse_jsonl_bytes(raw_metrics):
        if row is None:
            malformed += 1
            malformed_lines.append(idx)
        elif row.get("kind") == "malformed-count":
            count = row.get("count")
            malformed += count if type(count) is int and count > 0 else 1
            malformed_lines.append(idx)
        else:
            indexed_records.append((idx, row))
    keep_idx: list[tuple[int, dict]] = []
    expired_idx: list[tuple[int, dict]] = []
    archive, compacted = replay_archive(wp,now_dt) if archive_snapshot is None else (archive_snapshot,False)
    for pair in indexed_records:
        dt = parse_iso_ts(str(pair[1].get("ts", "")))
        if dt is not None and dt < cutoff:
            expired_idx.append(pair)
        else:
            keep_idx.append(pair)
    if len(keep_idx) + bool(malformed) > max_active_records:
        overflow = len(keep_idx) + bool(malformed) - max_active_records
        expired_idx.extend(keep_idx[:overflow])
        keep_idx = keep_idx[overflow:]
    keep = [r for _, r in keep_idx]
    expired = [r for _, r in expired_idx]
    if not expired:
        if compacted:
            write_archive(wp,archive)
        return (len(keep), 0)

    drop_lines = sorted([*malformed_lines, *(idx for idx, _ in expired_idx)])
    by_week: dict[str, list[dict]] = defaultdict(list)
    for r in expired:
        dt = parse_iso_ts(str(r.get("ts", "")))
        if dt is not None:
            iso = dt.isocalendar()
            wk = f"{iso.year}-W{iso.week:02d}"
        else:
            wk = "unknown"
        by_week[wk].append(r)

    wp.local_dir.mkdir(parents=True, exist_ok=True)
    summaries = []
    for wk, rows in sorted(by_week.items()):
        engineering = [r for r in rows if is_engineering_run(r)]
        summary = {
            "week": wk,
            "archived_at": utc_now_iso(now_dt),
            "runs": len(engineering),
            "ops": sum(r.get("kind") == "ops" for r in rows),
            "ci_first_failed": sum(r.get("ci_first_pass") is False for r in engineering),
            "ci_first_unknown": sum(type(r.get("ci_first_pass")) is not bool for r in engineering),
            "ci_first_known_runs": sum(type(r.get("ci_first_pass")) is bool for r in engineering),
            "ci_first_pass": sum(r.get("ci_first_pass") is True for r in engineering)
                if any(type(r.get("ci_first_pass")) is bool for r in engineering) else None,
        }
        for label, fields in (("blind_defects", ("blind_high","blind_med","blind_low")),
                              ("codex_quota_pct", ("codex_quota_delta_pct",)),
                              ("agy_quota_pct", ("agy_quota_delta_pct",))):
            known = [sum(r[k] for k in fields) for r in engineering if all(r.get(k) is not None for k in fields)]
            summary[label] = round(sum(known), 2) if known and len(known) == len(engineering) else None
            summary[label + "_known_runs"] = len(known)
            summary[label + "_known_total"] = round(sum(known), 2) if known else None
        if malformed:
            summary["malformed_metrics"] = malformed
            malformed = 0  # Once per rollover, even if the expired records span weeks.
        receipts = [e for row in rows for e in row.get("usage_events", []) + row.get("usage_conflicts", [])]
        if receipts:
            summary["conflicted_tasks"] = sorted({delivery.task_digest(r["repo"], r["task"]) for r in rows if r.get("usage_conflicts")})
            summary["usage_floor_utc"] = True
            summary["usage_floor"] = max(parse_iso_ts(e["ts"]) for e in receipts).astimezone(timezone.utc).isoformat()
            usage_rows = [
                row for row in rows
                if row.get("kind") == "usage" and row.get("repo") and row.get("task") and row.get("usage_events")
            ]
            if usage_rows:
                by_owner: dict[str, list[dict]] = defaultdict(list)
                owner_pair: dict[str, tuple[str, str]] = {}
                for row in usage_rows:
                    owner_k = delivery.task_digest(row["repo"], row["task"])
                    owner_pair[owner_k] = (row["repo"], row["task"])
                    by_owner[owner_k].extend(row["usage_events"])
                usage_tasks_out = {}
                for owner, evts in sorted(by_owner.items()):
                    r_repo, r_task = owner_pair[owner]
                    by_mod_ph: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
                    for e in evts:
                        m_key = f"{e['engine']}/{e['model']}" if (e.get("engine") and e.get("model")) else "unknown"
                        ph_key = e.get("phase") or "unknown"
                        by_mod_ph[m_key][ph_key].append(e)
                    usage_tasks_out[owner] = {
                        "requests": len(evts),
                        "complete": all(
                            bool(e.get("model")) and all(e.get(k) is not None for k in delivery.TOKEN_FIELDS)
                            for e in evts
                        ),
                        "totals": {
                            k: sum(e[k] for e in evts if e.get(k) is not None) for k in delivery.TOKEN_FIELDS
                        },
                        "models": sorted({f"{e['engine']}/{e['model']}" for e in evts if e.get("engine") and e.get("model")}),
                        "versions": sorted({e.get("version") or "" for e in evts}),
                        "bindings": sorted({delivery.event_binding_digest(e) for e in evts}),
                        "receipts": [delivery.encode_archived_receipt(e, repo=r_repo, task=r_task) for e in evts],
                        "model_phases": {
                            m_k: {ph_k: delivery.summarize_bucket(sub) for ph_k, sub in sorted(phs.items())}
                            for m_k, phs in sorted(by_mod_ph.items())
                        },
                    }
                summary["usage_tasks"] = usage_tasks_out
            if all(isinstance(e.get("ids"),list) and e["ids"] and all(
                    isinstance(alias,str) and re.fullmatch(r"[0-9a-f]{64}",alias) for alias in e["ids"]) for e in receipts):
                replay = {}
                for row in rows:
                    owner = delivery.task_digest(row.get("repo"),row.get("task"))
                    for e in row.get("usage_events",[]) + row.get("usage_conflicts",[]):
                        at = parse_iso_ts(e["ts"]).astimezone(timezone.utc)
                        if at >= now_dt - timedelta(days=RETENTION_DAYS):
                            replay.setdefault(at.isoformat(),{}).setdefault(owner,set()).update(e["ids"])
                summary["usage_replay"] = {at:{owner:sorted(ids) for owner,ids in owners.items()}
                                           for at,owners in replay.items()}
        summaries.append(summary)
    summaries[-1]["_pending_prune"] = {"sha256": metrics_sha, "drop_lines": drop_lines}
    write_archive(wp, archive + summaries)
    _write_text_atomic(
        wp.metrics_file,
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep),
    )
    summaries[-1].pop("_pending_prune", None)
    write_archive(wp, archive + summaries)
    return (len(keep), len(expired))


def is_engineering_run(r: dict) -> bool:
    if r.get("kind", "code") != "code":
        return False
    if r.get("repo") in NON_CODE_REPOS:
        return False
    return (
        int(r.get("codex_input_tokens", 0)) > 0
        or float(r.get("codex_quota_delta_pct", 0.0) or 0) > 0
        or int(r.get("blind_high", 0) or 0) + int(r.get("blind_med", 0) or 0) + int(r.get("blind_low", 0) or 0) > 0
        or r.get("ci_first_pass") in (True, False)
    )


