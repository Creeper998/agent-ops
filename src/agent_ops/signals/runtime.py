"""运行时巡检探针：`crontab` 看门狗、规范第 11 节调度对账与会话过程摩擦统计。

安全不变量：
- `cron_commands` 仅用 `shlex` 静态分词提取命令与字面量绝对日志路径，绝不展开 shell 变量或执行命令；
- 日志文件统一通过 `O_NOFOLLOW | O_NONBLOCK` 打开并校验 `S_ISREG`，阻断软链掉包与命名管道（FIFO）挂起。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import shlex
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_ops import queue
from agent_ops.commands.health import parse_iso_ts

from .base import (
    DAY,
    ERROR,
    IDLE_GAP,
    WINDOW,
    files,
    safe_log_path,
    signal,
    stamp,
)

def cron_commands(command, depth=0, inherited_log=None):
    """Tokenize shell syntax, never expand variables or execute the command."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=';&|<>')
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return
    segment = []
    for token in [*tokens, ';']:
        if token not in ('&&', '||', ';', '|', '&'):
            segment.append(token)
            continue
        while segment and re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', segment[0]):
            segment.pop(0)
        log = inherited_log
        for idx, op in enumerate(segment):
            if op not in ('>', '>>', '&>', '&>>') or idx + 1 >= len(segment):
                continue
            if op in ('>', '>>') and idx > 0 and segment[idx - 1] == '2':
                continue
            raw = segment[idx + 1]
            if raw == '/dev/null':
                continue
            if (re.fullmatch(r'/[\w./ +:-]+', raw) and not raw.startswith('//')
                    and safe_log_path(Path(raw))):
                log = raw
            else:
                log = None
        if (len(segment) >= 3 and Path(segment[0]).name in ('sh', 'bash')
                and segment[1] in ('-c', '-lc') and depth < 2):
            yield from cron_commands(segment[2], depth+1, log)
        elif len(segment) >= 2 and Path(segment[0]).name == 'agent-ops':
            yield segment[1], log
        segment = []


def cron_slots(field, maximum):
    values = set()
    for part in field.split(','):
        match = re.fullmatch(r'(\*|\d+(?:-\d+)?)(?:/(\d+))?', part)
        if not match:
            return set()
        bounds, step = match.groups()
        if bounds == '*':
            lo, hi = 0, maximum
        else:
            limits = list(map(int, bounds.split('-')))
            lo, hi = limits[0], limits[-1]
        stride = int(step or 1)
        if stride < 1 or not 0 <= lo <= hi <= maximum:
            return set()
        values.update(range(lo, hi+1, stride))
    return values


