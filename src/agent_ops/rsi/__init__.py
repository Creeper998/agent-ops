"""有护栏自主进化（Bounded RSI）入口：交付遥测记录、7 天趋势分析与 L1 清单自动消费。

核心闭环与防失控护栏：
1. 严格区分工程代码交付（`kind=code` 且非文档仓）与流程运维记录（`kind=ops`），避免运维打卡稀释 CI 一次通过率；
2. 仅当同类高频缺陷标签在统计窗口内重复出现达到阈值（默认 `>= 2` 次）才生成成熟 `[L1]` 提案；
3. `apply-l1` 仅自动消费 `[L1]` 条目并受 `review-checklist.md` 硬预算（`<= 30` 条 / `<= 6 KiB`）约束；
   任何命中 `[L2]`（涉及 `AGENTS.md` 放权、后端/数据库/线上写权限或人工审批边界）的提案一律强制跳过停 Gate。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from agent_ops import delivery
from agent_ops.delivery import defects
from agent_ops.commands.health import (
    CHECKLIST_ITEM_RE,
    MAX_ACTIVE_RECORDS,
    MAX_CHECKLIST_BYTES,
    MAX_CHECKLIST_ITEMS,
    RETENTION_DAYS,
    audit_file_budgets,
    extract_checklist_items,
    find_active_graduated_gate_hits,
    parse_iso_ts,
)
from agent_ops.paths import WorkspacePaths

from .core import (
    NON_CODE_REPOS,
    OPS_PRIORITY_TAGS,
    OPS_SECTION,
    RELEASE_SECTION,
    TAG_ACTIONS,
    TAG_SECTION_MAP,
    _normalized_tags,
    _single_line,
    _write_text_atomic,
    utc_now_iso,
)
from .metrics import (
    _prune_metrics,
    _recover_pending_prune_locked,
    active_metrics,
    consistent_metrics_snapshot,
    is_engineering_run,
    metric_rows,
    metrics_lock,
    prune_metrics,
    replay_archive,
    write_archive,
)
from .checklist import _classify_markdown_proposal_line, _publish_proposals, apply_l1_proposals, hit_checklist_items

def _parse_codex_file_fast(p: Path) -> tuple[str, dict[str, float | int]]:
    """Fast head+tail reader: reads forward until session_meta + first rate_limits, then tail 256 KiB."""
    size = p.stat().st_size
    cwd = ""
    first_ts = None
    first_pct = None
    with p.open("rb") as fh:
        for raw_line in fh:
            if not (b"session_meta" in raw_line or b"rate_limits" in raw_line or first_ts is None):
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError:
                continue
            ts = obj.get("timestamp")
            if ts and not first_ts:
                first_ts = ts
            t = obj.get("type")
            pl = obj.get("payload") or {}
            if t == "session_meta" and not cwd:
                cwd = str(pl.get("cwd") or "")
            elif t == "event_msg" and pl.get("type") == "token_count" and first_pct is None:
                rl = (pl.get("rate_limits") or {}).get("primary") or {}
                pct = rl.get("used_percent")
                if isinstance(pct, (int, float)):
                    first_pct = float(pct)
            if cwd and first_ts and first_pct is not None:
                break

        tail_start = max(0, size - 262144)
        fh.seek(tail_start)
        tail_text = fh.read().decode("utf-8", errors="ignore")

    last_usage = None
    last_pct = None
    last_ts = first_ts
    for line in tail_text.split("\n"):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = obj.get("timestamp")
        if ts:
            last_ts = ts
        pl = obj.get("payload") or {}
        if obj.get("type") == "event_msg" and pl.get("type") == "token_count":
            tu = (pl.get("info") or {}).get("total_token_usage")
            if tu:
                last_usage = tu
            rl = (pl.get("rate_limits") or {}).get("primary") or {}
            pct = rl.get("used_percent")
            if isinstance(pct, (int, float)):
                if first_pct is None:
                    first_pct = float(pct)
                last_pct = float(pct)

    if not last_usage:
        return cwd, {}
    inp = int(last_usage.get("input_tokens", 0))
    cached = int(last_usage.get("cached_input_tokens", 0))
    out = int(last_usage.get("output_tokens", 0))
    reasoning = int(last_usage.get("reasoning_output_tokens", 0))
    cache_hit = round((cached / inp * 100.0), 1) if inp > 0 else 0.0
    stats: dict[str, float | int] = {
        "codex_input_tokens": inp,
        "codex_cached_tokens": cached,
        "codex_uncached_tokens": max(0, inp - cached),
        "codex_output_tokens": out,
        "codex_reasoning_tokens": reasoning,
        "codex_cache_hit_pct": cache_hit,
    }
    if first_pct is not None and last_pct is not None:
        stats["codex_quota_delta_pct"] = round(max(0.0, last_pct - first_pct), 2)
    if first_ts and last_ts:
        dt1 = parse_iso_ts(first_ts)
        dt2 = parse_iso_ts(last_ts)
        if dt1 and dt2:
            stats["coder_duration_min"] = round((dt2 - dt1).total_seconds() / 60.0, 1)
    return cwd, stats


def parse_codex_session(path_str: str, paths: WorkspacePaths | None = None) -> dict[str, float | int]:
    wp = paths or WorkspacePaths.from_env()
    p = Path(path_str)
    if not p.exists():
        matches = list(wp.codex_sessions_dir.rglob(path_str)) if wp.codex_sessions_dir.exists() else []
        if not matches:
            return {}
        p = matches[0]
    _, stats = _parse_codex_file_fast(p)
    return stats


def collect_recent_codex_sessions(
    since_min: float = 90.0,
    cwd_filter: str = "",
    paths: WorkspacePaths | None = None,
    now_ts: float | None = None,
) -> dict[str, float | int]:
    """Auto-aggregate Codex sessions modified within `since_min` matching `cwd_filter`."""
    wp = paths or WorkspacePaths.from_env()
    if not wp.codex_sessions_dir.exists():
        return {}
    now_val = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    cutoff = now_val - since_min * 60.0
    kw = cwd_filter.strip().lower()

    matched: list[dict[str, float | int]] = []
    for p in wp.codex_sessions_dir.rglob("*.jsonl"):
        try:
            if p.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        cwd, st = _parse_codex_file_fast(p)
        if not st:
            continue
        if kw and kw not in cwd.lower():
            continue
        matched.append(st)

    if not matched:
        return {}
    tot_in = sum(int(s.get("codex_input_tokens", 0)) for s in matched)
    tot_cached = sum(int(s.get("codex_cached_tokens", 0)) for s in matched)
    tot_out = sum(int(s.get("codex_output_tokens", 0)) for s in matched)
    tot_reas = sum(int(s.get("codex_reasoning_tokens", 0)) for s in matched)
    tot_quota = round(sum(float(s.get("codex_quota_delta_pct", 0.0) or 0) for s in matched), 2)
    tot_dur = round(sum(float(s.get("coder_duration_min", 0.0)) for s in matched), 1)
    return {
        "codex_sessions_matched": len(matched),
        "codex_input_tokens": tot_in,
        "codex_cached_tokens": tot_cached,
        "codex_uncached_tokens": max(0, tot_in - tot_cached),
        "codex_output_tokens": tot_out,
        "codex_reasoning_tokens": tot_reas,
        "codex_cache_hit_pct": round((tot_cached / tot_in * 100.0), 1) if tot_in > 0 else 0.0,
        "codex_quota_delta_pct": tot_quota,
        "coder_duration_min": tot_dur,
    }


def evaluate_record_reflex(
    entry: dict,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Instant post-record L1 reflex triggers (0 LLM tokens when healthy)."""
    wp = paths or WorkspacePaths.from_env()
    now_dt = now or datetime.now(timezone.utc)
    triggers: list[str] = []

    ops = entry.get("kind") == "ops"
    entry_tags = _normalized_tags(entry.get("tags") or [])
    if not ops:
        if int(entry.get("blind_high", 0) or 0) >= 1:
            tags = ", ".join(entry_tags) or "未打标"
            triggers.append(
                f"[L1-NOW] 本轮拦截高危缺陷 {entry['blind_high']} 个（标签：{tags}）：立即将防坑规则沉淀 1 条至 config/review-checklist.md（上限 1 条，不派额外子 Agent）。"
            )
        if entry.get("ci_first_pass") is False:
            triggers.append(
                "[L1-NOW] CI 首轮未过：核对是否漏跑局部 tsc/门禁，补齐对应推前自检项。"
            )
        codex_pct = float(entry.get("codex_quota_delta_pct", 0.0) or 0)
        dur = float(entry.get("duration_min") or entry.get("coder_duration_min") or 0.0)
        if codex_pct > 4.0 or dur > 35.0:
            triggers.append(
                f"[L1-NOW] 本轮成本偏高（Codex ~{codex_pct:.1f}% / 耗时 ~{dur:.0f}m）：检查是否对零业务逻辑小单过度走重型 worktree/独立盲审，可收归轻量快道。"
            )
        cache_hit = entry.get("codex_cache_hit_pct")
        if isinstance(cache_hit, (int, float)) and int(entry.get("codex_input_tokens", 0)) > 0 and cache_hit < 85.0:
            triggers.append(
                f"[L1-NOW] Codex 缓存命中率偏低（{cache_hit:.1f}% < 85%）：核查是否中途切换模型或规格书过长。"
            )

    if wp.metrics_file.exists() and entry_tags:
        cutoff = now_dt - timedelta(days=7)
        counts: Counter[str] = Counter()
        for ln in wp.metrics_file.read_text(encoding="utf-8").split("\n"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            dt = parse_iso_ts(str(rec.get("ts", "")))
            if dt is None or not cutoff <= dt <= now_dt:
                continue
            if rec.get("kind", "code") != entry.get("kind", "code"):
                continue
            had_issue = (
                int(rec.get("blind_high", 0) or 0) + int(rec.get("blind_med", 0) or 0) + int(rec.get("blind_low", 0) or 0) > 0
                or rec.get("ci_first_pass") is False
            )
            if ops or had_issue:
                for t in _normalized_tags(rec.get("tags") or []):
                    counts[t] += 1
        repeated = [t for t in entry_tags if counts[t] >= 2]
        if repeated and ops:
            triggers.append(f"[L1-NOW] 流程与运维标签 7 天重复出现 >=2 次（{', '.join(repeated)}），请核查对应流程提案。")
        elif repeated:
            triggers.append(
                f"[L1-NOW] 根因标签 7 天重复出现 >=2 次（{', '.join(repeated)}）：优先升级为 ESLint/Vitest 硬门禁并淘汰对应文字条。"
            )
    return triggers



def record_metric(args: argparse.Namespace, paths: WorkspacePaths | None = None) -> dict | None:
    wp = paths or WorkspacePaths.from_env()
    # Window/cwd selection is historical, unbound telemetry. Never charge it to this task.
    window_only = getattr(args, "auto_sessions", False) or bool(getattr(args, "cwd_filter", ""))
    force = bool(getattr(args, "force", False))
    explicit_facts = any(v is not None for v in (args.blind_high,args.blind_med,args.blind_low,
        args.duration_min,args.rework_rounds,args.codex_quota_delta_pct,args.agy_quota_delta_pct))
    if getattr(args, "auto_sessions", False) and args.kind == "code":
        if args.ci_first_pass == args.deployed_pre == "na" and not explicit_facts:
            return None
    tags = _normalized_tags((args.tags or "").split(","))
    if args.kind == "ops":
        if not tags and not _single_line(args.note or ""):
            return None
    elif not force:
        if args.kind != "code" or args.repo in NON_CODE_REPOS:
            return None
        has_eng_signal = (
            args.ci_first_pass != "na"
            or args.deployed_pre != "na"
            or args.codex_quota_delta_pct is not None
            or (getattr(args,"auto_sessions",False) and explicit_facts)
            or sum(v or 0 for v in (args.blind_high,args.blind_med,args.blind_low)) > 0
        )
        if not has_eng_signal:
            return None

    wp.local_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "attribution": "unbound-window" if window_only else "legacy-unverified",
        "ts": args.ts or utc_now_iso(),
        "task": _single_line(args.task),
        "repo": _single_line(args.repo),
        "kind": args.kind,
        "coder": args.coder,
        "reviewer": args.reviewer,
        "duration_min": args.duration_min,
        "blind_high": args.blind_high,
        "blind_med": args.blind_med,
        "blind_low": args.blind_low,
        "ci_first_pass": None if args.ci_first_pass == "na" else (args.ci_first_pass == "true"),
        "rework_rounds": args.rework_rounds,
        "deployed_pre": None if args.deployed_pre == "na" else (args.deployed_pre == "true"),
        "agy_quota_delta_pct": args.agy_quota_delta_pct,
        "codex_quota_delta_pct": args.codex_quota_delta_pct,
        "tags": tags,
        "note": _single_line(args.note or ""),
    }
    with metrics_lock(wp):
        _recover_pending_prune_locked(wp)
        rows, malformed = active_metrics(wp)
        rows.append(entry)
        if malformed:
            rows.append(dict(kind="malformed-count",count=malformed))
        _write_text_atomic(wp.metrics_file,"".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows))
        if len(rows) > MAX_ACTIVE_RECORDS:
            _prune_metrics(wp)
    return entry


