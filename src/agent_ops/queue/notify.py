"""任务队列与 Orca 宿主消息协同（最佳努力投递，失败不阻塞队列主流程）。

包含两类通知：
1. 新工单入队或解锁时，仅在检测不到在跑编码 Worker 且总控会话空闲时发送一次唤醒（带 30s 防抖 TTL，防消息风暴）；
2. 工单结单/阻塞/取消时向原派单会话回执结果。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Callable

from agent_ops.paths import WorkspacePaths, resolve_cli_binary
from .core import (
    ACTIVE_WORKER_STATES,
    BUSY_CHAT_STATES,
    _clear_notify_cycle_unlocked,
    _queue_lock,
    _read_notify_state_unlocked,
    _write_notify_state_unlocked,
    pick_next_item,
    read_queue_snapshot,
    utc_now_iso,
)

def _default_orca_runner(args: list[str], timeout_s: float = 5.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            [resolve_cli_binary("orca"), *args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout or proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def _parse_orca_ok_result(rc: int, out: str) -> dict[str, Any] | None:
    if rc != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None
    res = data.get("result")
    return res if isinstance(res, dict) else None


def _chat_is_busy(chat: dict[str, Any]) -> bool:
    if chat.get("closed"):
        return False
    for key in ("busy", "running", "inProgress", "activeTurn"):
        if chat.get(key) is True:
            return True
    for key in ("state", "status"):
        val = chat.get(key)
        if isinstance(val, str) and val.strip().lower() in BUSY_CHAT_STATES:
            return True
    return False


def _discover_leader_target(
    runner: Callable[[list[str], float], tuple[int, str]],
) -> tuple[str, str]:
    """Return (target, error_reason). Never selects an unrelated or ambiguous target."""
    rc_b, out_b = runner(["bot", "list", "--json"], 5.0)
    b_res = _parse_orca_ok_result(rc_b, out_b)
    if b_res is not None:
        bots = b_res.get("bots")
        if isinstance(bots, list):
            matches = [
                b for b in bots
                if isinstance(b, dict) and str(b.get("name", "")).strip().lower() == "ai leader"
            ]
            if len(matches) > 1:
                return "", "ambiguous_leader_bot"
            if len(matches) == 1:
                if matches[0].get("paused"):
                    return "", "leader_bot_paused"
                return "bot:AI Leader", ""

    env_target = os.environ.get("AGENT_OPS_LEADER_TARGET", "").strip()
    if env_target:
        return env_target, ""

    return "", "no_leader_target"


def _verify_target_idle(
    target: str,
    runner: Callable[[list[str], float], tuple[int, str]],
) -> tuple[bool, str]:
    """Fail-closed idle verification for the discovered target."""
    # Check supervised workers scoped to target Run if applicable, else local active workers.
    worker_args = ["orchestration", "worker-list", "--terminal-state", "active", "--limit", "20", "--json"]
    if target.startswith("run:"):
        worker_args.extend(["--run", target[4:]])
    rc_w, out_w = runner(worker_args, 5.0)
    w_res = _parse_orca_ok_result(rc_w, out_w)
    if w_res is None:
        return False, "worker_probe_unavailable"
    workers = w_res.get("workers")
    if not isinstance(workers, list):
        return False, "worker_probe_malformed"
    live_workers = [
        w for w in workers
        if isinstance(w, dict)
        and (
            w.get("liveness") not in ("exited", "stopped")
            or str(w.get("state", "")).lower() in ACTIVE_WORKER_STATES
        )
    ]
    if live_workers:
        return False, f"worker_busy({len(live_workers)})"

    if target == "bot:AI Leader":
        rc_c, out_c = runner(["bot", "chats", "--bot", "AI Leader", "--json"], 5.0)
        c_res = _parse_orca_ok_result(rc_c, out_c)
        if c_res is None:
            return False, "bot_chat_probe_unavailable"
        chats = c_res.get("chats")
        if not isinstance(chats, list):
            return False, "bot_chat_probe_malformed"
        if any(isinstance(c, dict) and _chat_is_busy(c) for c in chats):
            return False, "leader_chat_busy"

    return True, "idle"


def notify_leader_if_idle(
    item: dict[str, Any],
    paths: WorkspacePaths,
    *,
    claim_token: str | None = None,
    orca_runner: Callable[[list[str], float], tuple[int, str]] | None = None,
    pre_send_hook: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Wake target Leader only when verifiably idle; fail closed and stay silent otherwise."""
    runner = orca_runner or _default_orca_runner

    def _release_claim() -> None:
        if not claim_token:
            return
        try:
            with _queue_lock(paths):
                st = _read_notify_state_unlocked(paths)
                if st.get("token") == claim_token and st.get("state") == "pending":
                    _clear_notify_cycle_unlocked(paths)
        except Exception:
            pass

    try:
        target, err = _discover_leader_target(runner)
        if not target:
            _release_claim()
            return {"sent": False, "target": "", "reason": err}

        is_idle, idle_reason = _verify_target_idle(target, runner)
        if not is_idle:
            _release_claim()
            return {"sent": False, "target": target, "reason": idle_reason}

        if pre_send_hook is not None:
            pre_send_hook()

        # Re-check queue & claim token under lock right before sending to prevent stale wake-ups after start/block.
        with _queue_lock(paths):
            latest_items = read_queue_snapshot(paths)
            running_now = [it for it in latest_items if it.get("status") == "running"]
            if running_now:
                _release_claim_unlocked = _read_notify_state_unlocked(paths)
                if claim_token and _release_claim_unlocked.get("token") == claim_token:
                    _clear_notify_cycle_unlocked(paths)
                ids = ",".join(str(it.get("id")) for it in running_now)
                return {"sent": False, "target": target, "reason": f"queue_busy({ids})"}
            if pick_next_item(latest_items) is None:
                _release_claim_unlocked = _read_notify_state_unlocked(paths)
                if claim_token and _release_claim_unlocked.get("token") == claim_token:
                    _clear_notify_cycle_unlocked(paths)
                return {"sent": False, "target": target, "reason": "no_runnable_task"}
            if claim_token:
                st = _read_notify_state_unlocked(paths)
                if st.get("token") != claim_token:
                    return {"sent": False, "target": target, "reason": "notify_claim_invalidated"}

        subject = f"[Queue] {item['id']}"
        body = f"新工单 {item['id']} 已入队，请执行 agent-ops queue next 查看并出队。"
        rc_s, out_s = runner(
            [
                "orchestration",
                "send",
                "--to",
                target,
                "--type",
                "handoff",
                "--subject",
                subject,
                "--body",
                body,
            ],
            5.0,
        )
        if rc_s == 0:
            if claim_token:
                with _queue_lock(paths):
                    st = _read_notify_state_unlocked(paths)
                    if st.get("token") == claim_token:
                        st["state"] = "sent"
                        st["sent_at"] = utc_now_iso()
                        _write_notify_state_unlocked(paths, st)
            return {"sent": True, "target": target, "reason": "notified"}

        _release_claim()
        return {"sent": False, "target": target, "reason": f"send_failed({out_s.strip()[:80]})"}
    except Exception as exc:
        _release_claim()
        return {"sent": False, "target": "", "reason": f"notify_error({type(exc).__name__})"}


