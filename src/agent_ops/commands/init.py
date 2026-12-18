"""工作区首次配置命令（`agent-ops init`）。

自动探测本机已安装引擎 CLI，按“只补缺、绝不覆盖已有文件或软链”原则一键初始化四件套：
`config/agent-routing.json`、`config/review-checklist.md`、静态宪章 `AGENTS.md`（附 `CLAUDE.md` 软链）、
以及 `skills/{agent-ops,architect,builder,reviewer}/SKILL.md` 通用与三角色技能（可选 `--link-global-skills` 软链至全局引擎目录）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

from agent_ops.commands import doctor
from agent_ops.paths import WorkspacePaths

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
TEMPLATE_PATH = CONFIG_DIR / "agent-routing.example.json"
PROMPTS_DIR = CONFIG_DIR / "prompts"
AGENTS_TEMPLATE_PATH = PROMPTS_DIR / "AGENTS.example.md"
CHECKLIST_TEMPLATE_PATH = PROMPTS_DIR / "review-checklist.example.md"
ROLE_SKILLS: tuple[str, ...] = ("agent-ops", "architect", "builder", "reviewer")

ENGINE_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "codex": "codex",
    "gpt": "codex",
}


def load_template() -> dict[str, Any]:
    return json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))


def normalize_engines(names: Sequence[str]) -> list[str]:
    out: list[str] = []
    for name in names:
        key = ENGINE_ALIASES.get(name.strip().lower())
        if key is None:
            raise ValueError(name)
        if key not in out:
            out.append(key)
    return out


def _local_timezone() -> str:
    try:
        tz = Path("/etc/timezone").read_text(encoding="utf-8").strip()
    except OSError:
        tz = ""
    return tz or "UTC"


def _write_config(path: Path, cfg: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _init_workspace_paths(workspace_root: Path | str | None = None) -> WorkspacePaths:
    return WorkspacePaths.from_env(
        workspace_root=workspace_root,
        walk_parents=False,
        include_package_parent=False,
    )


def _exists_or_symlink(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _write_text_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _link_global_role_skills(home: Path) -> list[str]:
    canonical_root = home / ".agents" / "skills"
    linked: list[str] = []
    for role in ROLE_SKILLS:
        src_tpl = PROMPTS_DIR / "skills" / role / "SKILL.md"
        dst_dir = canonical_root / role
        dst_md = dst_dir / "SKILL.md"
        if not _exists_or_symlink(dst_md):
            _write_text_utf8(dst_md, src_tpl.read_text(encoding="utf-8"))
            linked.append(str(dst_md))
    engine_targets = (
        (home / ".claude", home / ".claude" / "skills"),
        (home / ".codex", home / ".codex" / "skills"),
        (home / ".gemini" / "config", home / ".gemini" / "config" / "skills"),
    )
    for parent_marker, skills_root in engine_targets:
        if not parent_marker.is_dir():
            continue
        skills_root.mkdir(parents=True, exist_ok=True)
        for role in ROLE_SKILLS:
            link_path = skills_root / role
            if _exists_or_symlink(link_path):
                continue
            try:
                link_path.symlink_to(canonical_root / role)
                linked.append(f"{link_path} -> {canonical_root / role}")
            except OSError:
                continue
    return linked


def run_init(
    paths: WorkspacePaths | None = None,
    *,
    home_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    exclude: Sequence[str] = (),
    assume_yes: bool = False,
    link_global_skills: bool = False,
) -> int:
    wp = paths or _init_workspace_paths()
    home = Path(home_dir).resolve() if home_dir is not None else wp.home_dir
    eff_env = env if env is not None else os.environ

    try:
        excluded = normalize_engines(exclude)
    except ValueError as exc:
        print(
            f"未知引擎: {exc}（可选: antigravity / gemini / agy, claude, codex, gpt）",
            file=sys.stderr,
        )
        return 2

    report = doctor.collect(wp, home_dir=home, env=eff_env, include_quota=False)
    installed = [e.key for e in report.engines if e.cli.binary]
    enabled = [k for k in installed if k not in excluded]

    print("agent-ops init（首次配置）")
    print("")
    print(f"工作区  {wp.workspace_root}")
    print("检测到引擎")
    for engine in report.engines:
        mark = "✓" if engine.cli.binary else "✗"
        state = doctor.cli_display(engine.cli) if engine.cli.binary else "未安装"
        suffix = ""
        if engine.key in installed and engine.key not in enabled:
            suffix = "  （已按 --exclude 跳过）"
        elif not engine.cli.binary:
            suffix = "  （装好后重跑 init 会自动启用）"
        print(f"  {mark} {engine.label:<12} {state}{suffix}")

    if not enabled:
        print("")
        print("没有可用引擎：先安装 claude / codex / agy 之一，再用 --exclude 控制子集。")
        return 1

    ws_checklist = wp.config_dir / "review-checklist.md"
    ws_agents = wp.root_agents_file
    ws_claude = wp.workspace_root / "CLAUDE.md"
    skill_targets = [
        (role, wp.workspace_root / "skills" / role / "SKILL.md")
        for role in ROLE_SKILLS
    ]

    pending_writes: list[str] = []
    if not _exists_or_symlink(wp.routing_config):
        pending_writes.append(f"{wp.routing_config}（启用 {', '.join(enabled)}）")
    if not _exists_or_symlink(ws_checklist):
        pending_writes.append(f"{ws_checklist}（通用高频坑盲审清单）")
    if not _exists_or_symlink(ws_agents):
        pending_writes.append(f"{ws_agents}（工作区静态宪章，附 CLAUDE.md 软链）")
    missing_skills = [role for role, dst in skill_targets if not _exists_or_symlink(dst)]
    if missing_skills:
        pending_writes.append(f"{wp.workspace_root / 'skills'}（三角色提示词: {', '.join(missing_skills)}）")

    print("")
    if pending_writes:
        print("将写入")
        for item in pending_writes:
            print(f"  + {item}")
        if not assume_yes and sys.stdin.isatty():
            answer = input("确认写入? [Y/n] ").strip().lower()
            if answer not in ("", "y", "yes"):
                print("已取消，未写入任何文件。")
                return 1

    if _exists_or_symlink(wp.routing_config):
        print(f"路由配置  {wp.routing_config}  （已存在，保留不动）")
    else:
        cfg = load_template()
        tz = _local_timezone()
        cfg["updated_at"] = date.today().isoformat()
        cfg["timezone"] = tz
        cfg["active_engines"] = enabled
        cfg["excluded_engines"] = excluded
        cfg.setdefault("automations_defaults", {})["timezone"] = tz
        _write_config(wp.routing_config, cfg)
        print(f"路由配置  {wp.routing_config}  ✓")

    if _exists_or_symlink(ws_checklist):
        print(f"盲审清单  {ws_checklist}  （已存在，保留不动）")
    else:
        _write_text_utf8(ws_checklist, CHECKLIST_TEMPLATE_PATH.read_text(encoding="utf-8"))
        print(f"盲审清单  {ws_checklist}  ✓")

    if _exists_or_symlink(ws_agents):
        print(f"通用宪章  {ws_agents}  （已存在，保留不动）")
    else:
        _write_text_utf8(ws_agents, AGENTS_TEMPLATE_PATH.read_text(encoding="utf-8"))
        if not _exists_or_symlink(ws_claude):
            try:
                ws_claude.symlink_to("AGENTS.md")
            except OSError:
                pass
        print(f"通用宪章  {ws_agents}  ✓")

    for role, dst in skill_targets:
        if not _exists_or_symlink(dst):
            src = PROMPTS_DIR / "skills" / role / "SKILL.md"
            _write_text_utf8(dst, src.read_text(encoding="utf-8"))
    print(f"角色技能  {wp.workspace_root / 'skills'}（architect / builder / reviewer）  ✓")

    if link_global_skills:
        linked = _link_global_role_skills(home)
        if linked:
            print(f"全局技能  已同步 {len(linked)} 项至 ~/.agents/skills 及已安装引擎目录  ✓")
        else:
            print("全局技能  已存在，保留不动  ✓")

    wp.local_dir.mkdir(parents=True, exist_ok=True)
    print(f"本地目录  {wp.local_dir}  ✓")

    print("")
    print("下一步")
    print("  agent-ops doctor    # 复查环境（含登录态与额度）")
    print("  agent-ops brief     # 开局态势卡")
    return 0


def main(argv: list[str] | None = None, paths: WorkspacePaths | None = None) -> int:
    parser = argparse.ArgumentParser(description="First-run setup: detect engines, write minimal config, create .local.")
    parser.add_argument("--yes", action="store_true", help="Non-interactive: write without asking")
    parser.add_argument("--workspace", help="Workspace root (default: $AGENT_OPS_WORKSPACE or current directory)")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="ENGINE",
        help="Skip an engine (repeatable): antigravity/gemini/agy, claude, codex/gpt",
    )
    parser.add_argument(
        "--link-global-skills",
        action="store_true",
        help="Also install architect/builder/reviewer skills into ~/.agents/skills and link to installed engine dirs",
    )
    args = parser.parse_args(argv)

    try:
        wp = paths or _init_workspace_paths(args.workspace)
    except ValueError as exc:
        print(f"无效工作区路径: {exc}", file=sys.stderr)
        return 2
    return run_init(wp, exclude=args.exclude, assume_yes=args.yes, link_global_skills=args.link_global_skills)
