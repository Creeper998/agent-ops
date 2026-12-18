"""每周盲区证据包采集入口（默认严格只读，0 Token 消耗）。

聚合五大信号源并在过滤用户白名单（`signals-ignore.json`）后判定是否建议人工/深审介入：
1. 工作区基线漂移（非默认分支、worktree 增减、`.local` 未纳管残留、截图与日志暴涨）；
2. 本地 `crontab` 心跳看门狗（日志失联超期、末尾 32 KiB 异常报错、Vixie cron 未转义 `%` 截断）；
3. 协作规范文档断链与定时调度声明漂移；
4. 会话过程摩擦（低缓存命中率、单会话高耗额/超长耗时 Top 3）；
5. 按需手册与 `skills/*/SKILL.md` 真实打开率（识别长期零打开的死规则/废技能）。
"""

import argparse
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import fcntl
from fnmatch import fnmatchcase
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shlex
import stat
import subprocess
import sys
from zoneinfo import ZoneInfo

from agent_ops import queue
from agent_ops.commands import worktrees
from agent_ops.commands.health import PILOT_REPOS, parse_iso_ts
from agent_ops.paths import WorkspacePaths, resolve_cli_binary


from .base import (
    DAY,
    DOC_DEFAULT_DAYS,
    FRICTION,
    MIB,
    STRUCTURAL,
    WINDOW,
    active,
    baseline_diff,
    run_command,
    safe_log_path,
    signal,
    snapshot,
    stamp,
)
from .runtime import (
    friction,
    number,
    regular_text,
    session_stats,
    spec_drift,
    watchdog,
)
from .scan import scan_doc_open_stats

def valid_baseline(data):
    def names(value):
        return isinstance(value, list) and all(isinstance(s, str) for s in value)

    def has_size(row):
        return isinstance(row, dict) and type(row.get('bytes')) is int and row['bytes'] >= 0

    if not isinstance(data, dict) or not stamp(data.get('at')) or not names(data.get('stale_tasks')):
        return False
    repos, local = data.get('repos'), data.get('local')
    return (isinstance(repos, dict) and all(isinstance(row, dict) and
            all(names(row[k]) for k in ('branches', 'worktrees') if k in row) for row in repos.values())
            and isinstance(local, dict) and all(has_size(row) for row in local.values())
            and all(has_size(data.get(k)) for k in ('photo', 'codex', 'claude')))


def read_json(path, missing, validate, events=None):
    try:
        with regular_text(path) as fh:
            data = json.load(fh)
        if validate(data):
            return data
        raise ValueError('结构异常')
    except FileNotFoundError:
        return missing
    except (ValueError, OSError, RecursionError):
        event = signal('signals-state-corrupt', path.name, 'medium', '采集状态文件不可用',
                       '读取或校验失败，本次按空状态处理', '核对文件后显式重建')
        if events is not None:
            events.append(event)
        else:
            print(f'{event["id"]} {event["evidence"]}', file=sys.stderr)
        return missing


def ignored_rows(wp, events=None):
    def valid(rows):
        return isinstance(rows, list) and all(isinstance(r, dict) and
                all(isinstance(r.get(k), str) and r[k].isprintable() and r[k].strip()
                    for k in ('kind', 'key', 'reason')) for r in rows)
    return read_json(wp.signals_ignore_file, [], valid, events)


def gate(events, baseline_at, now):
    reasons = []
    counts = Counter(e['severity'] for e in events)
    structural = sum(e['kind'] in STRUCTURAL and e['severity'] == 'medium' for e in events)
    friction_count = sum(e['kind'] in FRICTION for e in events)
    if counts['high']:
        reasons.append(f'高优先级信号 {counts["high"]} 条')
    if structural:
        reasons.append(f'结构漂移 {structural} 条')
    if friction_count >= 3:
        reasons.append(f'过程摩擦 {friction_count} 条')
    if baseline_at and now-baseline_at >= timedelta(days=14):
        reasons.append('基线已满 14 天')
    return reasons


