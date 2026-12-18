"""零宿主依赖的跨大厂 CLI 只读 Diff 盲审器（`agent-ops review-diff`）。

缓存友好与独立盲审设计：
- 提示词严格按 `[固定 Reviewer 红线 + 静态 review-checklist.md] -> [动态仓库范围与 DONE.md] -> [本次 Git Diff]`
  排序，最大化连续盲审的前缀 KV-Cache 命中率；
- 自动通过实时额度路由并排除写手引擎（`--exclude`），只喂客观 Diff 与验收标准，隔离写手自查偏见。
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
from agent_ops.paths import WorkspacePaths, resolve_cli_binary

MAX_DIFF_CHARS = 120_000


def collect_git_diff(repo: Path, base: str | None = None) -> tuple[str, str]:
    """Return (diff_label, diff_text) for the target git repository."""
    if base:
        proc = subprocess.run(
            ["git", "-C", str(repo), "diff", f"{base}...HEAD"],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"git diff {base}...HEAD failed")
        return f"{base}...HEAD", proc.stdout

    # Prefer staged + unstaged working tree diff; fall back to HEAD~1..HEAD if clean.
    wt = subprocess.run(
        ["git", "-C", str(repo), "diff", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    if wt.returncode == 0 and wt.stdout.strip():
        return "working-tree (vs HEAD)", wt.stdout

    last = subprocess.run(
        ["git", "-C", str(repo), "diff", "HEAD~1..HEAD"],
        capture_output=True, text=True, check=False,
    )
    if last.returncode == 0 and last.stdout.strip():
        return "HEAD~1..HEAD", last.stdout
    return "empty", ""


def build_review_prompt(repo: Path, diff_label: str, diff_text: str, checklist_path: Path | None = None) -> str:
    """Assemble a clean, read-only blind-review prompt (static Reviewer rules + checklist first for KV-cache hits)."""
    parts = [
        "你现在是严格只读的独立代码审查者（Reviewer）。严禁修改任何文件，不要替作者写补丁，不轻信作者自查结论。",
        "审查重点：架构是否引入冗余抽象或补丁堆砌、边界与并发竞态、路径软链与权限凭据安全、布局与文案规范、以及是否遗漏自动化回归测试。",
        "输出要求：按“高 / 中 / 低”分级列出缺陷（必须给出精确 file:line、触发场景与最小修复方向）；若无阻塞问题请明确给出通过结论；连续 2 轮仍未清零高/中危问题时直接提示触发熔断。",
    ]

    if checklist_path and checklist_path.is_file():
        parts.append(f"\n## 工程高频坑检查清单\n{checklist_path.read_text(encoding='utf-8', errors='replace')[:6500]}")

    parts.append(f"\n## 目标仓库与 Diff 范围\n- 仓库：{repo}\n- 范围：{diff_label}")

    done_file = repo / "DONE.md"
    if done_file.is_file():
        parts.append(f"\n## DONE.md 验收契约\n{done_file.read_text(encoding='utf-8', errors='replace')[:8000]}")

    truncated = ""
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = diff_text[:MAX_DIFF_CHARS]
        truncated = f"\n\n[提示：Diff 超过 {MAX_DIFF_CHARS} 字符已截断，请优先审查已展示改动]"
    parts.append(f"\n## Git Diff\n```diff\n{diff_text}\n```{truncated}\n")
    return "\n".join(parts)


def build_cli_command(agent: str, model: str | None = None) -> list[str]:
    """Map logical engine id to a native read-only headless CLI invocation."""
    key = agent.lower()
    if key == "claude":
        cmd = [resolve_cli_binary("claude"), "-p"]
        if model:
            cmd.extend(["--model", model])
        return cmd
    if key == "codex":
        cmd = [resolve_cli_binary("codex"), "exec", "--sandbox", "read-only"]
        if model:
            cmd.extend(["-m", model])
        cmd.append("-")
        return cmd
    if key == "antigravity":
        cmd = [resolve_cli_binary("agy"), "-p"]
        if model:
            cmd.extend(["--model", model])
        return cmd
    raise ValueError(f"Unsupported review engine: {agent}")


def pick_reviewer(slot: str, exclude: list[str], explicit_engine: str | None, explicit_model: str | None) -> dict[str, Any] | None:
    """Resolve reviewer engine/model either explicitly or via live quota routing."""
    if explicit_engine:
        return {"agent": explicit_engine.lower(), "model": explicit_model or "", "effort": "medium"}

    wp = WorkspacePaths.from_env()
    config = json.loads(wp.routing_config.read_text(encoding="utf-8"))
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
    parser = argparse.ArgumentParser(description="Host-agnostic cross-CLI read-only git diff blind reviewer")
    parser.add_argument("--repo", default=".", help="Target git repository path (default: current directory)")
    parser.add_argument("--base", default=None, help="Optional git base ref (e.g. main or origin/main)")
    parser.add_argument("--exclude", action="append", default=[], help="Exclude writer engine (claude / codex / antigravity)")
    parser.add_argument("--engine", choices=["claude", "codex", "antigravity"], default=None, help="Explicitly choose reviewer CLI")
    parser.add_argument("--model", default=None, help="Optional explicit model override")
    parser.add_argument("--slot", choices=["T4", "T5"], default="T5", help="Quota routing slot when --engine is omitted")
    parser.add_argument("--print-only", action="store_true", help="Print resolved command and prompt stats without invoking CLI")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    try:
        diff_label, diff_text = collect_git_diff(repo, args.base)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not diff_text.strip():
        print(f"No git diff found in {repo} (nothing to review).", file=sys.stderr)
        return 1

    wp = WorkspacePaths.from_env()
    prompt = build_review_prompt(repo, diff_label, diff_text, checklist_path=wp.checklist_file)

    picked = pick_reviewer(args.slot, args.exclude, args.engine, args.model)
    if not picked:
        print("BLOCKED: 当前无可用异厂评审引擎（三家全红或被排除），请等待额度重置或显式指定 --engine。", file=sys.stderr)
        return 2

    cmd = build_cli_command(picked["agent"], picked.get("model") or None)
    if args.print_only:
        print(f"Reviewer: agent={picked['agent']} model={picked.get('model') or 'default'}")
        print(f"Command:  {' '.join(cmd)}")
        print(f"Diff:     {diff_label} ({len(diff_text)} chars) | Prompt: {len(prompt)} chars")
        return 0

    proc = subprocess.run(cmd, input=prompt, text=True, check=False)
    return proc.returncode
