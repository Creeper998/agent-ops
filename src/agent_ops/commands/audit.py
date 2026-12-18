"""纯本地 0 Token 定时工作区巡检汇总与成熟 L1 清单消费器（`agent-ops audit`）。

聚合队列、额度路由、各仓库近 24h `main` GitHub Actions 状态、7 天 RSI 质量趋势与硬预算体检，
原子替换写入 `.local/automation-latest-report.md`；开启 `--apply-l1` 时仅自动写入成熟 `[L1]` 清单条目，`[L2]` 强制跳过。
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from agent_ops import queue, quota, rsi
from agent_ops.commands import health
from agent_ops.paths import WorkspacePaths

TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")

BAD_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})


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


def _default_gh_runner(args: list[str], timeout_s: float = 12.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["gh", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def _audit_single_repo_ci(
    gh_repo: str,
    now_dt: datetime,
    gh_runner: Callable[[list[str], float], tuple[int, str]],
) -> str:
    rc, out = gh_runner(
        [
            "run",
            "list",
            "-R",
            gh_repo,
            "--branch",
            "main",
            "--limit",
            "10",
            "--json",
            "databaseId,workflowName,status,conclusion,createdAt,headSha,url",
        ],
        12.0,
    )
    if rc != 0:
        first_err = (out.strip().splitlines() or ["gh query failed"])[0][:100]
        return f"- `{gh_repo}`：查询失败（{first_err}）"
    try:
        runs = json.loads(out)
    except json.JSONDecodeError:
        return f"- `{gh_repo}`：返回 JSON 解析失败"
    if not isinstance(runs, list):
        return f"- `{gh_repo}`：返回格式异常"
    if not runs:
        return f"- `{gh_repo}`：`main` 暂无历史 CI 记录"

    cutoff = now_dt - timedelta(hours=24)
    recent: list[dict[str, Any]] = []
    for r in runs:
        if not isinstance(r, dict):
            continue
        dt = health.parse_iso_ts(str(r.get("createdAt", "")))
        if dt is not None and dt >= cutoff:
            recent.append(r)

    if not recent:
        latest = runs[0] if isinstance(runs[0], dict) else {}
        concl = latest.get("conclusion") or latest.get("status") or "unknown"
        sha = str(latest.get("headSha", ""))[:7]
        ts = str(latest.get("createdAt", ""))[:10]
        return f"- `{gh_repo}`：近 24h 无新运行（最近一次 `{ts}` `{sha}` {concl}）"

    failed = [
        r for r in recent
        if str(r.get("conclusion") or "").lower() in BAD_CONCLUSIONS
    ]
    running = [
        r for r in recent
        if str(r.get("status") or "").lower() in ("queued", "in_progress", "waiting", "pending")
    ]
    passed = [
        r for r in recent
        if str(r.get("conclusion") or "").lower() == "success"
    ]

    latest = recent[0]
    latest_sha = str(latest.get("headSha", ""))[:7]
    latest_concl = str(latest.get("conclusion") or latest.get("status") or "unknown").lower()
    latest_tag = f"最新 `{latest_sha}` {latest_concl}"

    if failed:
        samples = []
        for f in failed[:3]:
            wf = f.get("workflowName") or "workflow"
            sha = str(f.get("headSha", ""))[:7]
            url = f.get("url") or ""
            samples.append(f"`{wf}` (`{sha}` {f.get('conclusion')}) {url}".strip())
        severity = "已有历史失败（最新已绿）" if latest_concl == "success" else "**异常**"
        return (
            f"- `{gh_repo}`：{severity}（{latest_tag}，近 24h 共 `{len(recent)}` 次，成功 `{len(passed)}` / 失败 `{len(failed)}` / 运行中 `{len(running)}`）=> "
            + "；".join(samples)
        )
    if running:
        return f"- `{gh_repo}`：进行中（{latest_tag}，近 24h 共 `{len(recent)}` 次，成功 `{len(passed)}`，运行中 `{len(running)}`）"
    return f"- `{gh_repo}`：正常（{latest_tag}，近 24h 共 `{len(recent)}` 次，成功 `{len(passed)}` / 失败 `0`）"


def generate_audit_report(
    *,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    include_quota: bool = True,
    include_ci: bool = True,
    write_report: bool = True,
    apply_l1: bool = False,
    gh_runner: Callable[[list[str], float], tuple[int, str]] | None = None,
) -> str:
    wp = paths or WorkspacePaths.from_env()
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    cn_time = now_dt.astimezone(TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M 北京时间")
    utc_time = now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    mode = "巡检并消费成熟 L1 提案" if apply_l1 else "只读巡检"
    out: list[str] = [
        f"# 工作区定时{mode}汇总（{cn_time}）",
        "",
        f"- 生成时间（UTC）：`{utc_time}`",
        f"- 执行模式：纯本地脚本{mode}（0 Token）",
        "",
    ]

    # 1. Queue snapshot
    out.append("## 1. 跨会话任务队列（Queue）")
    try:
        all_q = queue.read_queue_snapshot(wp)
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
                out.append(f"- 其余 {len(queued_q) - 5} 条 queued 工单省略")
        else:
            out.append("- 当前无在跑、阻塞或待出队工单")

    # 2. Live 3-engine quota & routing
    out.extend(["", "## 2. 三引擎实时额度与路由组合"])
    if include_quota and wp.routing_config.exists():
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
                rem = (
                    f"{p['remaining_percent']:.0f}%"
                    if p["remaining_percent"] is not None
                    else ("不可用" if p["status"] == "RED" else "可用")
                )
                parts.append(f"{eng}={p['status']}({rem})")
            out.append(f"- 当前组合：{routing['combination_label']} [{routing['topology']}] | " + " / ".join(parts))
            t2 = routing["assignments"].get("T2")
            t4 = routing["assignments"].get("T4")
            if t2 and t4:
                out.append(
                    f"- 默认主力：编码 `{t2['agent']}/{t2['model']}:{t2['effort']}`，"
                    f"盲审 `{t4['agent']}/{t4['model']}:{t4['effort']}`"
                )
        except Exception as exc:
            out.append(f"- 额度探测异常：{exc}")
    else:
        out.append("- 已跳过实时额度探测")

    # 3. Workspace repos 24h main CI/deploy status
    out.extend(["", "## 3. 仓库过去 24h `main` CI 与部署状态"])
    if include_ci:
        gh_repos = wp.github_repos()
        if gh_repos:
            runner = gh_runner or _default_gh_runner
            for gh_repo in gh_repos:
                out.append(_audit_single_repo_ci(gh_repo, now_dt, runner))
        else:
            out.append("- 未检测到配置或关联 GitHub 远端的仓库（可在 `config/agent-routing.json` 的 `pilot_repos` 配置）")
    else:
        out.append("- 已跳过 GitHub Actions 查询（`--no-ci`）")

    # 4. Bounded RSI 7-day metrics & proposals + health budgets
    out.extend(["", "## 4. Bounded RSI 质量趋势、提案与防膨胀体检"])
    health_snapshot = health.audit_file_budgets(wp, now=now_dt)
    publish = write_report or apply_l1
    with rsi.metrics_lock(wp) if publish else nullcontext():
        rsi_report = rsi.analyze_snapshot(days=7, min_repeat=2, paths=wp, now=now_dt,
                                          publish=publish, health_snapshot=health_snapshot)
        if apply_l1:
            consumed = rsi.apply_l1_proposals(apply=True, paths=wp, date_str=now_dt.date().isoformat())
            out.append(f"- L1 消费：写入 {len(consumed.applied)} 条，去重 {len(consumed.skipped_duplicate)} 条，"
                       f"L2 跳过 {len(consumed.skipped_l2)} 条，预算拦截 {len(consumed.skipped_budget)} 条。")
    rsi_lines = [ln for ln in rsi_report.split("\n") if ln.strip()]
    summary_picked = [
        ln for ln in rsi_lines
        if ln.startswith("- 统计任务数：")
        or ln.startswith(("- 交付核算：", "- 可比交付：", "- 阶段与模型用量：", "- 评审与返工明细："))
        or ln.startswith("- 流程与运维记录：")
        or ln.startswith("- CI 首轮一次通过率：")
        or ln.startswith("- 跨模型盲审上线前拦截缺陷：")
        or ln.startswith("- Codex Prompt Caching")
        or ln.startswith("- **[L1]")
        or ln.startswith("- **[L2]")
    ]
    if summary_picked:
        out.extend(summary_picked)
    else:
        out.append("- 近 7 天无新增工程遥测或异常提案")

    health_lines, _ = health_snapshot
    alerts = [ln for ln in health_lines if ("OVER" in ln or "WARN" in ln)]
    if alerts:
        out.extend(["", "### 健康告警（WARN / OVER）"])
        out.extend(alerts)
    else:
        out.append("- 全工作区硬预算体检：全项 OK")

    report = "\n".join(out) + "\n"
    if write_report:
        with rsi.metrics_lock(wp):
            _atomic_write_text(wp.audit_report_file, report)
    return report


def main(argv: list[str] | None = None, paths: WorkspacePaths | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Zero-token read-only workspace audit summary (writes .local/automation-latest-report.md)"
    )
    parser.add_argument("--apply-l1", action="store_true", help="Publish current proposals and apply mature L1 checklist items")
    parser.add_argument("--no-ci", action="store_true", help="Skip GitHub Actions 24h CI lookup")
    parser.add_argument("--no-quota", action="store_true", help="Skip live 3-engine quota probe")
    parser.add_argument("--no-write", action="store_true", help="Print to stdout without writing report file")
    parser.add_argument("--quiet", action="store_true", help="Write report file without printing full markdown")
    args = parser.parse_args(argv)

    wp = paths or WorkspacePaths.from_env()
    report = generate_audit_report(
        paths=wp,
        include_quota=not args.no_quota,
        include_ci=not args.no_ci,
        write_report=not args.no_write,
        apply_l1=args.apply_l1,
    )
    if args.quiet:
        print(f"Wrote audit report: {wp.audit_report_file} ({len(report.encode('utf-8')):,} bytes)")
    else:
        print(report, end="")
    return 0
