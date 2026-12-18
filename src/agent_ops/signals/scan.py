"""三引擎（Claude / Codex / Antigravity）会话日志常数内存流式扫描与按需文档/Skill 打开率统计。

核心算法与隐私不变量：
- 常数内存流式读取（512 KiB 分块 + 超长单行 16 KiB 滑窗重叠匹配），防止含超大 Base64/Diff 的单行 JSONL 撑爆内存；
- 仅统计助手真实发起的读取类工具调用（`Read` / `read_file` / shell `cat|rg|head|tail` 等），排除用户提问、工具输出、
  heredoc 写入体、`sed -i` / 重定向写与 `git commit/log` 字符串误命中；
- Claude `subagents/` 子会话读取合并归入父主会话且不膨胀主会话分母，全程零对话正文留存。
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_ops.paths import WorkspacePaths
from agent_ops.commands.health import parse_iso_ts

from .base import (
    AUTO_INJECTED_ROOT_DOCS,
    CHECKLIST_PATH_RE,
    DAY,
    DOC_DEFAULT_DAYS,
    DOC_MAX_LINE_BYTES,
    DOC_SCAN_CHUNK,
    DOC_SCAN_NEEDLES,
    DOC_TEXT_NEEDLES,
    DOC_WINDOW_OVERLAP,
    HEREDOC_BODY_RE,
    MIN_SESSIONS_FOR_ZERO_SKILL,
    ON_DEMAND_MANUALS,
    OPS_MANUAL_PATH_RE,
    SHELL_READ_VERBS,
    SHELL_WRAPPER_VERBS,
    SKILL_PATH_RE,
    SPEC_PATH_RE,
    signal,
)

def _is_regular_dir_nofollow(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _discover_workspace_skills(wp: WorkspacePaths) -> dict[str, str]:
    roots: list[tuple[str, Path]] = []
    direct = wp.workspace_root / 'skills'
    if _is_regular_dir_nofollow(direct):
        roots.append(('skills', direct))
    if _is_regular_dir_nofollow(wp.workspace_root):
        try:
            top_entries = sorted(wp.workspace_root.iterdir(), key=lambda p: p.name)
        except OSError:
            top_entries = []
        for top in top_entries:
            if not top.name.startswith('.') and top.name.endswith('-skills') and _is_regular_dir_nofollow(top):
                nested = top / 'skills'
                if _is_regular_dir_nofollow(nested):
                    roots.append((f'{top.name}/skills', nested))
    found: dict[str, str] = {}
    for rel_prefix, skills_dir in roots:
        try:
            entries = sorted(skills_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith('.') or entry.name in found or not _is_regular_dir_nofollow(entry):
                continue
            skill_md = entry / 'SKILL.md'
            try:
                if stat.S_ISREG(skill_md.lstat().st_mode):
                    found[entry.name] = f'{rel_prefix}/{entry.name}/SKILL.md'
            except OSError:
                continue
    return found


def _iter_session_jsonl_files(root: Path, on_error):
    """Yield regular .jsonl files under root without following symlink dirs; invoke on_error on OSError."""
    if not _is_regular_dir_nofollow(root):
        return
    for directory, dirs, names in os.walk(root, onerror=lambda _exc: on_error()):
        kept_dirs = []
        for d in sorted(dirs):
            dp = Path(directory, d)
            try:
                st_d = dp.lstat()
            except OSError:
                on_error()
                continue
            if stat.S_ISDIR(st_d.st_mode):
                kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in sorted(names):
            if not name.endswith('.jsonl'):
                continue
            p = Path(directory, name)
            try:
                st = p.lstat()
            except OSError:
                on_error()
                continue
            if stat.S_ISREG(st.st_mode):
                yield p, st


def _iter_antigravity_transcripts(wp: WorkspacePaths, on_error=lambda: None):
    gemini_dir = wp.home_dir / '.gemini'
    cli_dir = gemini_dir / 'antigravity-cli'
    brain_dir = cli_dir / 'brain'
    if not (
        _is_regular_dir_nofollow(gemini_dir)
        and _is_regular_dir_nofollow(cli_dir)
        and _is_regular_dir_nofollow(brain_dir)
    ):
        return
    try:
        conv_dirs = sorted(brain_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        on_error()
        return
    for conv_dir in conv_dirs:
        if not _is_regular_dir_nofollow(conv_dir):
            continue
        sys_dir = conv_dir / '.system_generated'
        logs_dir = sys_dir / 'logs'
        if not (_is_regular_dir_nofollow(sys_dir) and _is_regular_dir_nofollow(logs_dir)):
            continue
        transcript = logs_dir / 'transcript.jsonl'
        try:
            st = transcript.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            on_error()
            continue
        if stat.S_ISREG(st.st_mode):
            yield transcript, st


def _match_doc_or_skill_in_path(raw_text: str, skill_set: set[str]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    if SPEC_PATH_RE.search(raw_text):
        hits.append(('doc', 'Agent集群协作规范.md'))
    if OPS_MANUAL_PATH_RE.search(raw_text):
        hits.append(('doc', '本地运维手册.md'))
    if CHECKLIST_PATH_RE.search(raw_text):
        hits.append(('doc', 'config/review-checklist.md'))
    for m in SKILL_PATH_RE.finditer(raw_text):
        sk = m.group(1)
        if sk in skill_set:
            hits.append(('skill', sk))
    return hits


def _match_arg_with_cwd(raw_arg: str, cwd: str, skill_set: set[str]) -> list[tuple[str, str]]:
    direct = _match_doc_or_skill_in_path(raw_arg, skill_set)
    if direct or not cwd or not raw_arg or raw_arg.startswith(('/', '~', '-')):
        return direct
    joined = posixpath.normpath(f'{cwd}/{raw_arg}')
    return _match_doc_or_skill_in_path(joined, skill_set)


def _split_shell_clauses(cmd: str) -> list[tuple[str, str]]:
    """Split shell command into (clause, trailing_sep) while respecting quotes and escapes."""
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '\\' and i + 1 < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == '\\' and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if cmd.startswith('&&', i) or cmd.startswith('||', i):
            sep = cmd[i : i + 2]
            out.append((''.join(buf), sep))
            buf = []
            i += 2
            continue
        if ch in (';', '\n'):
            out.append((''.join(buf), ch))
            buf = []
            i += 1
            continue
        if ch == '|':
            prev = cmd[i - 1] if i > 0 else ''
            if prev == '>':
                buf.append(ch)
                i += 1
                continue
            out.append((''.join(buf), '|'))
            buf = []
            i += 1
            continue
        if ch == '&':
            prev = cmd[i - 1] if i > 0 else ''
            nxt = cmd[i + 1] if i + 1 < n else ''
            if prev in ('>', '<') or nxt == '>':
                buf.append(ch)
                i += 1
                continue
            out.append((''.join(buf), '&'))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = ''.join(buf)
    if tail.strip():
        out.append((tail, ''))
    return out


def _pad_shell_redirs(seg: str) -> str:
    """Pad shell redirection operators outside quotes so shlex splits adjacent paths cleanly."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '\\' and i + 1 < n:
                out.append(ch)
                out.append(seg[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == '\\' and i + 1 < n:
            out.append(ch)
            out.append(seg[i + 1])
            i += 2
            continue
        if ch in ("'", '"'):
            if ch == "'":
                in_single = True
            else:
                in_double = True
            out.append(ch)
            i += 1
            continue
        m_fd = re.match(r'^(\d+)(>>|>\|?|>&|<&|<<-?|<>|<)(?!=)', seg[i:])
        if m_fd and (i == 0 or seg[i - 1].isspace()):
            tok = m_fd.group(0)
            out.extend((' ', tok, ' '))
            i += len(tok)
            continue
        for op in ('&>>', '&>', '<<-', '>>', '>|', '>&', '<&', '<<', '<>', '>', '<'):
            if seg.startswith(op, i):
                out.extend((' ', op, ' '))
                i += len(op)
                break
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _join_cwd(cwd: str, target: str) -> str:
    cleaned = target.rstrip('/') or '/'
    if cleaned.startswith(('/', '~')) or not cwd:
        return cleaned
    return posixpath.normpath(f'{cwd}/{cleaned}')


def _match_doc_or_skill_in_cmd(
    cmd: str,
    skill_set: set[str],
    *,
    cwd: str = '',
    depth: int = 0,
) -> list[tuple[str, str]]:
    if (
        'Agent集群协作规范.md' not in cmd
        and '本地运维手册.md' not in cmd
        and 'review-checklist.md' not in cmd
        and 'SKILL.md' not in cmd
    ):
        return []
    sanitized = HEREDOC_BODY_RE.sub(r' \3', cmd)
    hits: list[tuple[str, str]] = []
    cur_cwd = cwd
    for raw_clause, sep in _split_shell_clauses(sanitized):
        clause = raw_clause.strip()
        while clause.startswith('(') and clause.endswith(')'):
            clause = clause[1:-1].strip()
        if not clause:
            continue
        padded = _pad_shell_redirs(clause)
        try:
            tokens = shlex.split(padded, posix=True)
        except ValueError:
            # Malformed quote fallback: strip output redirects and reject git commit/log & sed -i
            fallback = re.sub(r'(?<![-=<>&])(?:\d+|&)?(?:>>|>\|?)\s*[^\s;|&<>]+', ' ', clause)
            if re.search(r'^\s*git\s+(?:commit|log)\b', fallback) or re.search(
                r'^\s*g?sed\b[^\n]*\s(?:-[nrEbsuz]*i|--in-place\b)', fallback
            ):
                continue
            m_verb = re.match(r'^\s*(?:/[\w./-]+/)?([A-Za-z0-9._-]+)\b', fallback)
            verb_fb = m_verb.group(1) if m_verb else ''
            if verb_fb in SHELL_READ_VERBS or verb_fb in ('sed', 'gsed'):
                for tok in fallback.split()[1:]:
                    hits.extend(_match_arg_with_cwd(tok.strip('\'"'), cur_cwd, skill_set))
            continue

        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', tok):
                idx += 1
                continue
            v_candidate = Path(tok).name
            if v_candidate in SHELL_WRAPPER_VERBS:
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith('-'):
                    idx += 1
                continue
            if v_candidate == 'timeout' and idx + 2 < len(tokens):
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith('-'):
                    idx += 1
                if idx < len(tokens):
                    idx += 1
                continue
            break
        if idx >= len(tokens):
            continue

        verb = Path(tokens[idx]).name
        raw_args = tokens[idx + 1 :]
        clean_args: list[str] = []
        j = 0
        while j < len(raw_args):
            op = raw_args[j]
            if op in ('>', '>>', '>|', '&>', '&>>', '>&', '<&', '<<', '<<-', '<>') or re.fullmatch(
                r'\d+(?:>>|>\|?|>&|<&|<<-?|<>)', op
            ):
                j += 2
                continue
            if op == '<' or re.fullmatch(r'\d+<', op):
                j += 1
                continue
            clean_args.append(op)
            j += 1

        if verb in ('cd', 'pushd'):
            target = next((a for a in clean_args if not a.startswith('-') and a != '-'), '')
            if target and sep in ('&&', ';', '\n'):
                cur_cwd = _join_cwd(cur_cwd, target)
            continue

        if verb in ('sh', 'bash', 'zsh', 'dash', 'ksh'):
            if len(clean_args) >= 2 and re.fullmatch(r'-[a-zA-Z]*c', clean_args[0]) and depth < 3:
                hits.extend(
                    _match_doc_or_skill_in_cmd(clean_args[1], skill_set, cwd=cur_cwd, depth=depth + 1)
                )
            continue

        if verb == 'git':
            # Exclude git commit / git log / git status / git diff etc.
            continue

        if verb in ('sed', 'gsed'):
            in_place = False
            for a in clean_args:
                if a == '--':
                    break
                if a.startswith('--in-place') or re.match(r'^-[nrEbsuz]*i', a):
                    in_place = True
                    break
            if in_place:
                continue
            for a in clean_args:
                if not a.startswith('-'):
                    hits.extend(_match_arg_with_cwd(a, cur_cwd, skill_set))
            continue

        if verb in SHELL_READ_VERBS:
            for a in clean_args:
                if a.startswith('--') and '=' in a:
                    _, val = a.split('=', 1)
                    hits.extend(_match_arg_with_cwd(val, cur_cwd, skill_set))
                elif not a.startswith('-'):
                    hits.extend(_match_arg_with_cwd(a, cur_cwd, skill_set))
            continue

        if verb in ('python', 'python3', 'node') or verb.startswith('python3.'):
            joined_code = ' '.join(clean_args)
            if re.search(r'(?:read_text|readFileSync)\s*\(|\bopen\s*\(', joined_code) and not re.search(
                r'\bopen\s*\([^)]*,\s*[\'"][wax+]+[\'"]', joined_code
            ):
                hits.extend(_match_doc_or_skill_in_path(joined_code, skill_set))
                if cur_cwd:
                    for lit in re.findall(r'[\'"]([^\'"]*(?:SKILL\.md|review-checklist\.md|Agent集群协作规范\.md|本地运维手册\.md))[\'"]', joined_code):
                        if not _match_doc_or_skill_in_path(lit, skill_set):
                            hits.extend(_match_arg_with_cwd(lit, cur_cwd, skill_set))
    return hits


def _extract_claude_tool_item(item: dict, skill_set: set[str]) -> list[tuple[str, str]]:
    if item.get('type') != 'tool_use':
        return []
    name = str(item.get('name') or '')
    inp = item.get('input') if isinstance(item.get('input'), dict) else {}
    call_hits: list[tuple[str, str]] = []
    if name in ('Read', 'View', 'Grep'):
        fp = str(inp.get('file_path') or inp.get('path') or '')
        if fp:
            call_hits.extend(_match_doc_or_skill_in_path(fp, skill_set))
    elif name == 'Skill':
        sk = str(inp.get('skill') or '').split(':')[-1].strip()
        if sk in skill_set:
            call_hits.append(('skill', sk))
    elif name in ('Bash', 'Monitor'):
        cmd = str(inp.get('command') or '')
        if cmd:
            call_hits.extend(_match_doc_or_skill_in_cmd(cmd, skill_set))
    return list(dict.fromkeys(call_hits))


def _unescape_js_string_literal(lit: str) -> str:
    if len(lit) < 2:
        return lit
    q = lit[0]
    if q == '"':
        try:
            val = json.loads(lit)
            if isinstance(val, str):
                return val
        except ValueError:
            pass
    body = lit[1:-1]
    return (
        body.replace('\\n', '\n')
        .replace('\\r', '\r')
        .replace('\\t', '\t')
        .replace('\\"', '"')
        .replace("\\'", "'")
        .replace('\\`', '`')
        .replace('\\\\', '\\')
    )


_JS_PROP_STR_RE_TMPL = r'(?:["\']?(?:{keys})["\']?)\s*:\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)'
_JS_CMD_FIELD_RE = re.compile(_JS_PROP_STR_RE_TMPL.format(keys='cmd|command'))
_JS_WORKDIR_FIELD_RE = re.compile(_JS_PROP_STR_RE_TMPL.format(keys='workdir|cwd'))
_JS_PATH_FIELD_RE = re.compile(_JS_PROP_STR_RE_TMPL.format(keys='path|file_path'))


def _iter_js_tool_arg_blocks(js_code: str, tool_names: tuple[str, ...]):
    pattern = re.compile(r'\btools\.(?:' + '|'.join(re.escape(t) for t in tool_names) + r')\s*\(\s*\{')
    n = len(js_code)
    for m in pattern.finditer(js_code):
        start_brace = m.end() - 1
        depth = 0
        i = start_brace
        in_quote = ''
        while i < n:
            ch = js_code[i]
            if in_quote:
                if ch == '\\' and i + 1 < n:
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = ''
                i += 1
                continue
            if ch in ('"', "'", '`'):
                in_quote = ch
                i += 1
                continue
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    yield js_code[start_brace : i + 1]
                    break
            i += 1


def _extract_codex_js_exec_hits(js_code: str, skill_set: set[str]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for block in _iter_js_tool_arg_blocks(js_code, ('exec_command', 'shell', 'shell_command', 'bash')):
        m_cmd = _JS_CMD_FIELD_RE.search(block)
        if not m_cmd:
            continue
        cmd_str = _unescape_js_string_literal(m_cmd.group(1))
        m_wd = _JS_WORKDIR_FIELD_RE.search(block)
        wd_str = _unescape_js_string_literal(m_wd.group(1)) if m_wd else ''
        hits.extend(_match_doc_or_skill_in_cmd(cmd_str, skill_set, cwd=wd_str))
    for block in _iter_js_tool_arg_blocks(js_code, ('read_file', 'view_file', 'open_file', 'grep_files')):
        m_path = _JS_PATH_FIELD_RE.search(block)
        if m_path:
            fp = _unescape_js_string_literal(m_path.group(1))
            hits.extend(_match_doc_or_skill_in_path(fp, skill_set))
    return hits


def _unwrap_json_str(val: object) -> str:
    if not isinstance(val, str):
        return str(val or '')
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            inner = json.loads(s)
            if isinstance(inner, str):
                return inner
        except ValueError:
            pass
    return val


def _extract_codex_payload(pl: dict, skill_set: set[str]) -> list[tuple[str, str]]:
    if pl.get('type') not in ('function_call', 'custom_tool_call'):
        return []
    tname = str(pl.get('name') or '')
    raw_in = pl.get('input') if 'input' in pl else pl.get('arguments')
    parsed = raw_in
    if isinstance(raw_in, str) and raw_in.lstrip().startswith('{'):
        try:
            parsed = json.loads(raw_in)
        except ValueError:
            parsed = raw_in
    call_hits: list[tuple[str, str]] = []
    if tname in ('read_file', 'view_file', 'open_file', 'grep_files'):
        fp = str((parsed.get('path') or parsed.get('file_path') or '') if isinstance(parsed, dict) else parsed or '')
        if fp:
            call_hits.extend(_match_doc_or_skill_in_path(fp, skill_set))
    elif tname in ('exec', 'js_repl', 'exec_command', 'shell', 'shell_command', 'bash', 'container.exec'):
        if isinstance(parsed, dict):
            cmd_val = parsed.get('cmd') or parsed.get('command') or ''
            if isinstance(cmd_val, list):
                cmd_val = ' '.join(str(x) for x in cmd_val)
            cmd = str(cmd_val)
            wd = str(parsed.get('workdir') or parsed.get('cwd') or '')
            if cmd:
                call_hits.extend(_match_doc_or_skill_in_cmd(cmd, skill_set, cwd=wd))
        else:
            cmd = str(parsed or '')
            if cmd:
                if 'tools.' in cmd:
                    call_hits.extend(_extract_codex_js_exec_hits(cmd, skill_set))
                else:
                    call_hits.extend(_match_doc_or_skill_in_cmd(cmd, skill_set))
    return list(dict.fromkeys(call_hits))


def _extract_agy_tool_call(tc: dict, skill_set: set[str]) -> list[tuple[str, str]]:
    tname = str(tc.get('name') or '')
    args = tc.get('args') or tc.get('arguments') or tc.get('input') or {}
    if isinstance(args, str) and args.lstrip().startswith('{'):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        return []
    call_hits: list[tuple[str, str]] = []
    if tname in ('read_file', 'view_file', 'view_file_outline', 'view_code_item', 'grep_search'):
        fp = _unwrap_json_str(args.get('Path') or args.get('AbsolutePath') or args.get('SearchPath') or '')
        if fp:
            call_hits.extend(_match_doc_or_skill_in_path(fp, skill_set))
    elif tname in ('run_command', 'bash'):
        cmd = _unwrap_json_str(args.get('CommandLine') or args.get('command') or '')
        if cmd:
            call_hits.extend(_match_doc_or_skill_in_cmd(cmd, skill_set))
    return list(dict.fromkeys(call_hits))


def _extract_line_open_hits(engine: str, raw: bytes, skill_set: set[str]) -> list[tuple[str, str]]:
    if not any(n in raw for n in DOC_SCAN_NEEDLES):
        return []
    if engine == 'claude':
        if b'"tool_use"' not in raw or b'"api-request-blob"' in raw:
            return []
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeError):
            return []
        if not isinstance(obj, dict) or obj.get('type') != 'assistant':
            return []
        msg = obj.get('message')
        content = msg.get('content') if isinstance(msg, dict) else None
        if not isinstance(content, list):
            return []
        out: list[tuple[str, str]] = []
        for item in content:
            if isinstance(item, dict):
                out.extend(_extract_claude_tool_item(item, skill_set))
        return out

    if engine == 'codex':
        if (b'"custom_tool_call"' not in raw and b'"function_call"' not in raw) or b'_output"' in raw:
            return []
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeError):
            return []
        if not isinstance(obj, dict) or obj.get('type') != 'response_item':
            return []
        pl = obj.get('payload')
        if not isinstance(pl, dict):
            return []
        return _extract_codex_payload(pl, skill_set)

    if engine == 'antigravity':
        if b'"tool_calls"' not in raw:
            return []
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeError):
            return []
        if not isinstance(obj, dict) or obj.get('type') != 'PLANNER_RESPONSE':
            return []
        tcs = obj.get('tool_calls')
        if not isinstance(tcs, list):
            return []
        out = []
        for tc in tcs:
            if isinstance(tc, dict):
                out.extend(_extract_agy_tool_call(tc, skill_set))
        return out

    return []


