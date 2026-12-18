"""盲区探针共享常量、非跟随软链文件遍历与工作区基线快照差分逻辑。"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from fnmatch import fnmatchcase
from pathlib import Path

from agent_ops import queue
from agent_ops.commands import worktrees
from agent_ops.commands.health import parse_iso_ts
from agent_ops.paths import WorkspacePaths, resolve_cli_binary

MIB = 1024 ** 2
DAY = 86400
IDLE_GAP = 2 * 3600
WINDOW = 256 * 1024
DOC_SCAN_CHUNK = 512 * 1024
DOC_MAX_LINE_BYTES = 2 * MIB
DOC_WINDOW_OVERLAP = 16 * 1024
DOC_DEFAULT_DAYS = 14
MIN_SESSIONS_FOR_ZERO_SKILL = 10
ON_DEMAND_MANUALS = (
    'Agent集群协作规范.md',
    '本地运维手册.md',
    'config/review-checklist.md',
)
AUTO_INJECTED_ROOT_DOCS = ('AGENTS.md', 'CLAUDE.md')
DOC_SCAN_NEEDLES = (
    b'SKILL.md',
    b'review-checklist.md',
    'Agent集群协作规范.md'.encode('utf-8'),
    '本地运维手册.md'.encode('utf-8'),
    b'"Skill"',
)
DOC_TEXT_NEEDLES = (
    'SKILL.md',
    'review-checklist.md',
    'Agent集群协作规范.md',
    '本地运维手册.md',
    '"Skill"',
)
SHELL_READ_VERBS = frozenset({
    'cat', 'head', 'tail', 'awk', 'gawk', 'nl', 'bat', 'batcat',
    'less', 'more', 'grep', 'rg', 'egrep', 'fgrep',
})
SHELL_WRAPPER_VERBS = frozenset({'env', 'command', 'nohup', 'sudo', 'nice', 'time'})
HEREDOC_BODY_RE = re.compile(
    r'<<-?\s*([\'"]?)([A-Za-z_][A-Za-z0-9_]*)\1([^\n]*)\n[\s\S]*?(?:\n[ \t]*\2(?=\s|$)|$)'
)
SKILL_PATH_RE = re.compile(
    r'(?:^|[/\\\s"\'=<(])(?:[A-Za-z0-9._-]+-skills/skills|skills|\.(?:codex|claude|agents)/skills)/([A-Za-z0-9._-]+)/SKILL\.md(?=$|[\s"\':#)|;&<>])'
)
CHECKLIST_PATH_RE = re.compile(
    r'(?:^|[/\\\s"\'=<(])(?:agent-ops/)?config/review-checklist\.md(?=$|[\s"\':#)|;&<>])'
)
SPEC_PATH_RE = re.compile(r'(?:^|[/\\\s"\'=<(])Agent集群协作规范\.md(?=$|[\s"\':#)|;&<>])')
OPS_MANUAL_PATH_RE = re.compile(r'(?:^|[/\\\s"\'=<(])本地运维手册\.md(?=$|[\s"\':#)|;&<>])')
ACTIVE = ('task-queue.jsonl', 'rsi-*.jsonl', 'rsi-proposals.*', 'automation-latest-report.md',
          'signals-*', '*.log', '*.lock', 'backups', 'agent-quota-cooldown.json', 'claude-rate-limits.json',
          'task-queue-notify.json', 'test-evidence')
FRICTION = {'low-cache', 'high-quota', 'long-duration', 'ci-rework', 'ops-gap'}
STRUCTURAL = {'baseline-added', 'baseline-growth', 'local-residue', 'spec-cron-drift',
              'broken-spec-link', 'signals-state-corrupt'}
ERROR = re.compile(r'Traceback \(most recent call last\):|^\s*Error:|\bPermissionError\b|'
                   r'command not found|syntax error|\b(?:failed|errors)=[1-9]\d*\b|^\s*-\s*\[error\]|'
                   r'fetch failed:|signals 采集失败[：:]', re.I | re.M)


def run_command(args, wp=None):
    env = None
    if wp is not None:
        env = {**os.environ, 'AGENT_OPS_WORKSPACE': str(wp.workspace_root), 'HOME': str(wp.home_dir)}
        prefix = [str(d) for d in (wp.home_dir / '.local' / 'bin', wp.home_dir / '.orca' / 'cli' / 'bin') if d.is_dir()]
        if prefix:
            cur_path = env.get('PATH', '')
            env['PATH'] = ':'.join([*prefix, cur_path]) if cur_path else ':'.join(prefix)
    cmd = [resolve_cli_binary(args[0], home_dir=wp.home_dir if wp else None, env=env), *args[1:]] if args else args
    result = subprocess.run(cmd, capture_output=True, timeout=15, check=False,
                            encoding='utf-8', errors='replace', env=env)
    output = result.stdout if result.returncode == 0 else result.stderr
    return result.returncode, output


def stamp(value):
    return parse_iso_ts(value) if isinstance(value, str) else None


def signal(kind, key, severity, title, evidence, action):
    return dict(id=f'{kind}:{key}', kind=kind, key=key, severity=severity, title=title,
                evidence=evidence, suggested_action=action)


def files(root, exclude=()):
    """Yield regular files without entering symlink directories."""
    if root.is_symlink():
        return
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in exclude)
        for name in sorted(names):
            p = Path(directory, name)
            try:
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    yield p, st
            except OSError:
                continue


def totals(root):
    count = size = 0
    for _, st in files(root):
        count += 1
        size += st.st_size
    return {'count': count, 'bytes': size}


def active(name, info=None):
    if name == "test-evidence" and info is not None:
        return info.get("evidence_store") is True
    return any(fnmatchcase(name, pattern) for pattern in ACTIVE)


def snapshot(wp, now, run, events, issues):
    root = wp.workspace_root.resolve()
    repos = {}
    for name in wp.local_repos():
        repo = root / name
        if not (repo / '.git').exists():
            continue
        data = repos[name] = {}
        result = worktrees.scan_worktrees(wp, [name], run=run, now=now.timestamp(), audit_unmanaged=True)
        if all(f.reason != 'inventory-error' for f in result):
            data['worktrees'] = sorted(os.path.relpath(f.path, root) for f in result)
        else:
            issues.add(f'{name} worktree 清单不可用')
        git = ['git', '--no-optional-locks', '-C', str(repo)]
        rc, ref = run(git + ['symbolic-ref', '--short', 'refs/remotes/origin/HEAD'])
        rc_b, branches = run(git + ['for-each-ref', '--format=%(refname:short)', 'refs/heads'])
        if rc_b == 0:
            names = branches.splitlines()
            default = ref.strip().removeprefix('origin/') if rc == 0 else next(
                (b for b in ('main', 'master') if b in names), None)
            data['branches'] = sorted(b for b in names if b != default)
        else:
            issues.add(f'{name} 分支清单不可用')
        rc, status = run(git + ['status', '--porcelain', '-z', '--untracked-files=all'])
        if rc == 0:
            modified = untracked = 0
            entries = iter(status.split('\0'))
            for entry in entries:
                if entry.startswith('??'):
                    untracked += 1
                elif entry:
                    modified += 1
                    if 'R' in entry[:2] or 'C' in entry[:2]:
                        next(entries, None)
            data['dirty'] = dict(modified=modified, untracked=untracked)
            if modified or untracked:
                events.append(signal('dirty-repo', name, 'low', '工作区未清理',
                                     f'已跟踪变动 {modified}，未跟踪 {untracked}', '核对改动归属'))
        else:
            issues.add(f'{name} 工作区状态不可用')

    cutoff = now.timestamp() - 7 * DAY
    local = {}
    entries = []
    try:
        if not stat.S_ISDIR(wp.local_dir.lstat().st_mode):
            raise OSError('非普通目录')
        entries = sorted(wp.local_dir.iterdir())
    except FileNotFoundError:
        pass
    except OSError:
        issues.add('.local 目录不可读')
    for p in entries:
        try:
            st = p.lstat()
        except OSError:
            continue
        size = st.st_size
        latest = st.st_mtime
        if stat.S_ISDIR(st.st_mode):
            size = 0
            for _, child in files(p):
                size += child.st_size
                latest = max(latest, child.st_mtime)
        local[p.name] = {'bytes': size, 'mtime': latest}
        if p.name == "test-evidence" and stat.S_ISDIR(st.st_mode):
            # Inspect the shape of the managed directory; proof contents remain private.
            try:
                with os.scandir(p) as children:
                    local[p.name]["evidence_store"] = all(
                        child.is_file(follow_symlinks=False) and re.fullmatch(r"[0-9a-f]{64}\.xml",child.name)
                        for child in children)
            except OSError:
                local[p.name]["evidence_store"] = False
        if not active(p.name,local[p.name]) and (latest < cutoff or size > 5 * MIB):
            events.append(signal('local-residue', p.name, 'medium', '疑似本地历史残留',
                                 f'{size} B，距更新 {(now.timestamp()-latest)/DAY:.1f} 天', '核对用途与保留期'))
    tasks = [(str(p.relative_to(wp.task_state_dir)), st.st_mtime)
             for p, st in files(wp.task_state_dir, ('归档', '参考')) if p.suffix == '.md']
    stale = sorted(name for name, mtime in tasks if mtime < cutoff)
    for name in stale:
        events.append(signal('stale-task', name, 'low', '任务记录超过 7 天未更新', name, '核实进展或归档'))
    return dict(at=now.isoformat(), repos=repos, local=local, task_count=len(tasks), stale_tasks=stale,
                photo=totals(wp.agent_photo_dir), codex=totals(wp.codex_sessions_dir),
                claude=totals(wp.claude_projects_dir))


def baseline_diff(old, current):
    events = []

    def changed(label, before, after):
        for direction, delta in [('added', set(after)-set(before)), ('removed', set(before)-set(after))]:
            for item in sorted(delta):
                events.append(signal('baseline-' + direction, f'{label}/{item}',
                                     'medium' if direction == 'added' else 'low',
                                     '基线新增' if direction == 'added' else '基线减少',
                                     f'{label} {item}', '核对与上周的变化'))

    for repo in sorted(old['repos'].keys() | current['repos'].keys()):
        for field in ('branches', 'worktrees'):
            before, after = old['repos'].get(repo, {}), current['repos'].get(repo, {})
            if (repo in old['repos'] and field not in before or
                    repo in current['repos'] and field not in after):
                continue
            changed(f'{repo}/{field}', before.get(field, []), after.get(field, []))
    changed('stale-tasks', [], set(current['stale_tasks']) - set(old['stale_tasks']))
    for name, info in current['local'].items():
        if active(name,info):
            continue
        if name not in old['local']:
            changed('.local', [], [name])
        else:
            growth = info['bytes'] - old['local'][name]['bytes']
            if growth >= 5*MIB:
                events.append(signal('baseline-growth', '.local/'+name, 'medium', '本地条目膨胀',
                                     f'增加 {growth} B', '核对增长来源'))
    for name in ('photo', 'codex', 'claude'):
        growth = current[name]['bytes'] - old[name]['bytes']
        if growth >= 50*MIB:
            events.append(signal('baseline-growth', name, 'medium', '截图或会话日志增长',
                                 f'增加 {growth} B', '核对保留期'))
    return events


def safe_log_path(path):
    if not path.is_absolute() or '..' in path.parts:
        return False
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False