def collect(wp, *, days=7, doc_days=None, now=None, runner=run_command):
    if days < 1:
        raise ValueError('--days 必须为正整数')
    eff_doc_days = DOC_DEFAULT_DAYS if doc_days is None else doc_days
    if eff_doc_days < 1:
        raise ValueError('doc_days 必须为正整数')
    now = now or datetime.now(timezone.utc)
    now = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    issues = set()
    events = []

    def run(args):
        try:
            return run_command(args, wp=wp) if runner is run_command else runner(args)
        except Exception:  # An unavailable probe must not suppress independent evidence.
            return -1, ''

    current = snapshot(wp, now, run, events, issues)
    baseline = read_json(wp.signals_baseline_file, None, valid_baseline, events)
    at = None
    if baseline is not None:
        at = stamp(baseline['at'])
        events.extend(baseline_diff(baseline, current))
    jobs = watchdog(run, now, events, issues)
    spec_drift(wp, jobs, run, events, issues, now=now)
    top = friction(wp, now, days, events, issues, baseline_at=at)
    doc_stats = scan_doc_open_stats(wp, now, window_days=eff_doc_days, events=events)
    ignore = {(r['kind'].lower(), r['key']): r['reason'] for r in ignored_rows(wp, events)}
    kept, ignored = [], []
    order = {'high': 0, 'medium': 1, 'low': 2}
    for event in sorted({(e['kind'], e['key']): e for e in events}.values(),
                        key=lambda e: (order[e['severity']], e['id'])):
        pair = event['kind'].lower(), event['key']
        if pair in ignore:
            ignored.append(dict(id=event['id'], reason=ignore[pair]))
        else:
            kept.append(event)
    reasons = gate(kept, at, now)
    return dict(snapshot=current, baseline_at=at.isoformat() if at else None, days=days,
                cron=jobs, top=top, doc_open_stats=doc_stats, signals=kept,
                ignored_count=len(ignored), ignored=ignored,
                deep_audit_recommended=bool(reasons), reasons=reasons, unavailable=sorted(issues))


def markdown(report):
    snap = report['snapshot']
    counts = Counter(s['severity'] for s in report['signals'])
    decision = '建议深审，' + '，'.join(report['reasons']) if report['reasons'] else '0 新盲区信号（无需唤醒 LLM 深审）'
    lines = ['# 本地盲区证据包', snap['at'], decision,
             '对比基线 ' + report['baseline_at'] if report['baseline_at'] else '首次采集（无历史基线可对比）',
             f'活跃任务 {snap["task_count"]} 篇，截图 {snap["photo"]["count"]} 张。'
             f'信号 high {counts["high"]} / medium {counts["medium"]} / low {counts["low"]}，'
             f'已忽略 {report["ignored_count"]} 条。']
    details = [f'- 采集受限：{issue}' for issue in report['unavailable']]
    for event in report['signals']:
        if event['severity'] in ('high', 'medium'):
            details.append(f'- [{event["severity"]}] {event["title"]}（{event["key"]}） {event["evidence"]}。{event["suggested_action"]}')
    def display(value):
        return '未知' if value is None else f'{value:.1f}'

    for row in report['top']:
        details.append(f'- 近 {report["days"]} 天 Top：{row["name"]}（{row["cwd"]}），'
                       f'{display(row["duration_min"])} min，额度 {display(row["quota_pct"])}%，'
                       f'缓存 {display(row["cache_pct"])}%')
    for job in report['cron'] or []:
        details.append(f'- 心跳 {job["command"]} {Path(job["log"] or "").name}：{job["status"]}')
    doc_stats = report.get('doc_open_stats')
    if isinstance(doc_stats, dict):
        extra_meta = []
        if doc_stats.get('subagent_files'):
            extra_meta.append(f'子代理日志 {doc_stats["subagent_files"]}')
        if doc_stats.get('unreadable_or_truncated_files'):
            extra_meta.append(f'读取异常 {doc_stats["unreadable_or_truncated_files"]}')
        meta_suffix = f'，{"，".join(extra_meta)}' if extra_meta else ''
        details.append(
            f'## 文档与 Skill 打开率（近 {doc_stats["window_days"]} 天，有效会话 {doc_stats["scanned_sessions"]}{meta_suffix}）'
        )
        auto_roots = [f'{r["path"]}({r["bytes"]}B)' for r in doc_stats.get('auto_injected_roots', []) if r.get('exists')]
        details.append(f'- 自动注入根规则：{"、".join(auto_roots) if auto_roots else "无"}')
        doc_items = [
            f'{name} {info["open_sessions"]} 会话/{info["total_reads"]} 次（{info["open_rate_pct"]:.1f}%）'
            for name, info in doc_stats.get('on_demand_docs', {}).items()
        ]
        if doc_items:
            details.append('- 按需手册：' + '；'.join(doc_items))
        skill_items = [
            f'{name} {info["open_sessions"]} 会话/{info["total_reads"]} 次'
            for name, info in doc_stats.get('skills', {}).items()
        ]
        if skill_items:
            details.append('- 按需 Skill：' + '；'.join(skill_items))
    details.extend(f'- {e["title"]}（{e["key"]}） {e["evidence"]}' for e in report['signals'] if e['severity'] == 'low')
    details.extend(f'- 已忽略 {r["id"]}：{r["reason"]}' for r in report['ignored'])
    used = len(('\n'.join(lines)+'\n').encode())
    skipped = 0
    # Byte-level tokenizers cannot produce more tokens than input bytes.
    for detail in details:
        detail = ' '.join(detail.split())
        length = len(detail.encode()) + 1
        if used + length > 2930:
            skipped += 1
        else:
            lines.append(detail)
            used += length
    if skipped:
        lines.append(f'省略 {skipped} 条明细，完整证据见 JSON。')
    return '\n'.join(lines)+'\n'