def _new_long_line_state() -> dict:
    return {
        'win_start': 0,
        'tail': b'',
        'saw_non_ws': False,
        'starts_brace': False,
        'ends_brace': False,
        'claude_assistant': False,
        'claude_blob': False,
        'codex_resp': False,
        'codex_call': False,
        'codex_output': False,
        'agy_planner': False,
        'hits': {},
    }


def _scan_long_line_window(
    engine: str,
    chunk_part: bytes,
    skill_set: set[str],
    state: dict,
    overlap: int = DOC_WINDOW_OVERLAP,
) -> None:
    if not chunk_part:
        return
    if not state['saw_non_ws']:
        stripped_l = chunk_part.lstrip()
        if stripped_l:
            state['saw_non_ws'] = True
            state['starts_brace'] = stripped_l.startswith(b'{')
    stripped_r = chunk_part.rstrip()
    if stripped_r:
        state['ends_brace'] = stripped_r.endswith(b'}')

    window = state['tail'] + chunk_part
    win_start = state['win_start']

    if engine == 'claude':
        if b'"api-request-blob"' in window:
            state['claude_blob'] = True
        if b'"assistant"' in window and re.search(rb'"type"\s*:\s*"assistant"', window):
            state['claude_assistant'] = True
    elif engine == 'codex':
        if b'_output"' in window and re.search(rb'"type"\s*:\s*"(?:function_call|custom_tool_call)_output"', window):
            state['codex_output'] = True
        if b'"response_item"' in window and re.search(rb'"type"\s*:\s*"response_item"', window):
            state['codex_resp'] = True
        if b'"function_call"' in window or b'"custom_tool_call"' in window:
            state['codex_call'] = True
    elif engine == 'antigravity':
        if b'"PLANNER_RESPONSE"' in window and re.search(rb'"type"\s*:\s*"PLANNER_RESPONSE"', window):
            state['agy_planner'] = True

    if any(n in window for n in DOC_SCAN_NEEDLES):
        text = window.decode('utf-8', errors='ignore')
        decoder = json.JSONDecoder()
        candidate_braces: set[int] = set()
        for needle in DOC_TEXT_NEEDLES:
            pos = text.find(needle)
            while pos != -1:
                lo = max(0, pos - 4096)
                b_idx = text.rfind('{', lo, pos + 1)
                steps = 0
                while b_idx != -1 and steps < 6:
                    candidate_braces.add(b_idx)
                    b_idx = text.rfind('{', lo, b_idx)
                    steps += 1
                pos = text.find(needle, pos + len(needle))
        for b_idx in sorted(candidate_braces):
            try:
                obj, _ = decoder.raw_decode(text, b_idx)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            extracted: list[tuple[str, str]] = []
            if engine == 'claude' and obj.get('type') == 'tool_use':
                extracted = _extract_claude_tool_item(obj, skill_set)
            elif engine == 'codex' and obj.get('type') in ('function_call', 'custom_tool_call'):
                extracted = _extract_codex_payload(obj, skill_set)
            elif engine == 'antigravity' and 'name' in obj and any(
                k in obj for k in ('args', 'arguments', 'input')
            ):
                extracted = _extract_agy_tool_call(obj, skill_set)
            if extracted:
                abs_pos = win_start + len(text[:b_idx].encode('utf-8'))
                for kind, key in extracted:
                    state['hits'][(abs_pos, kind, key)] = (kind, key)

    if len(window) <= overlap:
        state['tail'] = window
    else:
        cut = len(window) - overlap
        while cut < len(window) and 0x80 <= window[cut] < 0xC0:
            cut += 1
        state['win_start'] = win_start + cut
        state['tail'] = window[cut:]