def watchdog(run, now, events, issues):
    rc, out = run(['crontab', '-l'])
    if rc and not (rc == 1 and 'no crontab' in out.lower()):
        issues.add('crontab 清单不可用')
        return None
    groups = {}
    syntax_hits = {}
    aliases = {'@daily': '0 0 * * *', '@midnight': '0 0 * * *', '@hourly': '0 * * * *',
               '@weekly': '0 0 * * 0', '@monthly': '0 0 1 * *', '@yearly': '0 0 1 1 *',
               '@annually': '0 0 1 1 *', '@reboot': '@reboot'}
    for lineno, line in enumerate(out.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        first, *rest = line.split(maxsplit=1)
        if first in aliases:
            if not rest:
                continue
            schedule, command = aliases[first], rest[0]
        else:
            fields = line.split(maxsplit=5)
            if len(fields) != 6 or not cron_slots(fields[0], 59) or not cron_slots(fields[1], 23):
                continue
            schedule, command = ' '.join(fields[:5]), fields[5]
        # Cron handles % before the shell interprets quoting or removes backslashes.
        match = re.search(r'(?<!\\)(?:\\\\)*%', command)
        if match:
            canonical = schedule + ' ' + ' '.join(command.split())
            if canonical not in syntax_hits:
                executable = command.split(maxsplit=1)[0]
                label = (Path(executable).name if re.fullmatch(r'[\w./-]+', executable) else '') or 'shell 命令'
                syntax_hits[canonical] = (label[:48], [])
            syntax_hits[canonical][1].append(f'第 {lineno} 行命令第 {match.end()} 列')
        for cmd, log in cron_commands(command):
            groups.setdefault((cmd, log), []).append(schedule)
    for canonical, (label, locations) in syntax_hits.items():
        key = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        events.append(signal('cron-syntax', key, 'high', 'crontab 含未转义 % 导致静默失败',
                             f'{label}，crontab {"、".join(locations)} 命中未转义 %，'
                             'Vixie cron 会截断命令，后续内容转入标准输入',
                             r'改用 date -u -Iseconds 或将 % 转义为 \%'))
    jobs = []
    for (cmd, log), schedules in groups.items():
        specs = [schedule.split() for schedule in schedules if schedule != '@reboot']
        slots = {(h, m) for mfield, hfield, dom, month, dow in specs
                 if (dom, month, dow) == ('*', '*', '*')
                 for h in cron_slots(hfield, 23) for m in cron_slots(mfield, 59)}
        hours = None
        if slots:
            hours = 20 if len(slots) >= 2 else 30
        elif any(dom == month == '*' and dow != '*' for _, _, dom, month, dow in specs):
            hours = 192
        job = dict(command=cmd, log=log, schedules=schedules,
                   threshold_hours=hours, status='pending-or-missing')
        jobs.append(job)
        if not log:
            issues.add(f'{cmd} 缺少可检查的绝对日志路径')
            continue
        p = Path(log)
        try:
            with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode):
                    issues.add(f'{cmd} 日志不是普通文件')
                    continue
                start = max(0, st.st_size - 32768)
                fh.seek(max(0, start - 1))
                partial = start and fh.read(1) != b'\n'
                tail = fh.read(32768)
                if partial:
                    tail = tail.partition(b'\n')[2]
                decoded = tail.decode('utf-8', 'ignore')
                match = next(reversed(list(ERROR.finditer(decoded))), None)
                if match:
                    following = decoded[match.end():].split("\n")
                    line = (match.group().strip()+following[0]).strip()
                    if match.group().strip().startswith("Traceback"):
                        exception = next((part.strip() for part in following[1:] if re.fullmatch(
                            r"[\w.]+(?:Error|Exception|Interrupt|Exit)(?::.*)?", part.rstrip())), None)
                        if exception:
                            line += "\n" + exception
                    fingerprint = hashlib.sha256(line.encode()).hexdigest()
        except FileNotFoundError:
            continue
        except OSError:
            issues.add(f'{cmd} 日志不可读取')
            continue
        age = (now.timestamp() - st.st_mtime)/3600
        stale = hours is not None and age > hours
        job.update(age_hours=round(age, 1), status='stale' if stale else 'ok')
        if hours is None:
            job['status'] = 'unknown-cadence'
        key = f'{cmd}/{log}'
        if stale:
            events.append(signal('cron-stale', key, 'high', '定时任务心跳超期',
                                 f'{p.name} 已 {age:.1f}h 未更新，阈值 {hours}h', '检查调度与日志写入'))
        if match:
            job['error'] = match.group().strip()
            event = signal('cron-error', key, 'high', '定时任务日志报错',
                           f'{p.name} 命中 {job["error"]}', '核实最近一次执行结果')
            event['error_fingerprint'] = fingerprint
            events.append(event)
    return jobs


