"""工作区只读环境体检命令（`agent-ops doctor`）。

检测本机引擎 CLI 版本与登录/额度状态、工作区配置与仓库数量、以及 Orca 宿主可用性，
对每个缺口给出一条可直接执行的修复提示；全程严格只读，不创建或修改任何文件。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from agent_ops import quota
from agent_ops.paths import WorkspacePaths, resolve_cli_binary

ENGINE_CLIS: tuple[tuple[str, str, str], ...] = (
    ("antigravity", "Antigravity", "agy"),
    ("claude", "Claude Code", "claude"),
    ("codex", "Codex", "codex"),
)

DEFAULT_GREEN_MIN = 25.0
DEFAULT_YELLOW_MIN = 10.0
PROBE_TIMEOUT_S = 8


@dataclass
class CliCheck:
    command: str
    binary: str | None = None
    version: str | None = None


@dataclass
class EngineCheck:
    key: str
    label: str
    cli: CliCheck
    quota_status: str | None = None
    remaining_percent: float | None = None
    note: str = ""
    hint: str = ""


@dataclass
class DoctorReport:
    workspace: WorkspacePaths
    workspace_exists: bool
    git_repos: int
    routing_config_exists: bool
    checklist_exists: bool
    local_dir_exists: bool
    engines: list[EngineCheck] = field(default_factory=list)
    orca_binary: str | None = None
    orca_command_env: str | None = None


def _find_cli(name: str, home_dir: Path, env: Mapping[str, str]) -> str | None:
    """Resolve a CLI the same way the rest of agent-ops does, or None if absent."""
    found = resolve_cli_binary(name, home_dir=home_dir, env=env)
    if not found:
        return None
    if "/" in found:
        p = Path(found)
        return found if p.is_file() and os.access(p, os.X_OK) else None
    return found if shutil.which(found, path=env.get("PATH", "")) else None


def _cli_version(binary: str, env: Mapping[str, str], timeout: float = 5.0) -> str | None:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=dict(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines():
        if line.strip():
            return line.strip()
    return None


def count_git_repos(root: Path, max_depth: int = 2, *, exclude: Path | None = None) -> int:
    """Count git repos directly under root or one grouping folder deep."""
    if not root.is_dir():
        return 0
    excl_real = exclude.resolve() if exclude is not None else None
    count = 0
    try:
        children = sorted(root.iterdir())
    except OSError:
        return 0
    for child in children:
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        try:
            if excl_real is not None and child.resolve() == excl_real:
                continue
        except OSError:
            continue
        if (child / ".git").exists():
            count += 1
            continue
        if max_depth < 2:
            continue
        try:
            grands = sorted(child.iterdir())
        except OSError:
            continue
        for grand in grands:
            if grand.name.startswith(".") or grand.is_symlink() or not grand.is_dir():
                continue
            try:
                if excl_real is not None and grand.resolve() == excl_real:
                    continue
            except OSError:
                continue
            if (grand / ".git").exists():
                count += 1
    return count


def _thresholds(paths: WorkspacePaths) -> tuple[float, float]:
    try:
        cfg = json.loads(paths.routing_config.read_text(encoding="utf-8"))
        return (
            float(cfg["thresholds"]["green_min_percent"]),
            float(cfg["thresholds"]["yellow_min_percent"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_GREEN_MIN, DEFAULT_YELLOW_MIN


def _run_probes(paths: WorkspacePaths, engine_keys: set[str]) -> dict[str, dict[str, Any]]:
    green_min, yellow_min = _thresholds(paths)
    now_ts = datetime.now(timezone.utc).timestamp()
    probes: dict[str, dict[str, Any]] = {}
    if "antigravity" in engine_keys:
        try:
            probes["antigravity"] = quota.probe_antigravity(now_ts, green_min, yellow_min, timeout_s=PROBE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - a failed probe must not hide the rest of the report
            probes["antigravity"] = {"status": "UNKNOWN", "note": f"探测异常: {exc}"}
    if "claude" in engine_keys:
        try:
            probes["claude"] = quota.probe_claude(
                now_ts,
                green_min,
                yellow_min,
                snapshot_path=paths.claude_rate_limits_file,
                claude_projects_dir=paths.claude_projects_dir,
            )
        except Exception as exc:  # noqa: BLE001
            probes["claude"] = {"status": "UNKNOWN", "note": f"探测异常: {exc}"}
    if "codex" in engine_keys:
        try:
            probes["codex"] = quota.probe_codex(now_ts, green_min, yellow_min)
        except Exception as exc:  # noqa: BLE001
            probes["codex"] = {"status": "UNKNOWN", "note": f"探测异常: {exc}"}
    try:
        quota.apply_local_cooldowns(probes, quota.load_local_cooldowns(now_ts, cooldown_path=paths.cooldown_file))
    except Exception:  # noqa: BLE001 - cooldowns are best-effort
        pass
    return probes


def _hint_for(engine: EngineCheck) -> str:
    cmd = engine.cli.command
    if engine.cli.binary is None:
        return f"未安装 {cmd}：装好后重跑 agent-ops doctor，或跳过该引擎"
    if engine.quota_status is None:
        return "已安装；本次未探测额度"
    note = engine.note
    if any(k in note for k in ("登录", "掉线", "Sign in", "sign in", "credential")):
        return f"凭证掉线：在终端跑一次 {cmd} 完成登录"
    if engine.quota_status == "GREEN":
        return "可用"
    if engine.quota_status == "YELLOW":
        return "额度偏低：只派轻量任务"
    if engine.quota_status == "RED":
        return "额度耗尽或不可用：等重置，或派发时排除该引擎"
    return f"状态未知：检查 {cmd} 是否可用"


def _summary(engines: list[EngineCheck]) -> str:
    installed = [e for e in engines if e.cli.binary]
    usable = [e for e in engines if e.quota_status in ("GREEN", "YELLOW")]
    red = [e for e in engines if e.quota_status == "RED"]
    if not installed:
        return "未检测到任何引擎 CLI：先安装 claude / codex / agy 之一"
    if usable:
        return f"可用引擎 {len(usable)}/{len(installed)}：可以正常派发"
    if red and len(red) == len(installed):
        return f"{len(red)} 家引擎全部不可用：自动化任务会跳过并挂 Gate 等待重置"
    return "暂无可判定可用引擎：按上面的提示逐项处理"


def collect(
    paths: WorkspacePaths | None = None,
    *,
    home_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    probes: Mapping[str, dict[str, Any]] | None = None,
    include_quota: bool = True,
    version_timeout: float = 5.0,
) -> DoctorReport:
    wp = paths or WorkspacePaths.from_env()
    home = Path(home_dir) if home_dir is not None else Path.home()
    eff_env = env if env is not None else os.environ

    report = DoctorReport(
        workspace=wp,
        workspace_exists=wp.workspace_root.is_dir(),
        git_repos=count_git_repos(wp.workspace_root, exclude=wp.package_root),
        routing_config_exists=wp.routing_config.is_file(),
        checklist_exists=wp.checklist_file.is_file(),
        local_dir_exists=wp.local_dir.is_dir(),
        orca_binary=_find_cli("orca", home, eff_env),
        orca_command_env=eff_env.get("ORCA_CLI_COMMAND") or None,
    )

    for key, label, command in ENGINE_CLIS:
        binary = _find_cli(command, home, eff_env)
        engine = EngineCheck(key=key, label=label, cli=CliCheck(command=command, binary=binary))
        if binary:
            engine.cli.version = _cli_version(binary, eff_env, timeout=version_timeout)
        report.engines.append(engine)

    if include_quota:
        installed_keys = {e.key for e in report.engines if e.cli.binary}
        probe_map = dict(probes) if probes is not None else _run_probes(wp, installed_keys)
        for engine in report.engines:
            if not engine.cli.binary or engine.key not in probe_map:
                continue
            probe = probe_map[engine.key]
            engine.quota_status = str(probe.get("status") or "UNKNOWN")
            rem = probe.get("remaining_percent")
            if isinstance(rem, (int, float)) and not isinstance(rem, bool):
                engine.remaining_percent = float(rem)
            engine.note = str(probe.get("note") or "")

    for engine in report.engines:
        engine.hint = _hint_for(engine)
    return report


def cli_display(cli: CliCheck) -> str:
    if not cli.version:
        return cli.binary or "未安装"
    if cli.version.lower().startswith(cli.command.lower()):
        return cli.version
    return f"{cli.command} {cli.version}"


def render(report: DoctorReport) -> str:
    ws = report.workspace
    lines = ["agent-ops doctor（只读环境体检，不修改任何文件）", ""]
    lines.append(f"工作区  {ws.workspace_root}  {'✓' if report.workspace_exists else '✗ 不存在'}")
    lines.append(f"  路由配置  {ws.routing_config}  {'✓' if report.routing_config_exists else '✗（可运行 agent-ops init 生成）'}")
    lines.append(f"  盲审清单  {ws.checklist_file}  {'✓' if report.checklist_exists else '✗'}")
    lines.append(f"  本地目录  {ws.local_dir}  {'✓' if report.local_dir_exists else '✗（首次运行自动创建）'}")
    lines.append(f"  Git 仓    {report.git_repos}")
    lines.append("")
    lines.append("引擎")
    for e in report.engines:
        cli = e.cli
        name = cli_display(cli)
        status = e.quota_status or "-"
        rem = f"{e.remaining_percent:.0f}%" if e.remaining_percent is not None else "-"
        lines.append(f"  {e.label:<12} {status:<7} 剩 {rem:<5} {name}")
        if e.hint:
            lines.append(f"    → {e.hint}")
    lines.append("")
    lines.append("宿主")
    if report.orca_binary:
        lines.append(f"  orca  {report.orca_binary}  ✓ 已安装（完整模式：automations 可用）")
    else:
        lines.append("  orca  未检测到  - 独立模式（队列 / 盲审 / 额度照常可用）")
    lines.append("")
    lines.append(f"小结  {_summary(report.engines)}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, paths: WorkspacePaths | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only environment check: engine CLIs, workspace, host.")
    parser.add_argument("--no-quota", action="store_true", help="Skip live 3-engine quota probe")
    parser.add_argument("--workspace", help="Workspace root to inspect (default: $AGENT_OPS_WORKSPACE or discovered workspace)")
    args = parser.parse_args(argv)

    try:
        wp = paths or WorkspacePaths.from_env(workspace_root=args.workspace)
    except ValueError as exc:
        import sys
        print(f"无效工作区路径: {exc}", file=sys.stderr)
        return 2
    print(render(collect(wp, include_quota=not args.no_quota)), end="")
    return 0