def notify_task_source(
    item: dict[str, Any],
    *,
    event: str,
    orca_runner: Callable[[list[str], float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Send a best-effort one-line receipt to bot:<name> source after queue mutation.
    Never raises and never rolls back persisted queue writes."""
    target = ""
    try:
        source = str(item.get("source") or "").strip()
        if not source.startswith("bot:"):
            return {"sent": False, "target": "", "reason": "no_bot_source"}
        bot_name = source[4:].strip()
        if not bot_name:
            return {"sent": False, "target": "", "reason": "no_bot_source"}
        target = f"bot:{bot_name}"
        if bot_name.lower() == "ai leader":
            return {"sent": False, "target": target, "reason": "self_source_skipped"}

        runner = orca_runner or _default_orca_runner
        task_id = re.sub(r"\s+", " ", str(item.get("id") or "")).strip() or "unknown"
        repo = re.sub(r"\s+", " ", str(item.get("repo") or "")).strip()
        if event == "done":
            raw_summary = str(item.get("result") or item.get("note") or item.get("title") or "")
            status_tag = "done"
            prefix = f"工单 {task_id} 已结单（{repo}）"
        else:
            raw_summary = str(item.get("note") or item.get("title") or "")
            status_tag = "blocked"
            prefix = f"工单 {task_id} 已阻塞停 Gate（{repo}）"
        one_line = re.sub(r"\s+", " ", raw_summary).strip()[:240]
        body = f"{prefix}：{one_line}" if one_line else prefix
        subject = f"[Queue] {task_id} {status_tag}"

        rc, out = runner(
            [
                "orchestration",
                "send",
                "--to",
                target,
                "--type",
                "handoff",
                "--subject",
                subject,
                "--body",
                body,
            ],
            5.0,
        )
        if rc == 0:
            return {"sent": True, "target": target, "reason": "notified"}
        clean_out = re.sub(r"\s+", " ", str(out or "")).strip()[:80]
        return {"sent": False, "target": target, "reason": f"send_failed({clean_out})"}
    except Exception as exc:
        return {"sent": False, "target": target, "reason": f"notify_error({type(exc).__name__})"}