def _finalize_long_line(engine: str, state: dict) -> tuple[bool, list[tuple[str, str]]]:
    valid_json = bool(state['starts_brace'] and state['ends_brace'])
    eligible = False
    if engine == 'claude':
        eligible = state['claude_assistant'] and not state['claude_blob']
    elif engine == 'codex':
        eligible = state['codex_resp'] and state['codex_call'] and not state['codex_output']
    elif engine == 'antigravity':
        eligible = state['agy_planner']
    if not eligible:
        return valid_json, []
    ordered = [state['hits'][k] for k in sorted(state['hits'])]
    return valid_json, ordered


def _line_is_valid_json_dict(raw_line: bytes) -> bool:
    s = raw_line.strip()
    if not s or not s.startswith(b'{'):
        return False
    try:
        return isinstance(json.loads(s), dict)
    except (ValueError, UnicodeError):
        return False


def _stream_session_open_hits(
    engine: str,
    path: Path,
    skill_set: set[str],
    *,
    chunk_size: int = DOC_SCAN_CHUNK,
    max_line_bytes: int = DOC_MAX_LINE_BYTES,
    overlap: int = DOC_WINDOW_OVERLAP,
) -> tuple[str, bool, list[tuple[str, str]]]:
    """Stream full session file in constant memory.
    Returns (status, has_valid_json, hits) where status is 'ok' | 'skip' | 'error'."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return ('error', False, [])
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return ('skip', False, [])
        has_valid_json = False
        hits: list[tuple[str, str]] = []
        carry = b''
        in_long = False
        long_state: dict = {}

        def _process_complete_block(block: bytes) -> None:
            nonlocal has_valid_json
            if not block:
                return
            has_needle = any(n in block for n in DOC_SCAN_NEEDLES)
            if has_valid_json and not has_needle:
                return
            for raw_line in block.splitlines():
                if not has_valid_json and _line_is_valid_json_dict(raw_line):
                    has_valid_json = True
                    if not has_needle:
                        break
                if has_needle:
                    hits.extend(_extract_line_open_hits(engine, raw_line, skill_set))

        while True:
            buf = os.read(fd, chunk_size)
            if not buf:
                break
            if in_long:
                nl = buf.find(b'\n')
                if nl == -1:
                    _scan_long_line_window(engine, buf, skill_set, long_state, overlap=overlap)
                    continue
                _scan_long_line_window(engine, buf[:nl], skill_set, long_state, overlap=overlap)
                ok_json, l_hits = _finalize_long_line(engine, long_state)
                if ok_json:
                    has_valid_json = True
                hits.extend(l_hits)
                in_long = False
                long_state = {}
                buf = buf[nl + 1 :]
                if not buf:
                    continue

            data = carry + buf if carry else buf
            last_nl = data.rfind(b'\n')
            if last_nl == -1:
                if len(data) <= max_line_bytes:
                    carry = data
                else:
                    in_long = True
                    long_state = _new_long_line_state()
                    _scan_long_line_window(engine, data, skill_set, long_state, overlap=overlap)
                    carry = b''
                continue

            _process_complete_block(data[:last_nl])
            rem = data[last_nl + 1 :]
            if len(rem) <= max_line_bytes:
                carry = rem
            else:
                in_long = True
                long_state = _new_long_line_state()
                _scan_long_line_window(engine, rem, skill_set, long_state, overlap=overlap)
                carry = b''

        if in_long:
            ok_json, l_hits = _finalize_long_line(engine, long_state)
            if ok_json:
                has_valid_json = True
            hits.extend(l_hits)
        elif carry:
            _process_complete_block(carry)

        return ('ok', has_valid_json, hits)
    except OSError:
        return ('error', False, [])
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def scan_doc_open_stats(
    wp: WorkspacePaths,
    now: datetime,
    *,
    window_days: int = DOC_DEFAULT_DAYS,
    events: list | None = None,
    chunk_size: int = DOC_SCAN_CHUNK,
    max_line_bytes: int = DOC_MAX_LINE_BYTES,
) -> dict:
    """Zero-token full-file streaming scan of local Claude, Codex, and Antigravity session JSONLs
    to measure real open rates of on-demand manuals and workspace skills without storing prose."""
    cutoff = now.timestamp() - window_days * DAY
    skill_paths = _discover_workspace_skills(wp)
    skill_set = set(skill_paths)

    doc_counts = {name: {'open_sessions': 0, 'total_reads': 0} for name in ON_DEMAND_MANUALS}
    skill_counts = {name: {'open_sessions': 0, 'total_reads': 0} for name in skill_paths}
    engines = {'claude': 0, 'codex': 0, 'antigravity': 0}
    subagent_files = 0
    unreadable_or_truncated_files = 0
    valid_top_sessions: set[tuple[str, str]] = set()
    opened_by_target: dict[tuple[str, str], set[tuple[str, str]]] = {}

    def _record_io_error() -> None:
        nonlocal unreadable_or_truncated_files
        unreadable_or_truncated_files += 1

    sources = [
        ('claude', _iter_session_jsonl_files(wp.claude_projects_dir, _record_io_error)),
        ('codex', _iter_session_jsonl_files(wp.codex_sessions_dir, _record_io_error)),
        ('antigravity', _iter_antigravity_transcripts(wp, _record_io_error)),
    ]

    overlap = min(DOC_WINDOW_OVERLAP, max(256, max_line_bytes // 2))

    for engine, iterator in sources:
        for p, st in iterator:
            if st.st_mtime < cutoff or st.st_size <= 0:
                continue
            is_subagent = False
            if engine == 'claude':
                rel_parts = p.relative_to(wp.claude_projects_dir).parts
                if 'subagents' in rel_parts:
                    is_subagent = True
                    sub_idx = rel_parts.index('subagents')
                    session_id = ('claude', '/'.join(rel_parts[:sub_idx]))
                else:
                    session_id = ('claude', '/'.join((*rel_parts[:-1], p.stem)))
            elif engine == 'codex':
                session_id = ('codex', str(p.relative_to(wp.codex_sessions_dir)))
            else:
                session_id = ('antigravity', str(p))

            status, has_valid_json, file_hits = _stream_session_open_hits(
                engine,
                p,
                skill_set,
                chunk_size=chunk_size,
                max_line_bytes=max_line_bytes,
                overlap=overlap,
            )
            if status == 'error':
                unreadable_or_truncated_files += 1
                continue
            if status != 'ok' or not has_valid_json:
                continue
            if is_subagent:
                subagent_files += 1
            else:
                engines[engine] += 1
                valid_top_sessions.add(session_id)

            for kind, key in file_hits:
                target = doc_counts if kind == 'doc' else skill_counts
                if key in target:
                    target[key]['total_reads'] += 1
                    opened_by_target.setdefault((kind, key), set()).add(session_id)

    for (kind, key), sess_ids in opened_by_target.items():
        target = doc_counts if kind == 'doc' else skill_counts
        if key in target:
            target[key]['open_sessions'] = len(sess_ids & valid_top_sessions)

    total_sessions = sum(engines.values())

    def _rate(sessions_cnt: int) -> float:
        return round((sessions_cnt * 100.0 / total_sessions), 1) if total_sessions > 0 else 0.0

    auto_roots = []
    for name in AUTO_INJECTED_ROOT_DOCS:
        fp = wp.workspace_root / name
        exists = False
        size_b = 0
        try:
            st = fp.lstat()
            if stat.S_ISREG(st.st_mode):
                exists = True
                size_b = st.st_size
        except OSError:
            pass
        auto_roots.append({'path': name, 'exists': exists, 'bytes': size_b, 'mode': 'auto-injected'})

    on_demand_out = {
        name: {
            'open_sessions': info['open_sessions'],
            'total_reads': info['total_reads'],
            'open_rate_pct': _rate(info['open_sessions']),
        }
        for name, info in doc_counts.items()
    }
    skills_out = {
        name: {
            'path': skill_paths[name],
            'open_sessions': info['open_sessions'],
            'total_reads': info['total_reads'],
            'open_rate_pct': _rate(info['open_sessions']),
        }
        for name, info in skill_counts.items()
    }
    zero_open_skills = [name for name, info in skills_out.items() if info['total_reads'] == 0]
    if (
        events is not None
        and total_sessions >= MIN_SESSIONS_FOR_ZERO_SKILL
        and unreadable_or_truncated_files == 0
    ):
        for name in zero_open_skills:
            events.append(
                signal(
                    'zero-open-skill',
                    name,
                    'low',
                    '按需 Skill 窗口内零打开',
                    f'近 {window_days} 天 {total_sessions} 个有效会话中 {skill_paths[name]} 打开 0 次',
                    '评估是否合并、精简或归档长期零打开 Skill',
                )
            )

    return {
        'window_days': window_days,
        'scanned_sessions': total_sessions,
        'subagent_files': subagent_files,
        'unreadable_or_truncated_files': unreadable_or_truncated_files,
        'engines': engines,
        'auto_injected_roots': auto_roots,
        'on_demand_docs': on_demand_out,
        'skills': skills_out,
        'zero_open_skills': zero_open_skills,
    }