def analyze_metrics(days=7, min_repeat=2, paths=None, now=None):
    wp = paths or WorkspacePaths.from_env()
    with metrics_lock(wp):
        return analyze_snapshot(days, min_repeat, wp, now, publish=True, archive=True)


def analyze_snapshot(
    days: int = 7,
    min_repeat: int = 2,
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
    *, publish: bool, archive: bool = False, health_snapshot=None,
) -> str:
    """Analyze atomically published metrics. Publishing callers hold metrics_lock."""
    wp = paths or WorkspacePaths.from_env()
    now_dt = now or datetime.now(timezone.utc)

    kept, archived = _prune_metrics(wp, now=now_dt) if archive else (0, 0)
    cutoff = now_dt - timedelta(days=days)
    records: list[dict] = []
    all_metrics: list[dict] = []
    active, malformed_count, archive_rows = consistent_metrics_snapshot(wp)
    for rec in active:
        all_metrics.append(rec)
        if rec.get("kind") == "usage":
            continue
        dt = parse_iso_ts(str(rec.get("ts", "")))
        if dt is not None and cutoff <= dt <= now_dt:
            records.append(rec)

    total = len(records)
    code_runs = [r for r in records if is_engineering_run(r)]
    ci_runs = [r for r in code_runs if r.get("ci_first_pass") in (True, False)]
    ci_pass = sum(1 for r in ci_runs if r.get("ci_first_pass") is True)
    total_high = sum(int(r.get("blind_high", 0) or 0) for r in code_runs)
    total_med = sum(int(r.get("blind_med", 0) or 0) for r in code_runs)
    total_low = sum(int(r.get("blind_low", 0) or 0) for r in code_runs)
    total_defects = total_high + total_med + total_low
    dur_vals = [float(r["duration_min"]) for r in code_runs if isinstance(r.get("duration_min"), (int, float))]
    avg_dur = (sum(dur_vals) / len(dur_vals)) if dur_vals else 0.0

    codex_runs = [r for r in code_runs if int(r.get("codex_input_tokens", 0)) > 0]
    total_in = sum(int(r.get("codex_input_tokens", 0)) for r in codex_runs)
    total_cached = sum(int(r.get("codex_cached_tokens", 0)) for r in codex_runs)
    total_uncached = sum(int(r.get("codex_uncached_tokens", 0)) for r in codex_runs)
    total_out = sum(int(r.get("codex_output_tokens", 0)) for r in codex_runs)
    weighted_cache_hit = (total_cached / total_in * 100.0) if total_in > 0 else 0.0
    codex_quota_runs = [r for r in code_runs if float(r.get("codex_quota_delta_pct", 0.0) or 0) > 0]
    total_codex_pct = sum(float(r.get("codex_quota_delta_pct", 0.0) or 0) for r in codex_quota_runs)
    agy_quota_runs = [r for r in code_runs if float(r.get("agy_quota_delta_pct", 0.0) or 0) > 0]
    total_agy_pct = sum(float(r.get("agy_quota_delta_pct", 0.0) or 0) for r in agy_quota_runs)

    tag_counts: Counter[str] = Counter()
    for r in code_runs:
        had_issue = (
            int(r.get("blind_high", 0) or 0) + int(r.get("blind_med", 0) or 0) + int(r.get("blind_low", 0) or 0) > 0
            or r.get("ci_first_pass") is False
        )
        for t in _normalized_tags(r.get("tags") or []):
            if had_issue or t in TAG_ACTIONS:
                tag_counts[t] += 1

    recurring = Counter({tag: cnt for tag, cnt in tag_counts.items() if cnt >= min_repeat})
    ci_rate_str = f"`{ci_pass}/{len(ci_runs)}`（`{ci_pass * 100 / len(ci_runs):.0f}%`）" if ci_runs else "暂无工程发布样本"

    def defect_count(field):
        values = [r.get(field) for r in code_runs if r.get(field) is not None]
        if not values:
            return "未知"
        total = sum(values)
        return str(total) if len(values) == len(code_runs) else f"{total}（{len(values)}/{len(code_runs)} 已知）"

    def quota_line(label, field):
        values = [r[field] for r in code_runs if r.get(field) is not None]
        if not values:
            return f"- {label} 累计消耗周额度：未知"
        return f"- {label} 累计消耗周额度：`~{sum(values):.1f}%`（已知 {len(values)}/{len(code_runs)} 轮）"

    complete_blind = bool(code_runs) and all(all(r.get(k) is not None for k in ("blind_high", "blind_med", "blind_low")) for r in code_runs)
    lines = [
        f"# Bounded RSI 质量与消耗自进化简报（近 {days} 天）",
        "",
        f"- 生成时间（UTC）：`{utc_now_iso(now_dt)}`",
        f"- 统计任务数：`{len(code_runs)}` 轮工程交付（总记录 `{total}` 条，含 `{total - len(code_runs)}` 条非工程记录）",
        f"- CI 首轮一次通过率：{ci_rate_str}",
        f"- 跨模型盲审上线前拦截缺陷：高 `{defect_count('blind_high')}` / 中 `{defect_count('blind_med')}` / 低 `{defect_count('blind_low')}`（合计 `{total_defects if complete_blind else '未知'}`）",
        f"- 工程任务平均端到端耗时：`{avg_dur:.1f}` 分钟",
        "",
        "## 消耗与缓存效率量化（仅统计实际工程交付轮）",
        "",
        quota_line("Codex", "codex_quota_delta_pct"),
        quota_line("Antigravity", "agy_quota_delta_pct"),
    ]
    if codex_runs:
        lines.extend([
            f"- Codex Prompt Caching 综合命中率：**`{weighted_cache_hit:.1f}%`**（总输入 `{total_in:,}` / 命中缓存 `{total_cached:,}` / 净新输入 `{total_uncached:,}` / 输出 `{total_out:,}` tokens）",
            f"- 单轮均摊净新输入：`{total_uncached // len(codex_runs):,}` tokens，均摊输出：`{total_out // len(codex_runs):,}` tokens",
        ])
    if complete_blind and total_codex_pct + total_agy_pct > 0:
        lines.append(
            f"- 盲审拦截性价比：每消耗 `1%` 综合周额度，上线前拦截 **`{total_defects / (total_codex_pct + total_agy_pct):.1f}` 个真实缺陷**"
        )

    lines.extend(["", "## 高频缺陷根因标签统计（自动过滤零缺陷文档/只读标签）", ""])
    if tag_counts:
        for tag, cnt in tag_counts.most_common():
            lines.append(f"- `{tag}`：{cnt} 次")
    else:
        lines.append("- 无缺陷根因标签")

    ops = [r for r in records if r.get("kind") == "ops"]
    ops_counts = Counter(tag for r in ops for tag in _normalized_tags(r.get("tags") or []))
    lines.extend(["", "## 流程与运维缺口统计（ops）", "", f"- 流程与运维记录：{len(ops)} 条"])
    for tag, count in ops_counts.most_common():
        lines.append(f"- `{tag}`：{count} 次")
        if count >= min_repeat or tag in OPS_PRIORITY_TAGS:
            recurring[tag] += count

    proposals: list[str] = []
    structured: list[dict[str, Any]] = []

    for tag, cnt in recurring.most_common():
        level, advice = TAG_ACTIONS.get(
            tag,
            ("L1", f"根因 `{tag}` 在近 {days} 天重复出现 {cnt} 次，建议沉淀到 config/review-checklist.md 或前置脚本。"),
        )
        gate = "可自动沉淀进 L1 清单/脚本" if level == "L1" else "L2 红区提案，必须经人工拍板后才能改 AGENTS.md"
        proposals.append(f"- **[{level}] `{tag}`（{cnt} 次）**：{advice}（{gate}）")
        structured.append({
            "level": level,
            "kind": "checklist" if level == "L1" else "gate",
            "tag": tag,
            "hits": cnt,
            "topic": f"`{tag}`（{cnt} 次）",
            "body": advice,
        })

    if codex_runs and weighted_cache_hit < 85.0:
        topic = f"缓存命中率偏低（`{weighted_cache_hit:.1f}%` < `85%`）"
        body = "检查是否在中途切换模型/强度，或压缩 AGENTS.md 与规格书体积。"
        proposals.append(f"- **[L1] {topic}**：{body}（可自动优化）")
        structured.append({"level": "L1", "kind": "scheduling", "tag": "", "hits": 1, "topic": topic, "body": body})

    high_cost_runs = [r for r in code_runs if float(r.get("codex_quota_delta_pct", 0.0) or 0) > 5.0]
    if high_cost_runs:
        names = ", ".join(_single_line(str(r.get("task", ""))) for r in high_cost_runs)
        topic = "单轮额度超阈值（>5%）"
        body = f"任务 `{names}` 单轮耗额偏高，建议拆成小任务或常规开发降档至 `gpt-6.2-sol medium`。"
        proposals.append(f"- **[L1] {topic}**：{body}（可自动优化）")
        structured.append({"level": "L1", "kind": "scheduling", "tag": "", "hits": 1, "topic": topic, "body": body})

    if len(ci_runs) >= 3 and (ci_pass / len(ci_runs)) < 0.8:
        topic = f"CI 首轮通过率偏低（`{ci_pass}/{len(ci_runs)}`）"
        body = "建议在推前对改动模块补一步局部 `tsc` 类型核查，减少 CI 返工等待。"
        proposals.append(f"- **[L1] {topic}**：{body}（可自动优化）")
        structured.append({
            "level": "L1",
            "kind": "checklist",
            "tag": "ts-prepush-miss",
            "hits": len(ci_runs) - ci_pass,
            "topic": topic,
            "body": body,
        })

    health_lines, budget_proposals = health_snapshot or audit_file_budgets(wp, now=now_dt)
    proposals.extend(budget_proposals)
    for bp in budget_proposals:
        parsed = _classify_markdown_proposal_line(bp)
        if parsed is not None:
            structured.append(parsed)

    lines.extend(["", "## 防膨胀与防过时自检（硬预算守卫）", ""])
    lines.extend(health_lines)
    if archived > 0:
        lines.append(f"- 本次自动归档裁剪过期遥测：`{archived}` 条（当前活跃 `{kept}` 条）")

    lines.extend(["", "## 自动提炼改进提案（质量 + 成本 + 体积三维度）", ""])
    if proposals:
        lines.extend(proposals)
    else:
        lines.append(f"- 近 {days} 天无重复缺陷或效率/体积告警，当前质量与消耗均处于健康区间。")

    quality = delivery.summary(wp, all_metrics, now_dt, days, malformed_count, archive_rows=archive_rows)
    lines.extend(delivery.report_lines(quality))
    lines.append("- 交付明细 JSON：" + json.dumps(quality, ensure_ascii=False))
    report = "\n".join(lines) + "\n"
    if publish:
        _publish_proposals(wp, report_md=report, structured=structured, now_dt=now_dt, days=days)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bounded RSI quality and cost telemetry")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="Append one completed run metric")
    metadata = p_rec.add_mutually_exclusive_group()
    metadata.add_argument("--defect-stdin", action="store_true", help="记录结构化缺陷、修复验证或毕业证据")
    metadata.add_argument("--observation-stdin", action="store_true", help="回填已交付版本的观察结果")
    metadata.add_argument("--provider-stdin", action="store_true", help="按已绑定的供应商会话和请求清单读取实际用量")
    metadata.add_argument("--usage-stdin", action="store_true", help="读取已绑定事项的请求元数据 JSON")
    p_rec.add_argument("--task", required=True)
    p_rec.add_argument("--repo", required=True)
    p_rec.add_argument("--kind", choices=["code", "doc", "audit", "ops"], default="code")
    p_rec.add_argument("--coder", default=None)
    p_rec.add_argument("--reviewer", default=None)
    p_rec.add_argument("--duration-min", type=float, default=None)
    p_rec.add_argument("--blind-high", type=int, default=None)
    p_rec.add_argument("--blind-med", type=int, default=None)
    p_rec.add_argument("--blind-low", type=int, default=None)
    p_rec.add_argument("--ci-first-pass", choices=["true", "false", "na"], default="na")
    p_rec.add_argument("--rework-rounds", type=int, default=None)
    p_rec.add_argument("--deployed-pre", choices=["true", "false", "na"], default="na")
    p_rec.add_argument("--codex-session", default="", help="兼容旧会话记录，请求级核算使用 --provider-stdin")
    p_rec.add_argument("--auto-sessions", action="store_true", help="读取本工单已绑定 turn 的请求级回执，缺少调度或计量证据时报告未知")
    p_rec.add_argument("--since-min", type=float, default=90.0, help="Lookback minutes for --auto-sessions (default: 90)")
    p_rec.add_argument("--cwd-filter", default="", help="Case-insensitive cwd substring filter for --auto-sessions (e.g. feat-auth-)")
    p_rec.add_argument("--codex-quota-delta-pct", type=float, default=None)
    p_rec.add_argument("--agy-quota-delta-pct", type=float, default=None)
    p_rec.add_argument("--tags", default="", help="Comma-separated defect root-cause tags only")
    p_rec.add_argument("--note", default="")
    p_rec.add_argument("--ts", default="")
    p_rec.add_argument("--force", action="store_true", help="Force recording even without code/CI/deploy signals")

    p_hit = sub.add_parser("hit", help="Refresh [last:YYYY-MM-DD | hits:N] on matching review-checklist.md items")
    p_hit.add_argument("keyword", help="Case-insensitive keyword matching checklist item(s)")
    p_hit.add_argument("--date", default=None, help="Override date (YYYY-MM-DD, defaults to UTC today)")

    p_ana = sub.add_parser("analyze", help="Analyze recent runs and update .local/rsi-proposals.md")
    p_ana.add_argument("--days", type=int, default=7)
    p_ana.add_argument("--min-repeat", type=int, default=2)

    p_apply = sub.add_parser(
        "apply-l1",
        help="Promote mature [L1] proposals into review-checklist.md (dry-run by default; skips [L2])",
    )
    mode_grp = p_apply.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", help="Preview changes without writing (default)")
    mode_grp.add_argument("--apply", action="store_true", help="Write accepted [L1] items into review-checklist.md")
    p_apply.add_argument("--date", default=None, help="Override date (YYYY-MM-DD, defaults to UTC today)")
    return parser


