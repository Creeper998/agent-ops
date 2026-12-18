#!/usr/bin/env python3
"""三引擎实时额度只读探测与 7 组合动态任务路由入口。

设计边界与安全铁律：
- 常规探测与选路全程只读、0 Token 消耗，绝不读取 OAuth Token、私钥或任何凭据原文；
- Antigravity 仅读取 Gemini 池额度（多账号优先取绿区推荐号，禁用内置 Claude/GPT 池防串额）；
- Codex 只读 `~/.codex/sessions` 最新落盘 `rate_limits` 元数据；
- Claude 只读 `~/.claude/projects` 会话元数据与 `.local/claude-rate-limits.json` 纯数字快照；
  唯一耗少量 Token 的路径为显式调用 `refresh-claude`（在隔离空目录发起单轮无会话持久化的 Haiku 请求刷新百分比）。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import glob
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from agent_ops.paths import WorkspacePaths, resolve_cli_binary


from .base import DEFAULT_CONFIG_PATH, _INITIAL_CONFIG_PATH, _resolve_runtime_path, fmt_ts
from .claude import _default_claude_probe_runner, cmd_record_claude, cmd_refresh_claude, parse_claude_rate_limit_events
from .engines import (
    _orca_rate_limits,
    apply_local_cooldowns,
    apply_simulation,
    load_claude_rate_limits,
    load_local_cooldowns,
    probe_antigravity,
    probe_claude,
    probe_codex,
)
from .routing import effective_score, pick_task, resolve_routing

def print_human(probes: dict[str, dict[str, Any]], routing: dict[str, Any], now_ts: float) -> None:
    now_str = fmt_ts(now_ts)
    print(f"=== 三引擎额度与路由体检 ({now_str}) ===")
    print()
    print(f"{'引擎':<14} {'状态':<8} {'剩余额度':<12} {'重置时间':<34} {'说明'}")
    print("-" * 105)
    for eng in ("antigravity", "claude", "codex"):
        p = probes[eng]
        if p["remaining_percent"] is not None:
            rem_str = f"{p['remaining_percent']:.1f}%"
        elif p["status"] == "RED":
            rem_str = "不可用"
        else:
            rem_str = "未计%(可用)"
        rst = p.get("resets_display") or "-"
        print(f"{eng:<14} {p['status']:<8} {rem_str:<12} {rst:<34} {p.get('note', '')}")
    ag_accounts = probes["antigravity"].get("accounts") or []
    if len(ag_accounts) >= 2:
        rec_id = probes["antigravity"].get("recommended_account_id")
        print("  Antigravity 多账号明细 (Gemini 池):")
        for acct in ag_accounts:
            tags: list[str] = []
            if acct.get("active"):
                tags.append("active")
            if rec_id and acct.get("account_id") == rec_id:
                tags.append("推荐")
            tag_str = f" [{'/'.join(tags)}]" if tags else ""
            if acct.get("remaining_percent") is not None:
                wins = acct.get("windows") or {}
                parts: list[str] = []
                if "five_hour" in wins:
                    parts.append(f"5h: {wins['five_hour']['remaining_percent']:.0f}%")
                if "weekly" in wins:
                    parts.append(f"周: {wins['weekly']['remaining_percent']:.0f}%")
                win_str = f" ({', '.join(parts)})" if parts else ""
                print(
                    f"    - {acct['email']:<28} {acct['status']:<7} "
                    f"剩 {acct['remaining_percent']:>5.1f}%{win_str}{tag_str}"
                )
            else:
                print(f"    - {acct['email']:<28} {acct['status']:<7} {acct.get('note', '未知')}{tag_str}")
    if probes["antigravity"].get("info_other_pools", {}).get("claude_and_gpt"):
        cg = probes["antigravity"]["info_other_pools"]["claude_and_gpt"]
        wk = cg.get("weekly", {}).get("remaining_percent")
        if wk is not None:
            print(f"  (参考：Antigravity 内置 Claude/GPT 池周剩 {wk:.1f}%，已按规则禁用不参与路由)")

    print()
    print(f"当前命中组合: {routing['combination_label']} [{routing['topology']}]")
    for w in routing.get("warnings", []):
        print(f"  [提示] {w}")

    if routing["assignments"]:
        print()
        print(f"{'任务':<10} {'引擎':<13} {'模型 ID':<22} {'强度':<8} {'状态':<10} {'说明'}")
        print("-" * 105)
        for key in ("T1-high", "T1-medium", "T2", "T3", "T4", "T5", "T6", "T7"):
            a = routing["assignments"][key]
            st = "FROZEN" if a["blocked"] else a["engine_status"]
            extra = a.get("note") or a["description"]
            print(f"{key:<10} {a['agent']:<13} {a['model']:<22} {a['effort']:<8} {st:<10} {extra}")


def cmd_select_antigravity(
    argv: list[str],
    now_ts: float | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-ops quota select-antigravity",
        description=(
            "Sticky Antigravity (Gemini) account selector: keeps the active account while it is GREEN "
            "to preserve session/context continuity, and switches only when it degrades below GREEN "
            "(or when --force-highest is passed)."
        ),
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to agent-routing.json")
    parser.add_argument(
        "--force-highest",
        action="store_true",
        help="Switch to the highest-remaining account even if the active account is still GREEN",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report decision without switching")
    parser.add_argument("--json", action="store_true", help="Emit JSON result")
    args = parser.parse_args(argv)

    config_path = _resolve_runtime_path(
        args.config,
        DEFAULT_CONFIG_PATH,
        _INITIAL_CONFIG_PATH,
        "routing_config",
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    green_min = float(config["thresholds"]["green_min_percent"])
    yellow_min = float(config["thresholds"]["yellow_min_percent"])
    now = float(now_ts) if now_ts is not None else datetime.now(timezone.utc).timestamp()

    probe = probe_antigravity(now, green_min, yellow_min)
    rec_id = probe.get("recommended_account_id")
    rec_email = probe.get("recommended_account")
    active_id = probe.get("active_account_id")
    active_email = probe.get("active_account")
    accounts = probe.get("accounts", [])
    active_rec = next((a for a in accounts if active_id and a.get("account_id") == active_id), None)

    if not rec_id or not rec_email:
        out = {
            "ok": False,
            "switched": False,
            "error": "No Orca-managed Antigravity accounts with readable Gemini quota found",
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {out['error']}", file=sys.stderr)
        return 1

    already_active = bool(active_id and rec_id == active_id)
    sticky_healthy = bool(
        not args.force_highest
        and not already_active
        and active_rec is not None
        and active_rec.get("status") == "GREEN"
    )
    if already_active or sticky_healthy or args.dry_run:
        keep_rec = active_rec if sticky_healthy and active_rec else None
        out = {
            "ok": True,
            "switched": False,
            "sticky_kept": sticky_healthy,
            "reason": (
                "already_optimal"
                if already_active
                else ("active_account_healthy" if sticky_healthy else "dry_run")
            ),
            "dry_run": bool(args.dry_run),
            "from_account": active_email,
            "to_account": keep_rec["email"] if keep_rec else rec_email,
            "account_id": keep_rec["account_id"] if keep_rec else rec_id,
            "remaining_percent": keep_rec["remaining_percent"] if keep_rec else probe.get("remaining_percent"),
            "status": keep_rec["status"] if keep_rec else probe.get("status"),
            "accounts": accounts,
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif already_active:
            print(
                f"当前已是最优 Antigravity 账号: {rec_email} "
                f"({probe.get('status')}, 剩 {probe.get('remaining_percent'):.1f}%)，无需切换"
            )
        elif sticky_healthy and keep_rec:
            print(
                f"粘性保持当前账号 {keep_rec['email']} (GREEN, 剩 {keep_rec['remaining_percent']:.1f}%)，"
                f"不因小幅差值切到 {rec_email} (剩 {probe.get('remaining_percent'):.1f}%)，避免打断上下文"
            )
        else:
            print(
                f"[dry-run] 当前账号已低于 GREEN，建议从 {active_email or '未选'} 切换到 {rec_email} "
                f"({probe.get('status')}, 剩 {probe.get('remaining_percent'):.1f}%)"
            )
        return 0

    try:
        proc = subprocess.run(
            [resolve_cli_binary("orca"), "account", "select", "--agent", "antigravity", "--account", rec_id],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception as exc:
        out = {"ok": False, "switched": False, "error": f"orca account select failed: {exc}"}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {out['error']}", file=sys.stderr)
        return 1

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip() or f"exit={proc.returncode}"
        out = {"ok": False, "switched": False, "error": f"orca account select failed: {err}"}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {out['error']}", file=sys.stderr)
        return 1

    out = {
        "ok": True,
        "switched": True,
        "from_account": active_email,
        "to_account": rec_email,
        "account_id": rec_id,
        "remaining_percent": probe.get("remaining_percent"),
        "status": probe.get("status"),
        "accounts": probe.get("accounts", []),
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            f"已切换 Antigravity 账号: {active_email or '未选'} -> {rec_email} "
            f"({probe.get('status')}, 剩 {probe.get('remaining_percent'):.1f}%)"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    argv_list = list(sys.argv[1:] if argv is None else argv)
    if argv_list and argv_list[0] == "record-claude":
        return cmd_record_claude(argv_list[1:])
    if argv_list and argv_list[0] == "refresh-claude":
        return cmd_refresh_claude(argv_list[1:])
    if argv_list and argv_list[0] == "select-antigravity":
        return cmd_select_antigravity(argv_list[1:])

    parser = argparse.ArgumentParser(
        description="Read-only Orca multi-engine quota probe & router (subcommands: record-claude, refresh-claude, select-antigravity)"
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to agent-routing.json")
    parser.add_argument("--json", action="store_true", help="Emit full JSON report")
    parser.add_argument("--human", action="store_true", help="Emit human-readable table (default)")
    parser.add_argument(
        "--pick",
        choices=["T1-high", "T1-medium", "T2", "T3", "T4", "T5", "T6", "T7"],
        help="Pick exact agent/model/effort for one task level",
    )
    parser.add_argument("--exclude", action="append", default=[], help="Exclude an engine (e.g. coder engine for review)")
    parser.add_argument("--format", choices=["flags", "kv", "json"], default="flags", help="Output format for --pick")
    parser.add_argument(
        "--require-any-green",
        action="store_true",
        help="Precheck mode: exit 0 if at least one engine is GREEN, else exit 1",
    )
    parser.add_argument(
        "--require-coding-ready",
        action="store_true",
        help="Precheck mode: exit 0 if coding is not frozen and topology != 0-alive, else exit 1",
    )
    parser.add_argument(
        "--simulate-state",
        default="",
        help="Testing only: override states, e.g. claude=RED,codex=89,antigravity=49",
    )
    args = parser.parse_args(argv_list)

    config_path = _resolve_runtime_path(
        args.config,
        DEFAULT_CONFIG_PATH,
        _INITIAL_CONFIG_PATH,
        "routing_config",
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    green_min = float(config["thresholds"]["green_min_percent"])
    yellow_min = float(config["thresholds"]["yellow_min_percent"])
    now_ts = datetime.now(timezone.utc).timestamp()

    if args.simulate_state:
        probes = {
            "antigravity": {"engine": "antigravity", "pool": "gemini", "remaining_percent": 50.0, "status": "GREEN", "resets_at": None, "resets_display": None, "note": ""},
            "claude": {"engine": "claude", "pool": "claude_code", "remaining_percent": 50.0, "status": "GREEN", "resets_at": None, "resets_display": None, "note": ""},
            "codex": {"engine": "codex", "pool": "codex_pro", "remaining_percent": 50.0, "status": "GREEN", "resets_at": None, "resets_display": None, "note": ""},
        }
        apply_simulation(probes, args.simulate_state, green_min, yellow_min)
    else:
        probes = {
            "antigravity": probe_antigravity(now_ts, green_min, yellow_min),
            "claude": probe_claude(now_ts, green_min, yellow_min),
            "codex": probe_codex(now_ts, green_min, yellow_min),
        }
        apply_local_cooldowns(probes, load_local_cooldowns(now_ts))

    routing = resolve_routing(config, probes)

    if args.require_any_green:
        ok = len(routing["green_engines"]) > 0
        if args.json:
            print(json.dumps({"ok": ok, "green_engines": routing["green_engines"], "topology": routing["topology"]}, ensure_ascii=False))
        return 0 if ok else 1

    if args.require_coding_ready:
        ok = routing["topology"] != "0-alive" and not routing["constraints"]["coding_frozen"]
        if args.json:
            print(json.dumps({"ok": ok, "topology": routing["topology"], "coding_frozen": routing["constraints"]["coding_frozen"]}, ensure_ascii=False))
        return 0 if ok else 1

    if args.pick:
        picked = pick_task(config, probes, routing, args.pick, set(e.lower() for e in args.exclude))
        if not picked:
            if args.format == "json":
                print(json.dumps({"ok": False, "task": args.pick, "topology": routing["topology"]}, ensure_ascii=False))
            else:
                print(f"BLOCKED task={args.pick} topology={routing['topology']}", file=sys.stderr)
            return 2
        if picked["agent"] == "antigravity" and probes["antigravity"].get("recommended_account"):
            picked = dict(picked)
            picked["account"] = probes["antigravity"]["recommended_account"]
            picked["account_id"] = probes["antigravity"].get("recommended_account_id")
        if args.format == "json":
            print(json.dumps({"ok": True, "topology": routing["topology"], **picked}, ensure_ascii=False))
        elif args.format == "kv":
            acct_kv = f" account={picked['account']}" if picked.get("account") else ""
            print(f"agent={picked['agent']} model={picked['model']} effort={picked['effort']} status={picked['engine_status']}{acct_kv}")
        else:
            print(f"--agent {picked['agent']} --model {picked['model']} --effort {picked['effort']}")
        return 0

    if args.json:
        print(
            json.dumps(
                {
                    "checked_at_utc": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(),
                    "probes": probes,
                    "routing": routing,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print_human(probes, routing, now_ts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