@contextmanager
def regular_text(path):
    """Open a regular UTF-8 file without following the file or its parent symlink."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('非普通文件')
        with open(fd, encoding='utf-8', closefd=False) as fh:
            yield fh
    finally:
        os.close(fd)


DAY_CODES = ('MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU')
DAY_INDEX = {c: i for i, c in enumerate(DAY_CODES)}
VALID_RRULE_DAYS = frozenset(DAY_CODES)
WEEKDAY_TOKENS = (
    ('MO', ('周一', '星期一')),
    ('TU', ('周二', '星期二')),
    ('WE', ('周三', '星期三')),
    ('TH', ('周四', '星期四')),
    ('FR', ('周五', '星期五')),
    ('SA', ('周六', '星期六')),
    ('SU', ('周日', '星期日', '星期天')),
)
IGNORED_SPEC_TOKENS = frozenset({'agent-ops', 'apply-l1'})
IGNORED_SPEC_PREFIXES = ('claude-', 'gemini-', 'gpt-')


def _parse_orca_schedule(row, ref_now=None):
    schedule = row.get('schedule')
    cfg = schedule if isinstance(schedule, dict) else row
    raw_zone = cfg.get('timezone') if 'timezone' in cfg else row.get('timezone')
    src_tz = None
    bad_zone = None
    if raw_zone is not None and (not isinstance(raw_zone, str) or raw_zone.strip()):
        if not isinstance(raw_zone, str) or raw_zone.startswith('/') or '..' in raw_zone:
            bad_zone = str(raw_zone)
        else:
            z_str = raw_zone.strip()
            try:
                src_tz = ZoneInfo(z_str)
            except Exception:
                bad_zone = z_str

    raw_dtstart = cfg.get('dtstart') if 'dtstart' in cfg else row.get('dtstart')
    dtstart_val = number(raw_dtstart)
    dt_local = None
    if dtstart_val is not None and src_tz is not None:
        ts_sec = dtstart_val / 1000.0 if abs(dtstart_val) > 1e11 else float(dtstart_val)
        try:
            dt_local = datetime.fromtimestamp(ts_sec, tz=src_tz)
        except (OSError, OverflowError, ValueError):
            dt_local = None

    local_hm = set()
    local_days = set()
    freq = None
    ordinal_byday = False
    raw_byday = ''
    malformed_rrule = False

    t_val = cfg.get('time')
    if isinstance(t_val, str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', t_val):
        hh, mm = map(int, t_val.split(':'))
        local_hm.add((hh, mm))

    rrule_raw = cfg.get('rrule') if isinstance(cfg.get('rrule'), str) else row.get('rrule')
    if isinstance(rrule_raw, str) and rrule_raw.strip():
        cleaned = re.sub(r'^\s*RRULE:', '', rrule_raw, flags=re.I).strip()
        parts = {}
        for item in cleaned.split(';'):
            item = item.strip()
            if not item:
                continue
            if '=' in item:
                k, v = item.split('=', 1)
                parts[k.strip().upper()] = v.strip().upper()
            else:
                malformed_rrule = True

        freq = parts.get('FREQ')

        def _ints(raw, hi):
            if not raw:
                return []
            out = []
            for tok in raw.split(','):
                s = tok.strip()
                if not re.fullmatch(r'\d+', s):
                    return []
                val = int(s)
                if not (0 <= val <= hi):
                    return []
                out.append(val)
            return out

        has_byhour = 'BYHOUR' in parts
        has_bymin = 'BYMINUTE' in parts
        hours = _ints(parts['BYHOUR'], 23) if has_byhour else ([dt_local.hour] if dt_local is not None else [])
        minutes = _ints(parts['BYMINUTE'], 59) if has_bymin else ([dt_local.minute] if dt_local is not None else [])
        if (has_byhour and not hours) or (has_bymin and not minutes):
            malformed_rrule = True
        if hours and minutes:
            for h in hours:
                for m in minutes:
                    local_hm.add((h, m))

        if 'BYDAY' in parts:
            raw_byday = parts['BYDAY']
            for tok in raw_byday.split(','):
                s = tok.strip()
                if s in VALID_RRULE_DAYS:
                    local_days.add(s)
                elif s:
                    ordinal_byday = True
        elif freq == 'WEEKLY' and dt_local is not None:
            local_days.add(DAY_CODES[dt_local.weekday()])

    sh_times = set()
    sh_days = set()
    if src_tz is not None:
        sh_tz = ZoneInfo('Asia/Shanghai')
        if dt_local is not None:
            ref_monday = (dt_local - timedelta(days=dt_local.weekday())).date()
        else:
            ref_dt = (ref_now or datetime.now(timezone.utc)).astimezone(src_tz)
            ref_monday = (ref_dt - timedelta(days=ref_dt.weekday())).date()
        if local_days and local_hm:
            for d_code in local_days:
                d_date = ref_monday + timedelta(days=DAY_INDEX[d_code])
                for h, m in local_hm:
                    dt_sh = datetime(d_date.year, d_date.month, d_date.day, h, m, tzinfo=src_tz).astimezone(sh_tz)
                    sh_times.add(f'{dt_sh.hour:02d}:{dt_sh.minute:02d}')
                    sh_days.add(DAY_CODES[dt_sh.weekday()])
        elif local_hm:
            for h, m in local_hm:
                dt_sh = datetime(ref_monday.year, ref_monday.month, ref_monday.day, h, m, tzinfo=src_tz).astimezone(sh_tz)
                sh_times.add(f'{dt_sh.hour:02d}:{dt_sh.minute:02d}')
        elif local_days:
            sh_days = set(local_days)

    return dict(
        src_tz=src_tz,
        bad_zone=bad_zone,
        times=sh_times,
        days=sh_days,
        freq=freq,
        ordinal_byday=ordinal_byday,
        raw_byday=raw_byday,
        malformed_rrule=malformed_rrule,
    )


def spec_drift(wp, jobs, run, events, issues, now=None):
    root = wp.workspace_root.resolve()
    spec_path = wp.spec_file.parent.resolve() / wp.spec_file.name
    try:
        with regular_text(spec_path) as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return
    except (OSError, UnicodeError):
        issues.add('协作规范不可读')
        return
    section = False
    fence = None
    candidate_lines = []
    for n, line in enumerate(lines, 1):
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence):
                fence = None
            continue
        if fence:
            continue
        if re.match(r'^#{1,2}\s', line):
            section = bool(re.match(r'^#{1,2}\s+11\b', line))
        if section and not any(word in line for word in ('已停用', '已取消', '替代旧')):
            time_match = re.search(r'\b([01]\d|2[0-3]):[0-5]\d\b', line)
            if time_match:
                names = [
                    m for m in re.findall(r'`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`', line)
                    if m not in IGNORED_SPEC_TOKENS and not m.startswith(IGNORED_SPEC_PREFIXES)
                ]
                fallback = 'daily-morning-audit' if re.search(r'\bdaily-morning-audit\b', line) else None
                if names or fallback:
                    candidate_lines.append((n, line.strip(), names, fallback, time_match[0]))
        clean_line = re.sub(r'`[^`\n]*`', '', line)
        for raw in re.findall(r'\[[^\]]+\]\(([^)\s]+)\)', clean_line):
            target = raw.split('#')[0]
            if (not target or re.match(r'(?:[\w+-]+:|/)', target)
                    or re.search(r'[<>{}*$]|\.\.\.|占位', target)):
                continue
            try:
                lexical = Path(os.path.normpath(str(root / target)))
                if not lexical.is_relative_to(root):
                    continue
                missing = not (root / target).exists()
            except (OSError, RuntimeError, ValueError):
                issues.add(f'第 {n} 行规范链接不可解析')
                continue
            if missing:
                events.append(signal('broken-spec-link', target, 'medium', '规范链接失效',
                                     f'第 {n} 行 {target}', '核对规范引用路径'))
    if not candidate_lines or jobs is None:
        return
    rc, raw = run(['orca', 'automations', 'list', '--environment', 'local', '--json'])
    try:
        data = json.loads(raw)
        rows = data['result']['automations'] if isinstance(data, dict) else data
        if rc or not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        issues.add('Orca Automations 清单不可用')
        return
    known_names = {
        r.get(k) for r in rows for k in ('name', 'id', 'slug')
        if isinstance(r.get(k), str) and r.get(k)
    }
    for n, line, names, fallback, expected_time in candidate_lines:
        hit = next((c for c in names if c in known_names), None)
        if hit is None and fallback in known_names:
            hit = fallback
        if hit is not None:
            name = hit
        else:
            if ('`agent-ops ' in line or '`crontab`' in line) and not re.search(r'\borca\b', line, re.I):
                continue
            name = names[0] if names else fallback
        expected_days = [code for code, toks in WEEKDAY_TOKENS if any(t in line for t in toks)]
        expected_day = expected_days[0] if len(expected_days) == 1 else None
        expects_daily = any(w in line for w in ('每天', '每日')) and not expected_days
        matches = [row for row in rows if name in (row.get('name'), row.get('id'), row.get('slug'))
                   and row.get('enabled') is not False]
        if matches:
            mismatch = []
            for row in matches:
                if '北京时间' not in line:
                    continue
                parsed = _parse_orca_schedule(row, ref_now=now)
                if parsed['bad_zone'] is not None:
                    mismatch.append(f"timezone={parsed['bad_zone']}")
                    continue
                if parsed['src_tz'] is None:
                    continue
                actual_times = parsed['times']
                actual_days = parsed['days']
                freq = parsed['freq']
                ordinal_byday = parsed['ordinal_byday']
                time_bad = parsed['malformed_rrule'] or (bool(actual_times) and expected_time not in actual_times)
                day_bad = False
                if expected_day is not None:
                    if (ordinal_byday
                            or (freq is not None and freq != 'WEEKLY')
                            or (bool(actual_days) and actual_days != {expected_day})):
                        day_bad = True
                elif expects_daily:
                    if (ordinal_byday
                            or (freq == 'WEEKLY' and len(actual_days) < 7)
                            or (freq is not None and freq not in ('DAILY', 'WEEKLY'))):
                        day_bad = True
                if time_bad or day_bad:
                    desc_parts = []
                    if freq and day_bad and not actual_days:
                        desc_parts.append(f'FREQ={freq}')
                    if ordinal_byday and parsed['raw_byday']:
                        desc_parts.append(f"BYDAY={parsed['raw_byday']}")
                    elif actual_days:
                        if freq == 'WEEKLY' and expects_daily:
                            desc_parts.append('FREQ=WEEKLY')
                        desc_parts.append('BYDAY=' + ','.join(sorted(actual_days)))
                    if actual_times:
                        desc_parts.append(', '.join(sorted(actual_times)))
                    if not desc_parts:
                        desc_parts.append('invalid-rrule')
                    mismatch.append(' '.join(desc_parts))
            if len(mismatch) != len(matches):
                continue
            actual = 'Orca 北京时间 ' + ', '.join(sorted(mismatch))
        else:
            actual = 'Orca 已启用同名任务 0'
        related = [job for job in jobs if job['command'] in name.split('-')]
        schedules = [job['command'] + ' ' + schedule for job in related for schedule in job['schedules']]
        event = signal('spec-cron-drift', name, 'medium', '定时调度与规范不符',
                       f'第 {n} 行 {line[:90]}；{actual}，实际 crontab：'
                       f'{", ".join(schedules) or "无对应任务"}', '核对实际调度并更新第 11 节')
        schedule = [expected_time, sorted(expected_days), expects_daily, actual, sorted(schedules)]
        event["schedule_fingerprint"] = hashlib.sha256(json.dumps(schedule).encode()).hexdigest()
        events.append(event)


def number(value):
    return (value if not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and -1e308 < value < 1e308 else None)


def session_stats(path, size, since=None):
    if since is None:
        since_dt = None
    elif isinstance(since, datetime):
        since_dt = (since if since.tzinfo else since.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    else:
        since_dt = datetime.fromtimestamp(float(since), tz=timezone.utc)
    with path.open('rb') as fh:
        head = fh.read(WINDOW)
        if size > WINDOW:
            start = max(WINDOW, size - WINDOW)
            fh.seek(start)
            tail = fh.read(WINDOW)
            if start == WINDOW:
                chunks = [head + tail]
            else:
                if (h_nl := head.rfind(b'\n')) != -1:
                    head = head[:h_nl + 1]
                if (t_nl := tail.find(b'\n')) != -1:
                    tail = tail[t_nl + 1:]
                chunks = [head, tail]
        else:
            chunks = [head]
    prev_ts = prev_pct_ts = prev_pct = base_usage_ts = win_usage_ts = None
    base_inp = base_cached = 0
    win_usage = None
    active_sec = 0.0
    quota_delta = 0.0
    has_event = False
    seen_pct = False
    cwd = ''
    for chunk in chunks:
        for line in chunk.splitlines():
            if b'"timestamp"' not in line and b'"session_meta"' not in line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(obj, dict):
                continue
            ts = stamp(obj.get('timestamp'))
            if ts is not None:
                if since_dt is None or ts >= since_dt:
                    has_event = True
                if prev_ts is not None and ts >= prev_ts:
                    gap = (ts - prev_ts).total_seconds()
                    if gap <= IDLE_GAP:
                        if since_dt is None:
                            active_sec += gap
                        elif ts >= since_dt:
                            active_sec += (ts - max(prev_ts, since_dt)).total_seconds()
                if prev_ts is None or ts >= prev_ts:
                    prev_ts = ts
            payload = obj.get('payload')
            if not isinstance(payload, dict):
                continue
            if obj.get('type') == 'session_meta':
                cwd = Path(str(payload.get('cwd') or '')).name
            if payload.get('type') != 'token_count':
                continue
            eff_ts = ts if ts is not None else prev_ts
            info = payload.get('info')
            u = info.get('total_token_usage') if isinstance(info, dict) else None
            limits = payload.get('rate_limits')
            primary = limits.get('primary') if isinstance(limits, dict) else None
            pct = number(primary.get('used_percent')) if isinstance(primary, dict) else None
            if since_dt is not None and eff_ts is not None and eff_ts < since_dt:
                if isinstance(u, dict) and (base_usage_ts is None or eff_ts >= base_usage_ts):
                    base_inp = number(u.get('input_tokens')) or 0
                    base_cached = number(u.get('cached_input_tokens')) or 0
                    base_usage_ts = eff_ts
                if pct is not None and (prev_pct_ts is None or eff_ts >= prev_pct_ts):
                    prev_pct = pct
                    prev_pct_ts = eff_ts
                continue
            if isinstance(u, dict) and (win_usage_ts is None or eff_ts is None or eff_ts >= win_usage_ts):
                win_usage = u
                if eff_ts is not None:
                    win_usage_ts = eff_ts
            if pct is not None:
                seen_pct = True
                if prev_pct_ts is None or eff_ts is None or eff_ts >= prev_pct_ts:
                    if prev_pct is not None and pct >= prev_pct:
                        if (prev_pct_ts is None or eff_ts is None
                                or (eff_ts - prev_pct_ts).total_seconds() <= IDLE_GAP):
                            quota_delta += pct - prev_pct
                    prev_pct = pct
                    if eff_ts is not None:
                        prev_pct_ts = eff_ts
    if since_dt is not None and not has_event:
        return dict(cwd=cwd, duration_min=None, quota_pct=None, cache_pct=None)
    inp = number(win_usage.get('input_tokens')) or 0 if isinstance(win_usage, dict) else 0
    cached = number(win_usage.get('cached_input_tokens')) if isinstance(win_usage, dict) else None
    delta_inp = inp - base_inp
    delta_cached = max(0, cached - base_cached) if cached is not None else None
    cache_pct = (100 * min(delta_cached, delta_inp) / delta_inp
                 if delta_inp > 0 and delta_cached is not None else None)
    return dict(cwd=cwd, duration_min=active_sec / 60 if prev_ts is not None and has_event else None,
                quota_pct=quota_delta if seen_pct else None,
                cache_pct=cache_pct)


def friction(wp, now, days, events, issues, baseline_at=None):
    base_cutoff = now.timestamp() - days * DAY
    use_baseline = baseline_at is not None and baseline_at <= now
    cutoff = max(base_cutoff, baseline_at.timestamp()) if use_baseline else base_cutoff
    top = []

    def inspect(key, row):
        for field, kind, hit, title in [
                ('cache_pct', 'low-cache', lambda v: v < 85, '缓存命中偏低'),
                ('quota_pct', 'high-quota', lambda v: v > 4, '单次额度消耗偏高'),
                ('duration_min', 'long-duration', lambda v: v > 35, '任务耗时偏长')]:
            value = row.get(field)
            if value is not None and hit(value):
                events.append(signal(kind, key, 'low', title, f'{field}={value:.2f}', '复核本次任务的执行记录'))
        if row['quota_pct'] or row['duration_min']:
            top.append(row)

    for p, st in files(wp.codex_sessions_dir):
        if p.suffix != '.jsonl' or st.st_mtime < cutoff:
            continue
        try:
            row = session_stats(p, st.st_size, since=cutoff)
        except OSError:
            issues.add('部分 Codex 会话不可读')
            continue
        row['name'] = str(p.relative_to(wp.codex_sessions_dir))
        inspect(row['name'], row)
    try:
        with regular_text(wp.metrics_file) as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    issues.add('部分 RSI 遥测格式异常')
                    continue
                if not isinstance(data, dict):
                    continue
                ts = stamp(data.get('ts'))
                if not ts or ts.timestamp() < cutoff:
                    continue
                name = ' '.join(str(data.get('task') or '').split()) or '未命名'
                key = f'{name}@{ts.isoformat()}'
                for kind, hit, title in [('ci-rework', data.get('ci_first_pass') is False, 'CI 首轮未通过'),
                                        ('ops-gap', data.get('kind') == 'ops', '流程缺口记录')]:
                    if hit:
                        events.append(signal(kind, key, 'low', title, name, '复核 RSI 记录'))
                inp = number(data.get('codex_input_tokens')) or 0
                quotas = [n for k in ('codex_quota_delta_pct', 'agy_quota_delta_pct')
                          if (n := number(data.get(k))) is not None]
                inspect(key, dict(name=name, cwd=Path(str(data.get('repo') or '')).name,
                                  duration_min=number(data.get('duration_min')) or number(data.get('coder_duration_min')),
                                  quota_pct=max(quotas, default=None),
                                  cache_pct=number(data.get('codex_cache_hit_pct')) if inp > 0 else None))
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        issues.add('RSI 遥测不可读')
    try:
        if wp.local_dir.is_symlink() or wp.task_queue_file.is_symlink():
            raise OSError('队列路径为软链接')
        items = queue.read_queue_snapshot(wp)
    except (queue.QueueError, OSError):
        issues.add('队列快照不可读')
        items = []
    for item in items:
        ts = stamp(item.get('updated_at'))
        if ts and item['status'] in ('running', 'blocked') and now-ts > timedelta(days=1):
            events.append(signal('queue-stalled', item['id'], 'high', '队列超过 24 小时未更新',
                                 f'{item["status"]}，最后更新 {ts.isoformat()}', '核实工单负责人和阻塞原因'))
    return sorted(top, key=lambda r: (-max((r['quota_pct'] or 0)/4, (r['duration_min'] or 0)/35),
                                      r['name']))[:3]