def main(argv: list[str] | None = None, paths: WorkspacePaths | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "record":
        from agent_ops import queue
        if args.defect_stdin:
            try:
                defects.add_observation(paths or WorkspacePaths.from_env(), args.task, args.repo, delivery.read_input(sys.stdin))
            except (ValueError, OSError) as exc:
                print(f"缺陷记录未入账：{exc}", file=sys.stderr)
                return 2
            return 0
        if args.observation_stdin:
            try:
                delivery.observe(paths or WorkspacePaths.from_env(), args.task, args.repo, delivery.read_input(sys.stdin))
            except (ValueError, OSError) as exc:
                print(f"交付观测未入账：{exc}", file=sys.stderr)
                return 2
            return 0
        if args.usage_stdin or args.provider_stdin:
            try:
                wp = paths or WorkspacePaths.from_env()
                payload = delivery.read_input(sys.stdin)
                n = delivery.store_usage(wp, args.task, args.repo, payload, provider=args.provider_stdin)
            except (ValueError, OSError, queue.QueueError) as exc:
                print(f"请求用量未入账：{exc}", file=sys.stderr)
                return 2
            print(f"已核对 {n} 条请求元数据")
            return 0
        if args.auto_sessions:
            from agent_ops.delivery import execution
            failed = False
            try:
                result = execution.collect_task(paths or WorkspacePaths.from_env(), args.task, args.repo)
            except (ValueError, OSError, queue.QueueError) as exc:
                result = {"requests_seen":None,"coverage_complete":False,"sources":[str(exc)]}
                failed = not isinstance(exc, queue.QueueNotFoundError)
            entry = record_metric(args,paths=paths)
            if entry is not None:
                result["recorded_metric"] = True
                result["reflex"] = evaluate_record_reflex(entry,paths=paths)
            elif "binding_schema" not in result:
                failed = True
            print(json.dumps(result, ensure_ascii=False))
            return 1 if failed else 0
        entry = record_metric(args, paths=paths)
        if entry is None:
            print(
                f"Skipped RSI record (non-engineering or missing code/CI/deploy signal): "
                f"{args.task} (kind={args.kind}, repo={args.repo})"
            )
            return 0
        print(f"Recorded RSI metric: {entry['task']} ({entry['repo']})")
        if entry.get("codex_input_tokens"):
            print(
                f"Telemetry: codex_in={entry['codex_input_tokens']:,} "
                f"cache={entry.get('codex_cache_hit_pct', 0):.1f}% "
                f"quota={entry.get('codex_quota_delta_pct')}"
            )
        triggers = evaluate_record_reflex(entry, paths=paths)
        if triggers:
            print("RSI reflex triggers:")
            for trig in triggers:
                print(f"  - {trig}")
        else:
            print("RSI reflex: OK (0 triggers)")
        return 0
    if args.cmd == "hit":
        try:
            matched = hit_checklist_items(args.keyword, paths=paths, date_str=args.date)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if not matched:
            print(f"No checklist item matched keyword: {args.keyword}")
            return 1
        print(f"Refreshed {len(matched)} checklist item(s):")
        for ln in matched:
            print(f"  {ln}")
        return 0
    if args.cmd == "analyze":
        print(analyze_metrics(days=args.days, min_repeat=args.min_repeat, paths=paths), end="")
        return 0
    if args.cmd == "apply-l1":
        try:
            res = apply_l1_proposals(apply=bool(args.apply), paths=paths, date_str=args.date)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        mode = "APPLY" if not res.dry_run else "DRY-RUN"
        print(
            f"[{mode}] L1 提案消费结果：写入 {len(res.applied)} 条 | 去重跳过 {len(res.skipped_duplicate)} 条 | "
            f"预算拦截 {len(res.skipped_budget)} 条 | 非清单类跳过 {len(res.skipped_non_checklist)} 条 | "
            f"L2 跳过 {len(res.skipped_l2)} 条"
        )
        print(
            f"清单预算校验：{res.item_count_after}/{MAX_CHECKLIST_ITEMS} 条，"
            f"{res.bytes_after:,}/{MAX_CHECKLIST_BYTES:,} 字节"
        )
        for ln in res.applied:
            print(f"  + {ln}")
        for msg in res.skipped_duplicate:
            print(f"  = [去重] {msg}")
        for msg in res.skipped_budget:
            print(f"  ! [超预算拦截] {msg}")
        for msg in res.skipped_non_checklist:
            print(f"  ~ [跳过] {msg}")
        for msg in res.skipped_l2:
            print(f"  # [L2 停 Gate] {msg}")
        return 0
    return 1
