"""跨会话持久化任务队列（`.local/task-queue.jsonl`）与同仓串行互斥调度。

核心不变量：
- 同 `serial_group`（默认按仓库名归一）同一时刻最多允许 1 条 `running` 工单，防止并发分支与 worktree 冲突；
  某仓挂 `blocked` 停 Gate 时仅阻塞该仓后续排队项，其他不冲突仓库立刻继续出队（跨仓不阻塞）；
- 状态流转严格受 `ALLOWED_TRANSITIONS` 约束，并通过 Orca 身份与调度绑定校验防止跨会话误接管。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agent_ops import delivery, quota
from agent_ops.delivery import admission, defects, execution
from agent_ops.paths import WorkspacePaths, resolve_cli_binary

from .core import (
    ACTIVE_WORKER_STATES,
    ALLOWED_TRANSITIONS,
    BUSY_CHAT_STATES,
    DEFAULT_LIST_STATUSES,
    ID_RE,
    PENDING_NOTIFY_TTL_SECONDS,
    PRIORITY_RANK,
    STATUS_ORDER,
    VALID_AUTH_TIERS,
    VALID_PRIORITIES,
    VALID_STATUSES,
    VALID_STOP_POINTS,
    QueueConflictError,
    QueueCorruptError,
    QueueError,
    QueueNotFoundError,
    _atomic_write_text,
    _clear_notify_cycle_unlocked,
    _fsync_dir,
    _queue_lock,
    _read_items_unlocked,
    _read_notify_state_unlocked,
    _write_items_atomic,
    _write_notify_state_unlocked,
    load_queue,
    pick_next_item,
    read_queue_snapshot,
    sort_queued_items,
    sort_tasks,
    utc_now_iso,
)
from .notify import notify_leader_if_idle, notify_task_source



def _next_task_id(items: list[dict[str, Any]], now_dt: datetime) -> str:
    day = now_dt.astimezone(timezone.utc).strftime("%Y%m%d")
    max_seq = 0
    for it in items:
        m = ID_RE.match(str(it.get("id", "")))
        if m and m.group(1) == day:
            max_seq = max(max_seq, int(m.group(2)))
    return f"Q-{day}-{max_seq + 1:03d}"


def _resolve_spec_path(spec_path: str, paths: WorkspacePaths) -> str:
    raw = spec_path.strip()
    if not raw:
        raise QueueNotFoundError("spec_path 不能为空")
    candidate = Path(raw)
    if not candidate.is_absolute():
        ws_candidate = paths.workspace_root / candidate
        if ws_candidate.is_file():
            return str(ws_candidate.resolve())
    if candidate.is_file():
        return str(candidate.resolve())
    raise QueueNotFoundError(f"规格书文件不存在：{spec_path}")






def add_task(
    *,
    title: str,
    repo: str,
    spec_path: str,
    domain: str = "",
    priority: str = "P1",
    auth_tier: str = "A",
    stop_point: str = "",
    serial_group: str = "",
    source: str = "",
    notify: bool = False,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    orca_runner: Callable[[list[str], float], tuple[int, str]] | None = None,
    pre_send_hook: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    wp = paths or WorkspacePaths.from_env()
    clean_title = title.strip()
    clean_repo = repo.strip()
    if not clean_title:
        raise QueueError("title 不能为空")
    if not clean_repo:
        raise QueueError("repo 不能为空")
    if priority not in VALID_PRIORITIES:
        raise QueueError(f"非法 priority：{priority}（仅支持 {', '.join(VALID_PRIORITIES)}）")
    if auth_tier not in VALID_AUTH_TIERS:
        raise QueueError(f"非法 auth_tier：{auth_tier}（仅支持 {', '.join(VALID_AUTH_TIERS)}）")
    clean_stop_point = stop_point.strip().upper()
    if clean_stop_point and clean_stop_point not in VALID_STOP_POINTS:
        raise QueueError(f"非法 stop_point：{stop_point}（仅支持 {', '.join(VALID_STOP_POINTS)}）")

    resolved_spec = _resolve_spec_path(spec_path, wp)
    clean_group = serial_group.strip() or clean_repo

    claim_token: str | None = None
    early_notify_info: dict[str, Any] | None = None

    with _queue_lock(wp):
        items = read_queue_snapshot(wp)
        now_dt = now or datetime.now(timezone.utc)
        ts = utc_now_iso(now_dt)
        item: dict[str, Any] = {
            "id": _next_task_id(items, now_dt),
            "title": clean_title,
            "repo": clean_repo,
            "serial_group": clean_group,
            "domain": domain.strip(),
            "priority": priority,
            "auth_tier": auth_tier,
            "stop_point": clean_stop_point,
            "spec_path": resolved_spec,
            "source": source.strip(),
            "status": "queued",
            "created_at": ts,
            "updated_at": ts,
            "note": "",
            "result": "",
        }
        items.append(item)
        _write_items_atomic(wp, items)

        if notify:
            running_items = [it for it in items if it.get("status") == "running"]
            if running_items:
                ids = ",".join(str(it.get("id")) for it in running_items)
                early_notify_info = {"sent": False, "target": "", "reason": f"queue_busy({ids})"}
            elif pick_next_item(items) is None:
                early_notify_info = {"sent": False, "target": "", "reason": "no_runnable_task"}
            else:
                nst = _read_notify_state_unlocked(wp)
                n_state = nst.get("state")
                claim_active = False
                if n_state == "sent":
                    claim_active = True
                elif n_state == "pending":
                    claimed_ts = nst.get("claimed_epoch")
                    if isinstance(claimed_ts, (int, float)) and (now_dt.timestamp() - float(claimed_ts)) < PENDING_NOTIFY_TTL_SECONDS:
                        claim_active = True
                if claim_active:
                    early_notify_info = {
                        "sent": False,
                        "target": str(nst.get("target", "")),
                        "reason": f"already_notified_in_idle_cycle({nst.get('task_id', '')})",
                    }
                else:
                    claim_token = uuid.uuid4().hex
                    _write_notify_state_unlocked(
                        wp,
                        {
                            "token": claim_token,
                            "state": "pending",
                            "task_id": item["id"],
                            "claimed_at": ts,
                            "claimed_epoch": now_dt.timestamp(),
                        },
                    )

    if not notify:
        return item, None
    if early_notify_info is not None:
        return item, early_notify_info
    notify_info = notify_leader_if_idle(
        item,
        wp,
        claim_token=claim_token,
        orca_runner=orca_runner,
        pre_send_hook=pre_send_hook,
    )
    return item, notify_info


def list_tasks(
    *,
    statuses: tuple[str, ...] | list[str] | None = None,
    repo: str | None = None,
    paths: WorkspacePaths | None = None,
) -> list[dict[str, Any]]:
    items = load_queue(paths)
    allowed = set(statuses) if statuses is not None else set(DEFAULT_LIST_STATUSES)
    filtered = [
        it
        for it in items
        if it.get("status") in allowed and (not repo or it.get("repo") == repo)
    ]
    return sort_tasks(filtered)


def next_task(repo: str | None = None, paths: WorkspacePaths | None = None) -> dict[str, Any] | None:
    return pick_next_item(load_queue(paths), repo=repo)


def start_task(
    task_id: str,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    phase: str = "coordination",
    version: str | None = None,
    blind_review: bool = False,
) -> dict[str, Any]:
    if phase not in delivery.PHASES:
        raise QueueError("开工阶段无效")
    wp = paths or WorkspacePaths.from_env()
    with _queue_lock(wp):
        items = read_queue_snapshot(wp)
        target = next((it for it in items if it.get("id") == task_id), None)
        if target is None:
            raise QueueNotFoundError(f"未找到工单：{task_id}")
        cur_status = str(target.get("status"))
        if cur_status not in ALLOWED_TRANSITIONS["start"]:
            raise QueueConflictError(
                f"工单 {task_id} 当前状态为 {cur_status}，仅允许 {'/'.join(ALLOWED_TRANSITIONS['start'])} 启动"
            )

        group = str(target.get("serial_group") or target.get("repo") or "")
        # Resuming a blocked task only conflicts with running tasks (avoids deadlock if two tasks were parked blocked);
        # starting a queued task also respects blocked tasks on the same serial_group so branches do not collide.
        conflict_statuses = ("running",) if cur_status == "blocked" else ("running", "blocked")
        conflicts = [
            it
            for it in items
            if it.get("id") != task_id
            and it.get("status") in conflict_statuses
            and str(it.get("serial_group") or it.get("repo") or "") == group
        ]
        if conflicts:
            ids = ", ".join(str(c.get("id")) for c in conflicts)
            raise QueueConflictError(
                f"同仓串行互斥拦截：serial_group `{group}` 已有在跑或阻塞工单 {ids}，禁止并发启动 {task_id}"
            )

        raw_caller = os.environ.get("ORCA_AGENT_SESSION_ID")
        caller = delivery.identifier(raw_caller) if raw_caller else None
        first_start = cur_status == "queued" or bool(target.get("unstarted"))
        if cur_status == "blocked" and not first_start:
            if target.get("coordinator_session"):
                allowed_callers = {target["coordinator_session"]}
                if target.get("handoff_to"):
                    allowed_callers.add(target["handoff_to"])
                if not caller or (caller not in allowed_callers and not admission.transferred(wp, target, caller)):
                    raise QueueConflictError("恢复须由原总控、指定接班会话或已接管原 Run 的总控执行")
                target["coordinator_session"] = caller
                target.pop("handoff_to", None)
            else:
                if admission.transferred(wp, target, caller):
                    target["coordinator_session"] = caller
                elif (
                    caller
                    or target.get("scheduled_tasks")
                    or "start_phase" not in target
                    or (wp.home_dir / ".orca" / "orchestration.db").exists()
                ):
                    raise QueueConflictError("旧工单缺少可核验的总控身份，禁止冒领恢复")
        target.pop("unstarted", None)
        target["active_phase"] = phase
        if blind_review:
            target["blind_review"] = True
        if phase != "coordination" and (first_start or target.get("coordinator_session") == caller or not target.get("coordinator_session")):
            target["coordinator_phases"] = sorted(set(target.get("coordinator_phases", [])) | {phase})
        if caller and phase in delivery.WRITER_PHASES and (first_start or target.get("coordinator_session") == caller):
            target["coordinator_writers"] = sorted(set(target.get("coordinator_writers", [])) | {caller})
            cur_ident = execution.current_session()
            if cur_ident and cur_ident[0] != "orca":
                target["coordinator_native_writers"] = sorted(set(target.get("coordinator_native_writers", [])) | {cur_ident[1]})
        if first_start:
            target["start_phase"] = phase
            if caller:
                target["start_session"] = caller
                target["coordinator_session"] = caller
            if version:
                target["start_harness_version"] = delivery.identifier(version)
        target.setdefault("started_at", utc_now_iso(now))
        target["status"] = "running"
        target["updated_at"] = utc_now_iso(now)
        _write_items_atomic(wp, items)
        _clear_notify_cycle_unlocked(wp)
        return dict(target)


def _probe_quota_status(paths: WorkspacePaths) -> dict[str, Any]:
    if not paths.routing_config.exists():
        return {"state": "unavailable", "label": "未配置额度路由", "coding_frozen": None, "all_red": None}
    try:
        now_ts = datetime.now(timezone.utc).timestamp()
        cfg = json.loads(paths.routing_config.read_text(encoding="utf-8"))
        g_min = float(cfg["thresholds"]["green_min_percent"])
        y_min = float(cfg["thresholds"]["yellow_min_percent"])
        probes = {
            "antigravity": quota.probe_antigravity(now_ts, g_min, y_min, timeout_s=5),
            "claude": quota.probe_claude(
                now_ts,
                g_min,
                y_min,
                snapshot_path=paths.claude_rate_limits_file,
                claude_projects_dir=paths.claude_projects_dir,
            ),
            "codex": quota.probe_codex(now_ts, g_min, y_min),
        }
        quota.apply_local_cooldowns(probes, quota.load_local_cooldowns(now_ts, cooldown_path=paths.cooldown_file))
        routing = quota.resolve_routing(cfg, probes)
        label = f"{routing['combination_label']} [{routing['topology']}]"
        constraints = routing.get("constraints") or {}
        is_all_red = routing.get("topology") == "0-alive"
        is_coding_frozen = bool(constraints.get("coding_frozen"))
        if is_all_red:
            state = "all_red"
        elif is_coding_frozen:
            state = "coding_frozen"
        else:
            state = "ready"
        return {
            "state": state,
            "label": label,
            "coding_frozen": is_coding_frozen,
            "all_red": is_all_red,
        }
    except Exception as exc:
        return {"state": "unavailable", "label": f"额度探测失败（{exc}）", "coding_frozen": None, "all_red": None}


def done_task(
    task_id: str,
    note: str = "",
    result: str = "",
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    check_quota: bool = True,
    quota_probe_fn: Callable[[WorkspacePaths], dict[str, Any]] | None = None,
    quality: dict | None = None,
    incidents: list | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    wp = paths or WorkspacePaths.from_env()
    with execution.prepared_task(wp,task_id) as (target,items,prepared):
        cur_status = str(target.get("status"))
        if cur_status not in ALLOWED_TRANSITIONS["done"]:
            raise QueueConflictError(
                f"工单 {task_id} 当前状态为 {cur_status}，仅允许 running 状态结案（放弃请用 cancel）"
            )

        if incidents is not None:
            if not isinstance(incidents, list):
                raise ValueError("缺陷记录应为列表")
            for incident in incidents:
                defects.record(target, items, incident, now, wp)
        if quality is not None:
            checked = delivery.validate_quality(quality)
            confirmed = delivery.review_facts(target)
            review_keys = ("first_review","review_session","review_version","review_evidence")
            if any(k in checked and checked[k] != confirmed.get(k) for k in review_keys
                   if k != "first_review" or checked.get(k) != "unverified"):
                raise ValueError("首审信息与本事项已登记的评审回执不符")
            target["quality"] = {**checked, **confirmed}
            if "observed_at" in quality or "seven_day_defect" in quality:
                raise ValueError("结案后的观察请使用 RSI 观测回执")
        elif confirmed := delivery.review_facts(target):
            target["quality"] = confirmed
        target["usage_collection"] = execution.collect_locked(wp, target, now or datetime.now(timezone.utc), prepared)
        delivery.freeze_cost(wp, target)
        target["status"] = "done"
        target["updated_at"] = utc_now_iso(now)
        if note:
            target["note"] = note.strip()
        if result:
            target["result"] = result.strip()
        elif note:
            target["result"] = note.strip()
        _write_items_atomic(wp, items)
        if not any(it.get("status") == "running" for it in items):
            _clear_notify_cycle_unlocked(wp)
        updated = dict(target)
        upcoming = pick_next_item(items)

    if check_quota and upcoming is not None:
        probe_fn = quota_probe_fn or _probe_quota_status
        quota_info = probe_fn(wp)
    else:
        quota_info = {"state": "skipped", "label": "", "coding_frozen": None, "all_red": None}
    return updated, upcoming, quota_info


def block_task_with_next(
    task_id: str,
    reason: str,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    handoff_to: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    clean_reason = reason.strip()
    if not clean_reason:
        raise QueueError("block 必须提供非空 --reason")
    wp = paths or WorkspacePaths.from_env()
    with _queue_lock(wp):
        items = read_queue_snapshot(wp)
        target = next((it for it in items if it.get("id") == task_id), None)
        if target is None:
            raise QueueNotFoundError(f"未找到工单：{task_id}")
        cur_status = str(target.get("status"))
        if cur_status not in ALLOWED_TRANSITIONS["block"]:
            raise QueueConflictError(
                f"工单 {task_id} 当前状态为 {cur_status}，仅允许 {'/'.join(ALLOWED_TRANSITIONS['block'])} 标记阻塞"
            )
        if handoff_to:
            if not target.get("coordinator_session") or target["coordinator_session"] != os.environ.get("ORCA_AGENT_SESSION_ID"):
                raise QueueConflictError("只有已登记总控可授权接班")
            target["handoff_to"] = delivery.identifier(handoff_to)
        if cur_status == "queued" and not (
            target.get("started_at")
            or target.get("coordinator_session")
            or target.get("scheduled_tasks")
            or target.get("execution_sessions")
        ):
            target["unstarted"] = True
        target["status"] = "blocked"
        target["note"] = clean_reason
        target["updated_at"] = utc_now_iso(now)
        _write_items_atomic(wp, items)
        if cur_status == "running" and not any(it.get("status") == "running" for it in items):
            _clear_notify_cycle_unlocked(wp)
        upcoming = pick_next_item(items)
        return dict(target), upcoming


def block_task(
    task_id: str,
    reason: str,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    handoff_to: str | None = None,
) -> dict[str, Any]:
    item, _ = block_task_with_next(task_id, reason=reason, paths=paths, now=now, handoff_to=handoff_to)
    return item


def cancel_task(
    task_id: str,
    reason: str,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    clean_reason = reason.strip()
    if not clean_reason:
        raise QueueError("cancel 必须提供非空 --reason")
    wp = paths or WorkspacePaths.from_env()
    with execution.prepared_task(wp,task_id) as (target,items,prepared):
        cur_status = str(target.get("status"))
        if cur_status not in ALLOWED_TRANSITIONS["cancel"]:
            raise QueueConflictError(f"工单 {task_id} 已处于终态 {cur_status}")
        if target.get("execution_sessions"):
            target["usage_collection"] = execution.collect_locked(wp, target, now or datetime.now(timezone.utc), prepared)
        target["status"] = "cancelled"
        target["note"] = clean_reason
        target["updated_at"] = utc_now_iso(now)
        _write_items_atomic(wp, items)
        if cur_status == "running" and not any(it.get("status") == "running" for it in items):
            _clear_notify_cycle_unlocked(wp)
        return dict(target)


def format_spec_display(spec_path: str, paths: WorkspacePaths) -> str:
    try:
        rel = Path(spec_path).resolve().relative_to(paths.workspace_root.resolve())
        return str(rel)
    except Exception:
        return spec_path


def format_item_line(item: dict[str, Any], paths: WorkspacePaths) -> str:
    spec_disp = format_spec_display(str(item.get("spec_path", "")), paths)
    group = item.get("serial_group") or item.get("repo")
    group_hint = f" (group:{group})" if group != item.get("repo") else ""
    sp_hint = f" | {item['stop_point']}" if item.get("stop_point") else ""
    note_hint = f" | 备注：{item['note']}" if item.get("note") and item.get("status") in ("blocked", "cancelled") else ""
    return (
        f"- [{item.get('status')}] `{item.get('id')}` | {item.get('priority')} | "
        f"Tier {item.get('auth_tier')}{sp_hint} | `{item.get('repo')}`{group_hint} | "
        f"{item.get('title')} | `{spec_disp}`{note_hint}"
    )


def format_done_quota_hint(upcoming: dict[str, Any], quota_info: dict[str, Any]) -> str:
    state = quota_info.get("state")
    label = quota_info.get("label", "")
    tier_b = upcoming.get("auth_tier") == "B"
    if state == "all_red":
        return f"当前额度状态：全红暂停（{label}），请等待额度恢复后再出队"
    if state == "coding_frozen":
        return f"当前额度状态：单引擎黄区编码冻结（{label}），暂缓新增编码，请等待额度恢复或仅处理非编码单"
    if state == "ready":
        if tier_b:
            return (
                f"当前额度状态：可用（{label}）；下一单 {upcoming['id']} 为 B 档，"
                f"请按 B 档规范完成本地核验后停 Gate 等真账号确认"
            )
        return f"当前额度状态：可用（非全红且未冻结，{label}），可直接执行 agent-ops queue start {upcoming['id']}"
    if state == "unavailable":
        return f"当前额度状态：{label}，请先运行 agent-ops quota 核对后再出队"
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cross-session persistent task queue with serial-group mutex")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Enqueue a new task after verifying spec_path exists")
    p_add.add_argument("--title", required=True, help="Short task title")
    p_add.add_argument("--repo", required=True, help="Target repo (default serial_group)")
    p_add.add_argument("--spec", required=True, dest="spec_path", help="Path to existing spec markdown file")
    p_add.add_argument("--domain", default="", help="Task domain tag (e.g. frontend-layout, ops)")
    p_add.add_argument("--priority", choices=list(VALID_PRIORITIES), default="P1")
    p_add.add_argument("--auth-tier", choices=list(VALID_AUTH_TIERS), default="A")
    p_add.add_argument("--stop-point", choices=list(VALID_STOP_POINTS), default="", help="Optional execution stop point (S0|S1|S2|S3)")
    p_add.add_argument("--serial-group", default="", help="Override mutex group (defaults to repo)")
    p_add.add_argument("--source", default="", help="Dispatching session/bot name")
    p_add.add_argument("--notify", action="store_true", help="Wake idle Leader only; stay silent if busy")
    p_add.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_list = sub.add_parser("list", help="List queued/running/blocked tasks")
    p_list.add_argument(
        "--status",
        default="queued,running,blocked",
        help="Comma-separated statuses or 'all' (default: queued,running,blocked)",
    )
    p_list.add_argument("--repo", default="", help="Filter by repo")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON array")

    p_next = sub.add_parser("next", help="Pick next runnable queued task respecting serial_group mutex")
    p_next.add_argument("--repo", default="", help="Filter by repo")
    p_next.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON object or null")

    p_start = sub.add_parser("start", help="Mark a task running (enforces serial_group mutex)")
    p_start.add_argument("--phase", choices=sorted(delivery.PHASES), default="coordination")
    p_start.add_argument("--version", help="实际 Harness 版本")
    spec = sub.add_parser("dispatch-spec", help="给现有 Orca worker-start --spec-file - 生成带工单绑定的派单正文")
    spec.add_argument("task_id")
    spec.add_argument("--phase", choices=sorted(delivery.PHASES), required=True)
    spec.add_argument("--version")
    link = sub.add_parser("link-task", help="由开工总控在派发前绑定原生任务")
    link.add_argument("task_id")
    link.add_argument("--orca-task", required=True)
    link.add_argument("--phase", required=True, choices=sorted(delivery.PHASES))
    link.add_argument("--version")
    review = sub.add_parser("review-result", help="由当前已绑定的独立评审 turn 登记结论")
    review.add_argument("task_id")
    review.add_argument("--revision", required=True)
    review.add_argument("--verdict", required=True, choices=sorted(delivery.REVIEWS))
    attach = sub.add_parser("attach", help="从当前开发或评审 Worker 的实际运行环境绑定会话")
    attach.add_argument("task_id")
    attach.add_argument("--phase", choices=sorted(delivery.PHASES), required=True)
    attach.add_argument("--version")
    p_start.add_argument("--blind-review", action="store_true", help="独立评审不附开发检查项")
    p_start.add_argument("task_id", help="Task ID (e.g. Q-20261204-001)")

    p_done = sub.add_parser("done", help="Mark a running task done and hint the next runnable queued task")
    p_done.add_argument("task_id", help="Task ID")
    p_done.add_argument("--quality-stdin", action="store_true", help="读取白名单交付事实 JSON")
    p_done.add_argument("--note", default="", help="Completion note")
    p_done.add_argument("--result", default="", help="Explicit result summary")
    p_done.add_argument("--no-quota", action="store_true", help="Skip live quota check for next-task hint")
    p_done.add_argument("--notify-source", action="store_true", help="Best-effort one-line receipt to bot:<name> source after write")
    p_done.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output including next_runnable")

    p_block = sub.add_parser("block", help="Mark a task blocked with a reason")
    p_block.add_argument("task_id", help="Task ID")
    p_block.add_argument("--handoff-to", help="原总控指定接班 Orca 会话")
    p_block.add_argument("--reason", required=True, help="Blocking reason")
    p_block.add_argument("--notify-source", action="store_true", help="Best-effort one-line receipt to bot:<name> source after write")
    p_block.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output including next_runnable")

    p_cancel = sub.add_parser("cancel", help="Cancel a task with a reason")
    p_cancel.add_argument("task_id", help="Task ID")
    p_cancel.add_argument("--reason", required=True, help="Cancellation reason")

    return parser


def main(
    argv: list[str] | None = None,
    paths: WorkspacePaths | None = None,
    quota_probe_fn: Callable[[WorkspacePaths], dict[str, Any]] | None = None,
    orca_runner: Callable[[list[str], float], tuple[int, str]] | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    wp = paths or WorkspacePaths.from_env()

    try:
        if args.cmd == "add":
            item, notify_info = add_task(
                title=args.title,
                repo=args.repo,
                spec_path=args.spec_path,
                domain=args.domain,
                priority=args.priority,
                auth_tier=args.auth_tier,
                stop_point=args.stop_point,
                serial_group=args.serial_group,
                source=args.source,
                notify=args.notify,
                paths=wp,
                orca_runner=orca_runner,
            )
            if args.as_json:
                payload: dict[str, Any] = {"item": item}
                if notify_info is not None:
                    payload["notify"] = notify_info
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"已入队：{item['id']} | {item['repo']} | {item['priority']} | Tier {item['auth_tier']} | {item['title']}")
                if notify_info is not None:
                    if notify_info["sent"]:
                        print(f"唤醒通知：已发送至 {notify_info['target']}")
                    else:
                        print(f"唤醒通知：静默入队（{notify_info['reason']}）")
            return 0

        if args.cmd == "list":
            raw_status = args.status.strip().lower()
            if raw_status == "all":
                statuses = list(VALID_STATUSES)
            else:
                statuses = [s.strip() for s in raw_status.split(",") if s.strip()]
                invalid = [s for s in statuses if s not in VALID_STATUSES]
                if invalid:
                    raise QueueError(f"非法状态过滤：{', '.join(invalid)}")
            items = list_tasks(statuses=statuses, repo=args.repo or None, paths=wp)
            if args.as_json:
                print(json.dumps(items, ensure_ascii=False, indent=2))
            elif not items:
                print("队列为空（无匹配工单）")
            else:
                for it in items:
                    print(format_item_line(it, wp))
            return 0

        if args.cmd == "next":
            item = next_task(repo=args.repo or None, paths=wp)
            if args.as_json:
                print(json.dumps(item, ensure_ascii=False, indent=2))
            elif item is None:
                print("无立即出队的可用工单（队列为空或对应 serial_group 均有任务在跑/阻塞）")
            else:
                print(format_item_line(item, wp))
            return 0

        if args.cmd == "dispatch-spec":
            item = next((i for i in read_queue_snapshot(wp) if i["id"] == args.task_id and i["status"] == "running"), None)
            if not item:
                raise ValueError("工单尚未开工")
            spec = sys.stdin.read(131073)
            if not spec.strip() or len(spec) > 131072:
                raise ValueError("缺少派单正文或正文过长")
            tid = delivery.identifier(args.task_id)
            option = " --version " + delivery.identifier(args.version) if args.version else ""
            print(f"在本次执行会话开工时运行 agent-ops queue attach {tid} --phase {args.phase}{option}。缺少可归属元数据时保留未知。")
            if args.phase == "review":
                print(f"若承担本工单首次独立评审，完成后，在本次评审会话运行 agent-ops queue review-result {tid} --revision 实际评审版本 --verdict 实际结论。")
            print(spec, end="")
            return 0
        if args.cmd in ("link-task","review-result"):
            with _queue_lock(wp):
                items = read_queue_snapshot(wp)
                item = next((i for i in items if i["id"] == args.task_id and i["status"] == "running"), None)
                if item is None:
                    raise ValueError("工单尚未开工")
                if args.cmd == "link-task":
                    admission.register(wp,item,items,args.orca_task,args.phase,args.version)
                else:
                    binding = execution.enroll(wp,item,"review")
                    first = next((link for link in item.get("scheduled_tasks", []) if link["phase"] == "review"), None)
                    if not first or binding["task"] != first["task"]:
                        raise ValueError("当前原生任务不是本工单首次登记的评审")
                    if admission.writer_session(wp,item,binding) or any(
                            b["phase"] in delivery.WRITER_PHASES and (b["session"] == binding["session"] or b.get("orca") == binding.get("orca"))
                            for b in item["execution_sessions"]):
                        raise ValueError("写手会话不能登记独立首审")
                    receipt = dict(queue_item=item["id"], session=binding["session"],dispatch=binding["dispatch"],
                                   turn=binding["turn"],authority=binding.get("authority","turn"),revision=delivery.identifier(args.revision),verdict=args.verdict)
                    if item.setdefault("first_review_receipt",receipt) != receipt:
                        raise ValueError("已有首审回执，不能覆盖")
                _write_items_atomic(wp,items)
            return 0
        if args.cmd == "attach":
            execution.attach(wp, args.task_id, args.phase, args.version)
            return 0
        if args.cmd == "start":
            item = start_task(
                args.task_id,
                paths=wp,
                phase="review" if args.blind_review else args.phase,
                version=args.version,
                blind_review=args.blind_review,
            )
            print(f"派单：原生 task-create 后、worker-start 前，用 queue link-task {item['id']} 登记原生任务及阶段。")
            if not args.blind_review and args.phase != "review":
                for check in defects.checks(wp, item, read_queue_snapshot(wp)):
                    print(check)
            print(f"已启动：{item['id']} | serial_group={item['serial_group']} | {item['title']}")
            return 0

        if args.cmd == "done":
            quality = delivery.read_input(sys.stdin) if args.quality_stdin else None
            incidents = quality.pop("defects", None) if quality is not None else None
            item, upcoming, quota_info = done_task(
                args.task_id,
                note=args.note,
                result=args.result,
                paths=wp,
                quality=quality, incidents=incidents,
                check_quota=not args.no_quota,
                quota_probe_fn=quota_probe_fn,
            )
            source_notify: dict[str, Any] | None = None
            if args.notify_source:
                source_notify = notify_task_source(item, event="done", orca_runner=orca_runner)
            if args.as_json:
                payload: dict[str, Any] = {
                    "item": item,
                    "next_runnable": upcoming,
                    "quota": quota_info,
                }
                if source_notify is not None:
                    payload["source_notify"] = source_notify
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"已结案：{item['id']} | {item['title']}")
                if upcoming is not None:
                    print(f"下一条可出队工单：{format_item_line(upcoming, wp)}")
                    hint = format_done_quota_hint(upcoming, quota_info)
                    if hint:
                        print(hint)
                else:
                    print("下一条可出队工单：无")
                if source_notify is not None:
                    if source_notify["sent"]:
                        print(f"派单方回执：已发送至 {source_notify['target']}")
                    elif source_notify["reason"] in ("no_bot_source", "self_source_skipped"):
                        print(f"派单方回执：跳过（{source_notify['reason']}）")
                    else:
                        print(f"派单方回执告警：发送失败（{source_notify['reason']}）", file=sys.stderr)
            return 0

        if args.cmd == "block":
            item, upcoming = block_task_with_next(args.task_id, reason=args.reason, paths=wp, handoff_to=args.handoff_to)
            source_notify = None
            if args.notify_source:
                source_notify = notify_task_source(item, event="block", orca_runner=orca_runner)
            if args.as_json:
                payload = {
                    "item": item,
                    "next_runnable": upcoming,
                }
                if source_notify is not None:
                    payload["source_notify"] = source_notify
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"已标记阻塞：{item['id']} | 原因：{item['note']}")
                if upcoming is not None:
                    print(f"下一条可出队工单：{format_item_line(upcoming, wp)}")
                else:
                    print("下一条可出队工单：无")
                if source_notify is not None:
                    if source_notify["sent"]:
                        print(f"派单方回执：已发送至 {source_notify['target']}")
                    elif source_notify["reason"] in ("no_bot_source", "self_source_skipped"):
                        print(f"派单方回执：跳过（{source_notify['reason']}）")
                    else:
                        print(f"派单方回执告警：发送失败（{source_notify['reason']}）", file=sys.stderr)
            return 0

        if args.cmd == "cancel":
            item = cancel_task(args.task_id, reason=args.reason, paths=wp)
            print(f"已取消：{item['id']} | 原因：{item['note']}")
            return 0
    except (QueueError, ValueError, sqlite3.Error) as exc:
        print(f"Queue error: {exc}", file=sys.stderr)
        return 1

    return 1