@contextmanager
def write_lock(wp):
    wp.local_dir.mkdir(parents=True, exist_ok=True)
    if wp.local_dir.is_symlink():
        raise OSError('.local 目录为软链接')
    fd = os.open(wp.signals_lock_file, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'a') as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def single_line(raw):
    if not raw.strip() or not raw.isprintable():
        raise argparse.ArgumentTypeError('参数必须为非空单行文本')
    return raw.strip()


def main(argv=None, paths=None, runner=run_command):
    parser = argparse.ArgumentParser(prog='agent-ops signals')
    parser.add_argument('--days', type=int, default=None)
    parser.add_argument('--json', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--write', action='store_true')
    mode.add_argument('--no-write', action='store_true')
    parser.add_argument('--save-baseline', action='store_true')
    sub = parser.add_subparsers(dest='action')
    for name in ('ignore', 'unignore'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--kind', required=True, type=single_line)
        cmd.add_argument('--key', required=True, type=single_line)
        if name == 'ignore':
            cmd.add_argument('--reason', required=True, type=single_line)
    sub.add_parser('list-ignored')
    args = parser.parse_args(argv)
    eff_days = 7 if args.days is None else args.days
    eff_doc_days = DOC_DEFAULT_DAYS if args.days is None else args.days
    if eff_days < 1 or args.no_write and args.save_baseline:
        parser.error('--days 必须 >= 1，--no-write 与 --save-baseline 互斥')
    if args.action and (args.save_baseline or args.write or args.no_write):
        parser.error('白名单子命令不接受采集写入参数')
    try:
        wp = paths or WorkspacePaths.from_env()
        if args.action == 'list-ignored':
            print(dump(ignored_rows(wp)), end='')
            return 0
        if args.action:
            kind = args.kind.lower()
            with write_lock(wp):
                rows = [r for r in ignored_rows(wp) if (r['kind'].lower(), r['key']) != (kind, args.key)]
                if args.action == 'ignore':
                    rows.append(dict(kind=kind, key=args.key, reason=args.reason))
                queue._atomic_write_text(wp.signals_ignore_file, dump(rows))
            return 0
        with write_lock(wp) if args.write or args.save_baseline else nullcontext():
            report = collect(wp, days=eff_days, doc_days=eff_doc_days, runner=runner)
            body = markdown(report)
            if args.write:
                queue._atomic_write_text(wp.signals_bundle_file, body)
                queue._atomic_write_text(wp.signals_bundle_json_file, dump(report))
            if args.save_baseline:
                queue._atomic_write_text(wp.signals_baseline_file, dump(report['snapshot']))
        print(dump(report) if args.json else body, end='')
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(f'signals 采集失败：{exc}', file=sys.stderr)
        return 1
