"""总控开局紧凑态势卡（`agent-ops brief`，约 500 Token），用于跨会话零漂移薄上下文交接。

一屏聚合置顶任务队列、三引擎实时额度组合、活跃 `任务状态/` 索引、子仓库脏改/分支状态以及近期交付与健康红灯。
"""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_ops import queue, quota, rsi
from agent_ops.commands import health
from agent_ops.paths import WorkspacePaths

TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _extract_task_summary(path: Path) -> tuple[str, str]:
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    title = path.stem
    for ln in lines[:10]:
        s = ln.strip()
        if s.startswith("# "):
            title = s[2:].strip()
            break
    hint = ""
    in_todo = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("#") and any(k in s for k in ("待办", "待确认", "下一步")):
            in_todo = True
            continue
        if in_todo:
            if s.startswith("#"):
                break
            if s.startswith(("-", "*", "1.", "2.")):
                hint = s.lstrip("-*0123456789. ").strip()
                break
    if not hint:
        for ln in reversed(lines[-15:]):
            s = ln.strip()
            if s.startswith("-") and len(s) > 4:
                hint = s.lstrip("- ").strip()
                break
    if len(hint) > 68:
        hint = hint[:67] + "…"
    if len(title) > 36:
        title = title[:35] + "…"
    return title, hint


