"""零宿主依赖的跨大厂 CLI 任务派单与可选自动盲审闭环（`agent-ops dispatch`）。

核心能力：
- 按实时额度路由自动挑选执行引擎（claude / codex / antigravity），也支持 `--engine` / `--model` 显式覆盖；
- 零 Orca 依赖，直接调用各引擎原生无头 CLI 在目标仓库执行薄信封任务；
- 传入 `--review` 时，编码完成后自动排除写手引擎并调用 `review-diff` 执行跨大厂独立只读盲审。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_ops import quota
from agent_ops.commands import review
from agent_ops.paths import WorkspacePaths, resolve_cli_binary

TEMPLATE_ROUTING_PATH = Path(__file__).resolve().parents[1] / "config" / "agent-routing.example.json"
MAX_SPEC_CHARS = 12_000


def build_dispatch_prompt(repo: Path, task: str, spec_path: Path | None = None) -> str:
    """Assemble a concise thin-envelope prompt for a headless coding/research worker."""
    parts = [
        "你现在是独立执行任务的工程 Worker，请严格遵守目标仓库规范，输出最小干净改动并运行受影响的验证命令。",
        f"\n## 目标仓库\n- 路径：{repo}",
        f"\n## 任务目标\n{task.strip()}",
    ]

    done_file = repo / "DONE.md"
    if done_file.is_file():
        parts.append(
            f"\n## DONE.md 验收契约\n{done_file.read_text(encoding='utf-8', errors='replace')[:8000]}"
        )

    if spec_path is not None:
        if not spec_path.is_file():
            raise FileNotFoundError(f"Spec file not found: {spec_path}")
        parts.append(
            f"\n## 任务规格书 ({spec_path.name})\n{spec_path.read_text(encoding='utf-8', errors='replace')[:MAX_SPEC_CHARS]}"
        )

    parts.append(
        "\n## 收口回执要求\n完成后请仅返回 4 项事实：\n"
        "1. 结论与当前分支/改动状态；\n"
        "2. 改动文件与核心取舍（3-5 句）；\n"
        "3. 实测命令与结果（未验证项如实写明）；\n"
        "4. 待确认项（如有）。\n"
    )
    return "\n".join(parts)


def build_cli_command(agent: str, repo: Path, model: str | None = None) -> list[str]:
    """Map logical engine id to a native headless CLI execution command."""
    key = agent.lower()
    if key == "claude":
        cmd = [resolve_cli_binary("claude"), "-p"]
        if model:
            cmd.extend(["--model", model])
        return cmd
    if key == "codex":
        cmd = [resolve_cli_binary("codex"), "exec", "--full-auto", "-C", str(repo)]
        if model:
            cmd.extend(["-m", model])
        cmd.append("-")
        return cmd
    if key == "antigravity":
        cmd = [resolve_cli_binary("agy"), "-p"]
        if model:
            cmd.extend(["--model", model])
        return cmd
    raise ValueError(f"Unsupported dispatch engine: {agent}")


def _load_routing_config(wp: WorkspacePaths) -> dict[str, Any]:
    if wp.routing_config.is_file():
        return json.loads(wp.routing_config.read_text(encoding="utf-8"))
    return json.loads(TEMPLATE_ROUTING_PATH.read_text(encoding="utf-8"))


def pick_worker(
    slot: str,
    exclude: list[str],
    explicit_engine: str | None,
    explicit_model: str | None,
    *,
    wp: WorkspacePaths | None = None,
) -> dict[str, Any] | None:
    """Resolve worker engine/model either explicitly or via live quota routing."""
    if explicit_engine:
        return {"agent": explicit_engine.lower(), "model": explicit_model or "", "effort": "medium"}

    paths = wp or WorkspacePaths.from_env()
    config = _load_routing_config(paths)
    green_min = float(config["thresholds"]["green_min_percent"])
    yellow_min = float(config["thresholds"]["yellow_min_percent"])
    now_ts = datetime.now(timezone.utc).timestamp()
    probes = {
        "antigravity": quota.probe_antigravity(now_ts, green_min, yellow_min),
        "claude": quota.probe_claude(now_ts, green_min, yellow_min),
        "codex": quota.probe_codex(now_ts, green_min, yellow_min),
    }
    quota.apply_local_cooldowns(probes, quota.load_local_cooldowns(now_ts))
    routing = quota.resolve_routing(config, probes)
    return quota.pick_task(config, probes, routing, slot, {e.lower() for e in exclude})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Host-agnostic cross-CLI task dispatcher with optional cross-vendor blind review"
    )
    parser.add_argument("--task", required=True, help="Concise task objective for the worker")
    parser.add_argument("--repo", default=".", help="Target repository directory (default: current directory)")
    parser.add_argument("--spec", default=None, help="Optional path to a task spec markdown file")
    parser.add_argument(
        "--slot",
        choices=["T2", "T3", "T6", "T7"],
        default="T2",
        help="Quota routing slot when --engine is omitted (default: T2)",
    )
    parser.add_argument(
        "--engine",
        choices=["claude", "codex", "antigravity"],
        default=None,
        help="Explicitly choose worker CLI",
    )
    parser.add_argument("--model", default=None, help="Optional explicit model override")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Exclude engine from routing (repeatable: claude / codex / antigravity)",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help="Automatically run cross-vendor read-only `review-diff` after worker finishes",
    )
    parser.add_argument(
        "--review-slot",
        choices=["T4", "T5"],
        default="T5",
        help="Quota routing slot for post-task review when --review is enabled (default: T5)",
    )
    parser.add_argument(
        "--print-only",
        action="store_true",
        help="Print resolved worker command and prompt stats without invoking CLI",
    )
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"Error: repository directory not found: {repo}", file=sys.stderr)
        return 1

    spec_path = Path(args.spec).resolve() if args.spec else None
    try:
        prompt = build_dispatch_prompt(repo, args.task, spec_path=spec_path)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    picked = pick_worker(args.slot, args.exclude, args.engine, args.model)
    if not picked:
        print(
            "BLOCKED: 当前无可用执行引擎（额度全红或被排除），请等待额度重置或显式指定 --engine。",
            file=sys.stderr,
        )
        return 2

    cmd = build_cli_command(picked["agent"], repo, picked.get("model") or None)
    if args.print_only:
        print(f"Worker:  agent={picked['agent']} model={picked.get('model') or 'default'} slot={args.slot}")
        print(f"Command: {' '.join(cmd)}")
        print(f"Repo:    {repo} | Prompt: {len(prompt)} chars")
        if args.review:
            print(f"Review:  enabled (slot={args.review_slot}, exclude={picked['agent']})")
        return 0

    proc = subprocess.run(cmd, input=prompt, text=True, cwd=str(repo), check=False)
    if proc.returncode != 0 or not args.review:
        return proc.returncode

    print(
        f"\n--- agent-ops dispatch: starting cross-vendor review (excluding {picked['agent']}) ---",
        file=sys.stderr,
    )
    return review.main(["--repo", str(repo), "--slot", args.review_slot, "--exclude", picked["agent"]])