def _git_short_status(repo_dir: Path) -> tuple[str, int, int] | None:
    if not (repo_dir / ".git").exists():
        return None
    try:
        br = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).strip()
        st = subprocess.check_output(
            ["git", "-C", str(repo_dir), "status", "--short"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).splitlines()
        modified = sum(1 for ln in st if ln and not ln.startswith("??"))
        untracked = sum(1 for ln in st if ln.startswith("??"))
        return br, modified, untracked
    except Exception:
        return None


def generate_brief(
    paths: WorkspacePaths | None = None,
    max_tasks: int = 10,
    include_live_quota: bool = True,
    now: datetime | None = None,
) -> str:
    wp = paths or WorkspacePaths.from_env()
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    cn_time = now_dt.astimezone(TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M 北京时间")

    out: list[str] = [f"# Leader 启动态势卡（{cn_time}）", ""]

    # 0. Task Queue (running, blocked, top 5 queued)
    out.append("## 0. 待出队与在跑工单（Queue）")
    try:
        all_q = queue.load_queue(wp)
    except queue.QueueCorruptError as exc:
        out.append(f"- 队列文件损坏告警：{exc}")
    else:
        running_q = [it for it in all_q if it.get("status") == "running"]
        blocked_q = [it for it in all_q if it.get("status") == "blocked"]
        queued_q = queue.sort_queued_items([it for it in all_q if it.get("status") == "queued"])
        shown_q = running_q + blocked_q + queued_q[:5]
        if shown_q:
            for it in shown_q:
                out.append(queue.format_item_line(it, wp))
            if len(queued_q) > 5:
                out.append(f"- 其余 {len(queued_q) - 5} 条 queued 工单省略，运行 `agent-ops queue list` 查看")
        else:
            out.append("- 当前无在跑、阻塞或待出队工单")

    # 1. Quota & active routing combo
    out.extend(["", "## 1. 三引擎额度与路由"])
    if include_live_quota and wp.routing_config.exists():
        try:
            cfg = json.loads(wp.routing_config.read_text(encoding="utf-8"))
            g_min = float(cfg["thresholds"]["green_min_percent"])
            y_min = float(cfg["thresholds"]["yellow_min_percent"])
            probes = {
                "antigravity": quota.probe_antigravity(now_ts, g_min, y_min, timeout_s=8),
                "claude": quota.probe_claude(
                    now_ts,
                    g_min,
                    y_min,
                    snapshot_path=wp.claude_rate_limits_file,
                    claude_projects_dir=wp.claude_projects_dir,
                ),
                "codex": quota.probe_codex(now_ts, g_min, y_min),
            }
            quota.apply_local_cooldowns(probes, quota.load_local_cooldowns(now_ts, cooldown_path=wp.cooldown_file))
            routing = quota.resolve_routing(cfg, probes)
            parts = []
            for eng in ("antigravity", "claude", "codex"):
                p = probes[eng]
                rem = f"{p['remaining_percent']:.0f}%" if p["remaining_percent"] is not None else ("不可用" if p["status"] == "RED" else "可用")
                parts.append(f"{eng}={p['status']}({rem})")
            out.append(f"- 组合：{routing['combination_label']} [{routing['topology']}] | " + " / ".join(parts))
            t2 = routing["assignments"].get("T2")
            t4 = routing["assignments"].get("T4")
            if t2 and t4:
                out.append(f"- 默认主力：编码 `{t2['agent']}/{t2['model']}:{t2['effort']}`，盲审 `{t4['agent']}/{t4['model']}:{t4['effort']}`")
        except Exception as exc:
            out.append(f"- 额度探测异常：{exc}")
    else:
        out.append("- 已跳过实时额度探测（可跑 `agent-ops quota` 查看）")

    # 2. Active task state index (top N most recent)
    out.extend(["", f"## 2. 活跃任务状态（最近 {max_tasks} 项）"])
    if wp.task_state_dir.exists():
        active = [
            p for p in wp.task_state_dir.rglob("*.md")
            if "归档" not in p.parts and "参考" not in p.parts
        ]
        active.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if not active:
            out.append("- 无活跃任务状态文件")
        else:
            for p in active[:max_tasks]:
                age_d = max(0.0, (now_ts - p.stat().st_mtime) / 86400)
                rel = p.relative_to(wp.task_state_dir)
                title, hint = _extract_task_summary(p)
                suffix = f" => {hint}" if hint else ""
                out.append(f"- [{age_d:.1f}d] `{rel}`（{title}）{suffix}")
            if len(active) > max_tasks:
                out.append(f"- 其余 {len(active) - max_tasks} 篇活跃状态省略，按需查看 `任务状态/`")
    else:
        out.append("- 未找到 `任务状态/` 目录")

    # 3. Workspace repos dirty status & worktrees
    out.extend(["", "## 3. 仓库现场与 Worktree"])
    dirty_lines: list[str] = []
    present_count = 0
    for repo in wp.local_repos():
        st = _git_short_status(wp.workspace_root / repo)
        if st is None:
            continue
        present_count += 1
        br, mod, untr = st
        if mod > 0 or untr > 0 or br not in ("main", "master"):
            dirty_lines.append(f"- `{repo}`（分支 `{br}`）：已改 `{mod}`，未跟踪 `{untr}`")
    if dirty_lines:
        out.extend(dirty_lines)
    elif present_count:
        out.append(f"- {present_count} 个仓库全部干净且位于主分支")
    else:
        out.append("- 当前工作区未检测到子仓库")

    wt_dir = wp.workspace_root / ".worktrees"
    if wt_dir.exists():
        wts = sorted(d.name for d in wt_dir.iterdir() if d.is_dir())
        if wts:
            out.append(f"- 现存 worktree：{', '.join(wts)}")

    # 4. Recent engineering deliveries & health alerts
    out.extend(["", "## 4. 近期工程交付与健康红灯"])
    if wp.metrics_file.exists():
        active, malformed = rsi.active_metrics(wp)
        rows = [r for r in active if rsi.is_engineering_run(r)]
        if malformed:
            out.append(f"- 损坏遥测行：{malformed}")
        for r in rows[-3:]:
            ci_str = "CI首轮过" if r.get("ci_first_pass") is True else ("CI返工" if r.get("ci_first_pass") is False else "无CI")
            counts = [r.get(k) for k in ("blind_high", "blind_med", "blind_low")]
            blind = f"盲审拦 {sum(counts)}" if None not in counts else "盲审未知"
            out.append(f"- `{str(r.get('ts', ''))[:10]}` `{r.get('repo')}` `{r.get('task')}`（{ci_str}，{blind}）")
        if not rows:
            out.append("- 暂无近期工程交付记录")
    else:
        out.append("- 暂无 RSI 工程交付记录")

    health_lines, _ = health.audit_file_budgets(wp, now=now_dt)
    alerts = [ln for ln in health_lines if ("OVER" in ln or "WARN" in ln)]
    if alerts:
        out.extend(alerts)
    else:
        out.append("- 硬预算体检：全项 OK")

    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit compact Leader boot briefing (~500 tokens)")
    parser.add_argument("--checks-for", metavar="TASK", help="只输出指定工单最多三项开发前检查")
    parser.add_argument("--max-tasks", type=int, default=10, help="Max active 任务状态 items to list")
    parser.add_argument("--no-quota", action="store_true", help="Skip live quota probe for instant offline output")
    args = parser.parse_args(argv)
    if args.checks_for:
        from agent_ops.delivery import defects
        wp = WorkspacePaths.from_env()
        items = queue.read_queue_snapshot(wp)
        item = next((i for i in items if i["id"] == args.checks_for), None)
        if item:
            for line in defects.checks(wp, item, items):
                print(line)
        return 0
    print(generate_brief(max_tasks=args.max_tasks, include_live_quota=not args.no_quota), end="")
    return 0
