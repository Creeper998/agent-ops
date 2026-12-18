"""全工作区防膨胀、32 KiB 规则截断线与门禁毕业（Gate-Graduation）双向审计。

核心防退化机制：
1. 硬体积预算：守住根 `AGENTS.md`（<= 6 KiB）、Codex 全局+根+子仓叠加 `AGENTS.md`（<= 32 KiB 截断上限）、
   Claude `MEMORY.md`（<= 120 行 / 12 KiB）与 `review-checklist.md`（<= 30 条 / 6 KiB）；
2. 门禁毕业双向销账：剥离 JS/TS 注释与 `skip/todo` 假测试并优先读取 `origin/main` 基线，既告警“已由 ESLint/单测锁死却仍在清单重复交 Token 税的冗余条目（[L1]）”，也拦截“代码门禁被注释/改为 warn/删除的退化（[L2]）”。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_ops.commands import worktrees
from agent_ops.paths import WorkspacePaths, resolve_cli_binary

MAX_AGENTS_BYTES = 6 * 1024         # Root AGENTS.md <= 6 KiB (universal charter + on-demand index only)
CODEX_DOC_CAP_BYTES = 32 * 1024     # Codex combined AGENTS.md truncation ceiling (32 KiB)
MAX_CLAUDE_MEMORY_BYTES = 12 * 1024 # Claude MEMORY.md <= 12 KiB
MAX_CLAUDE_MEMORY_LINES = 120       # Claude MEMORY.md <= 120 lines (hard truncation at 200)
MAX_SPEC_BYTES = 30 * 1024          # On-demand spec doc <= 30 KiB
MAX_CHECKLIST_BYTES = 6 * 1024      # 6 KiB (~1.5k tokens max even if read whole)
MAX_CHECKLIST_ITEMS = 30            # Hard cap: 1-in-1-out / graduate to code gates
RETENTION_DAYS = 14                 # Raw metrics kept for 14 days (biweekly)
MAX_ACTIVE_RECORDS = 100            # Hard row cap on active jsonl
STALE_ITEM_DAYS = 14                # Checklist items unhit for >14d flagged for pruning
STALE_TASK_DAYS = 7                 # Non-archived 任务状态 files untouched >7d flagged
MAX_PHOTO_FILES = 30                # Warn if Agent-photo accumulates >30 files
MAX_SESSION_DISK_MIB = 2048         # Warn if any engine session dir exceeds 2 GiB

PILOT_REPOS: tuple[str, ...] = ()

# Retired concepts / closed milestone issues that should not linger in permanent rule files.
# Workspaces may extend this tuple or supply custom rules when auditing legacy docs.
RETIRED_RULE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = ()


JS_FILE_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
TEST_FILE_SUFFIXES = (".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx")
SUITE_SKIP_RE = re.compile(r"\b(?:describe\.(?:skip|todo)|xdescribe)\b")
JS_REGEX_PRECEDING_KEYWORDS = frozenset({
    "return", "throw", "case", "typeof", "void", "delete",
    "in", "of", "instanceof", "new", "yield", "await", "else", "do",
})
_NO_NEXT_TEST_DECL = r"(?:(?!\b(?:it|test|describe)\s*(?:\.\s*\w+|\()|\b(?:xit|xtest|xdescribe)\s*\()[\s\S])"


def strip_js_comments(source: str) -> str:
    """Strip // line comments and /* ... */ block comments while preserving strings and regex literals."""
    out: list[str] = []
    n = len(source)
    i = 0
    can_start_regex = True

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            out.append(" ")
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    i += 2
                    break
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            continue

        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = source[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(source[i + 1])
                    i += 2
                    continue
                i += 1
                if c == quote or c == "\n":
                    break
            can_start_regex = False
            continue

        if ch == "`":
            out.append(ch)
            i += 1
            while i < n:
                c = source[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(source[i + 1])
                    i += 2
                    continue
                i += 1
                if c == "`":
                    break
            can_start_regex = False
            continue

        if ch == "/" and can_start_regex and nxt not in ("", "/", "*", "\n"):
            out.append(ch)
            i += 1
            in_char_class = False
            while i < n:
                c = source[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(source[i + 1])
                    i += 2
                    continue
                i += 1
                if c == "\n":
                    break
                if c == "[" and not in_char_class:
                    in_char_class = True
                elif c == "]" and in_char_class:
                    in_char_class = False
                elif c == "/" and not in_char_class:
                    while i < n and source[i].isalpha():
                        out.append(source[i])
                        i += 1
                    break
            can_start_regex = False
            continue

        if ch.isalnum() or ch in ("_", "$"):
            start = i
            while i < n and (source[i].isalnum() or source[i] in ("_", "$")):
                i += 1
            ident = source[start:i]
            out.append(ident)
            can_start_regex = ident in JS_REGEX_PRECEDING_KEYWORDS
            continue

        out.append(ch)
        i += 1
        if not ch.isspace():
            can_start_regex = ch not in (")", "]")

    return "".join(out)


@dataclass(frozen=True)
class GraduatedGateRule:
    """Declarative mapping between an active mechanical code/test gate and redundant checklist prose."""

    rule_id: str
    description: str
    repo: str
    gate_checks: tuple[tuple[str, re.Pattern[str]], ...]
    checklist_prose_re: re.Pattern[str]
    uncovered_scope_re: re.Pattern[str] | None = None
    forbid_checks: tuple[tuple[str, re.Pattern[str], str], ...] = ()

    def matches_prose(self, text: str) -> bool:
        normalized = text.replace("`", "")
        if self.uncovered_scope_re is not None and self.uncovered_scope_re.search(normalized):
            return False
        return bool(self.checklist_prose_re.search(normalized))


GRADUATED_GATE_RULES: tuple[GraduatedGateRule, ...] = ()

MAX_GATE_FILE_READ_BYTES = 512 * 1024


def _is_repo_present_for_gate_audit(repo_dir: Path) -> bool:
    if not repo_dir.exists() or repo_dir.is_symlink() or not repo_dir.is_dir():
        return False
    markers = (".git", "package.json", "Cargo.toml", "pyproject.toml", "src", "scripts", "eslint.config.mjs")
    return any((repo_dir / m).exists() or (repo_dir / m).is_symlink() for m in markers)


def _read_gate_file_prepared(
    repo_dir: Path,
    repo_root: Path,
    rel_path: str,
    file_cache: dict[tuple[Path, str], tuple[str | None, str | None]],
    git_origin_state: dict[Path, bool],
) -> tuple[str | None, str | None]:
    """Read gate file from `origin/main` when available, falling back to safe working-tree file read.
    JS/TS files have comments stripped before regex checks.
    Returns (prepared_content, error_reason_or_none).
    """
    cache_key = (repo_root, rel_path)
    if cache_key in file_cache:
        return file_cache[cache_key]

    if rel_path.startswith("/") or ".." in Path(rel_path).parts:
        res = (None, "门禁文件非常规或越界软链")
        file_cache[cache_key] = res
        return res

    content: str | None = None
    dot_git = repo_dir / ".git"
    if dot_git.exists() and not dot_git.is_symlink():
        if repo_root not in git_origin_state:
            try:
                rev_proc = subprocess.run(
                    [
                        resolve_cli_binary("git"),
                        "--no-optional-locks",
                        "-C",
                        str(repo_root),
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        "origin/main^{commit}",
                    ],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                git_origin_state[repo_root] = rev_proc.returncode == 0
            except (OSError, subprocess.SubprocessError):
                res = (None, "门禁基线 origin/main 校验失败")
                file_cache[cache_key] = res
                return res

        if git_origin_state[repo_root]:
            try:
                proc = subprocess.run(
                    [
                        resolve_cli_binary("git"),
                        "--no-optional-locks",
                        "-C",
                        str(repo_root),
                        "show",
                        f"origin/main:{rel_path}",
                    ],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                res = (None, "门禁文件读取失败")
                file_cache[cache_key] = res
                return res

            if proc.returncode != 0:
                res = (None, "门禁文件缺失")
                file_cache[cache_key] = res
                return res
            content = proc.stdout[:MAX_GATE_FILE_READ_BYTES].decode("utf-8", errors="ignore")

    if content is None:
        fp = repo_dir / rel_path
        try:
            is_link = fp.is_symlink()
        except OSError:
            is_link = False
        if not fp.exists():
            reason = "门禁文件非常规或越界软链" if is_link else "门禁文件缺失"
            res = (None, reason)
            file_cache[cache_key] = res
            return res
        try:
            resolved_fp = fp.resolve()
            if not resolved_fp.is_file() or not resolved_fp.is_relative_to(repo_root):
                res = (None, "门禁文件非常规或越界软链")
                file_cache[cache_key] = res
                return res
            with resolved_fp.open("rb") as fh:
                content = fh.read(MAX_GATE_FILE_READ_BYTES).decode("utf-8", errors="ignore")
        except OSError:
            res = (None, "门禁文件不可读")
            file_cache[cache_key] = res
            return res

    prepared = strip_js_comments(content) if rel_path.endswith(JS_FILE_SUFFIXES) else content
    res = (prepared, None)
    file_cache[cache_key] = res
    return res


def _verify_single_gate_rule(
    wp: WorkspacePaths,
    rule: GraduatedGateRule,
    *,
    file_cache: dict[tuple[Path, str], tuple[str | None, str | None]] | None = None,
    git_origin_state: dict[Path, bool] | None = None,
) -> tuple[bool | None, list[str]]:
    """Return (True, []) when active, (False, reasons) on regression, or (None, []) when target repo is absent."""
    repo_dir = wp.workspace_root / rule.repo
    if not _is_repo_present_for_gate_audit(repo_dir):
        return None, []
    try:
        repo_root = repo_dir.resolve()
    except OSError:
        return False, [f"`{rule.rule_id}`（`{rule.repo}` 目录解析失败）"]

    f_cache = file_cache if file_cache is not None else {}
    g_state = git_origin_state if git_origin_state is not None else {}

    failures: list[str] = []
    checked_test_files: set[str] = set()
    errored_files: set[str] = set()

    for rel_path, pattern in rule.gate_checks:
        label = f"{rule.repo}/{rel_path}"
        content, err = _read_gate_file_prepared(repo_dir, repo_root, rel_path, f_cache, g_state)
        if err is not None or content is None:
            if rel_path not in errored_files:
                failures.append(f"`{rule.rule_id}`（`{label}` {err or '门禁文件不可读'}）")
                errored_files.add(rel_path)
            continue
        if rel_path.endswith(TEST_FILE_SUFFIXES) and rel_path not in checked_test_files:
            checked_test_files.add(rel_path)
            if SUITE_SKIP_RE.search(content):
                failures.append(f"`{rule.rule_id}`（`{label}` 单测含 describe.skip/xdescribe 跳过）")
        if not pattern.search(content):
            failures.append(f"`{rule.rule_id}`（`{label}` 门禁正则失配）")

    for rel_path, forbid_pat, forbid_reason in rule.forbid_checks:
        if rel_path in errored_files:
            continue
        label = f"{rule.repo}/{rel_path}"
        content, err = _read_gate_file_prepared(repo_dir, repo_root, rel_path, f_cache, g_state)
        if err is None and content is not None and forbid_pat.search(content):
            failures.append(f"`{rule.rule_id}`（`{label}` {forbid_reason}）")

    return (len(failures) == 0), failures


def find_active_graduated_gate_hits(
    text: str,
    paths: WorkspacePaths | None = None,
    rules: tuple[GraduatedGateRule, ...] | None = None,
    *,
    rule_status_cache: dict[str, bool | None] | None = None,
) -> list[GraduatedGateRule]:
    """Return graduated rules whose code gates are currently active and whose prose regex hits `text`."""
    wp = paths or WorkspacePaths.from_env()
    active_rules = GRADUATED_GATE_RULES if rules is None else rules
    f_cache: dict[tuple[Path, str], tuple[str | None, str | None]] = {}
    g_state: dict[Path, bool] = {}
    matched: list[GraduatedGateRule] = []
    for rule in active_rules:
        if rule_status_cache is not None and rule.rule_id in rule_status_cache:
            active = rule_status_cache[rule.rule_id]
        else:
            active, _ = _verify_single_gate_rule(wp, rule, file_cache=f_cache, git_origin_state=g_state)
            if rule_status_cache is not None:
                rule_status_cache[rule.rule_id] = active
        if active is True and rule.matches_prose(text):
            matched.append(rule)
    return matched


def audit_graduated_gate_prose(
    paths: WorkspacePaths | None = None,
    rules: tuple[GraduatedGateRule, ...] | None = None,
) -> tuple[list[str], list[str]]:
    """Bidirectional Gate-Graduation audit:
    1) Active gate + residual checklist prose -> WARN + [L1] graduation proposal.
    2) Declared graduated gate missing or regex mismatch -> WARN + [L2] gate regression alert.
    """
    wp = paths or WorkspacePaths.from_env()
    active_rules = GRADUATED_GATE_RULES if rules is None else rules
    checklist_items: list[str] = []
    if wp.checklist_file.exists():
        try:
            ws_root = wp.workspace_root.resolve()
            pkg_root = wp.package_root.resolve()
            resolved_cl = wp.checklist_file.resolve()
            if resolved_cl.is_file() and (
                resolved_cl.is_relative_to(ws_root) or resolved_cl.is_relative_to(pkg_root)
            ):
                checklist_items = extract_checklist_items(resolved_cl.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            checklist_items = []

    verified_count = 0
    stale_prose_hits: list[str] = []
    regressions: list[str] = []
    f_cache: dict[tuple[Path, str], tuple[str | None, str | None]] = {}
    g_state: dict[Path, bool] = {}

    for rule in active_rules:
        active, failures = _verify_single_gate_rule(wp, rule, file_cache=f_cache, git_origin_state=g_state)
        if active is None:
            continue
        if not active:
            regressions.extend(failures)
            continue
        verified_count += 1
        if any(rule.matches_prose(item) for item in checklist_items):
            unique_paths = list(dict.fromkeys(f"{rule.repo}/{rel}" for rel, _ in rule.gate_checks))
            gate_paths = ", ".join(unique_paths)
            stale_prose_hits.append(f"`{rule.rule_id}`（门禁 `{gate_paths}`）")

    lines: list[str] = []
    proposals: list[str] = []
    if regressions:
        lines.append(
            f"- 门禁毕业销账探针（Gate-Graduation）：**WARN** — 门禁退化 `{len(regressions)}` 处（{'；'.join(regressions)}）"
        )
        proposals.append(
            f"- **[L2] 已毕业代码门禁退化告警（`{len(regressions)}` 处）**：{'；'.join(regressions)}，请核查门禁文件或恢复单测。（需人工确认）"
        )
    if stale_prose_hits:
        lines.append(
            f"- 门禁毕业销账探针（Gate-Graduation）：**WARN** — `{len(stale_prose_hits)}` 项已由代码门禁锁死，建议从 review-checklist 毕业销账（{'；'.join(stale_prose_hits)}）"
        )
        proposals.append(
            f"- **[L1] `review-checklist.md` 门禁毕业销账（{len(stale_prose_hits)} 项）**：{'；'.join(stale_prose_hits)} 已由代码门禁锁死，建议从 review-checklist 毕业销账。"
        )
    if not regressions and not stale_prose_hits and verified_count > 0:
        lines.append(
            f"- 门禁毕业销账探针（Gate-Graduation）：已核验 `{verified_count}` 项现役门禁，清单零重复交税（OK）"
        )
    return lines, proposals


def _subrepo_agents_targets(wp: WorkspacePaths) -> list[tuple[str, Path]]:
    """Collect <repo>/AGENTS.md across configured repos, or auto-discovered 1-2 deep subdirs when unconfigured."""
    seen: set[str] = set()
    targets: list[tuple[str, Path]] = []
    ws_real = wp.workspace_root.resolve()
    pkg_real = wp.package_root.resolve()

    def _add(rel: str, fp: Path) -> None:
        if rel in seen:
            return
        try:
            if fp.is_symlink() or not fp.is_file():
                return
            resolved = fp.resolve()
        except OSError:
            return
        if not resolved.is_relative_to(ws_real):
            return
        seen.add(rel)
        targets.append((rel, fp))

    for repo in wp.local_repos():
        _add(repo, wp.workspace_root / repo / "AGENTS.md")

    if not wp.has_configured_pilot_repos() and wp.workspace_root.is_dir():
        try:
            children = sorted(wp.workspace_root.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for child in children:
            if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                continue
            try:
                if child.resolve() == pkg_real:
                    continue
            except OSError:
                continue
            _add(child.name, child / "AGENTS.md")
            try:
                grands = sorted(child.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for grand in grands:
                if grand.name.startswith(".") or grand.is_symlink() or not grand.is_dir():
                    continue
                try:
                    if grand.resolve() == pkg_real:
                        continue
                except OSError:
                    continue
                _add(f"{child.name}/{grand.name}", grand / "AGENTS.md")
    return targets


def audit_stale_rule_refs(paths: WorkspacePaths | None = None) -> list[str]:
    """Scan core permanent rule files for retired terms, closed milestone refs, or stale personnel notes."""
    wp = paths or WorkspacePaths.from_env()
    targets = [
        ("AGENTS.md", wp.root_agents_file),
        ("CLAUDE.md", wp.workspace_root / "CLAUDE.md"),
        ("Agent集群协作规范.md", wp.spec_file),
        ("本地运维手册.md", wp.workspace_root / "本地运维手册.md"),
        *((f"{rel}/AGENTS.md", fp) for rel, fp in _subrepo_agents_targets(wp)),
    ]
    hits: list[str] = []
    for label, fp in targets:
        if not fp.exists():
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        for desc, pat in RETIRED_RULE_PATTERNS:
            if pat.search(text):
                hits.append(f"`{label}` 含过时表述：{desc}")
    return hits


CHECKLIST_ITEM_RE = re.compile(r"^\s*-\s+\[[ xX]\]")


def extract_checklist_items(text: str) -> list[str]:
    """Return all checklist task lines (`- [ ]`, `- [x]`, `- [X]`) using physical newlines."""
    return [ln for ln in text.split("\n") if CHECKLIST_ITEM_RE.match(ln)]


def parse_iso_ts(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def audit_file_budgets(
    paths: WorkspacePaths | None = None,
    now: datetime | None = None,
) -> tuple[list[str], list[str]]:
    """Inspect workspace rules, memory, checklist, state files, photos, and logs against hard budgets."""
    wp = paths or WorkspacePaths.from_env()
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    health_lines: list[str] = []
    budget_proposals: list[str] = []

    root_agents_b = wp.root_agents_file.stat().st_size if wp.root_agents_file.exists() else 0
    global_codex_b = wp.codex_global_agents.stat().st_size if wp.codex_global_agents.exists() else 0

    if wp.root_agents_file.exists():
        status = "OK" if root_agents_b <= MAX_AGENTS_BYTES else "OVER"
        health_lines.append(
            f"- 根 `AGENTS.md`：`{root_agents_b:,}` / `{MAX_AGENTS_BYTES:,}` 字节（`{root_agents_b * 100 / MAX_AGENTS_BYTES:.0f}%`，{status}）"
        )
        if root_agents_b > MAX_AGENTS_BYTES:
            budget_proposals.append(
                f"- **[L2] 根 `AGENTS.md` 超预算（`{root_agents_b:,}` > `{MAX_AGENTS_BYTES:,}` 字节）**：需压缩重复规则，防止每次对话加载浪费 Token。（L2 需人工确认）"
            )

    over_cap: list[str] = []
    for repo, sub_agents in _subrepo_agents_targets(wp):
        combined = global_codex_b + root_agents_b + sub_agents.stat().st_size
        if combined > CODEX_DOC_CAP_BYTES:
            over_cap.append(f"`{repo}`（叠加 `{combined:,}` B > 32 KiB 截断线）")
    if over_cap:
        health_lines.append(f"- 子仓叠加 `AGENTS.md` 截断检查：**OVER** — {'、'.join(over_cap)}")
        budget_proposals.append(
            f"- **[L2] 子仓 `AGENTS.md` 叠加超过 Codex 32 KiB 上限**：{'、'.join(over_cap)}，末尾规则会被静默截断，建议外移历史记录压缩体积。（需人工确认）"
        )
    else:
        health_lines.append("- 子仓叠加 `AGENTS.md` 截断检查：全部 <= 32 KiB（OK）")

    if wp.claude_memory_index.exists():
        mem_text = wp.claude_memory_index.read_text(encoding="utf-8", errors="ignore")
        mem_b = len(mem_text.encode("utf-8"))
        mem_l = len(mem_text.splitlines())
        mem_dir = wp.claude_memory_index.parent
        mem_files = [p for p in mem_dir.glob("*.md") if p.name != "MEMORY.md"]
        stale_mem = sum(1 for p in mem_files if (now_ts - p.stat().st_mtime) / 86400 > STALE_ITEM_DAYS)
        status = "OK" if (mem_b <= MAX_CLAUDE_MEMORY_BYTES and mem_l <= MAX_CLAUDE_MEMORY_LINES) else "OVER"
        health_lines.append(
            f"- Claude `MEMORY.md`：`{mem_l}` / `{MAX_CLAUDE_MEMORY_LINES}` 行，`{mem_b:,}` / `{MAX_CLAUDE_MEMORY_BYTES:,}` 字节，目录共 `{len(mem_files)}` 篇（超 {STALE_ITEM_DAYS} 天 `{stale_mem}` 篇，{status}）"
        )
        if status == "OVER":
            budget_proposals.append(
                f"- **[L2] Claude `MEMORY.md` 爆仓（{mem_l} 行 / {mem_b:,} 字节，已逼近 200 行截断线）**：每次 Claude 会话自动注入 ~1 万 Token 且含过期/冲突旧规，建议按 14 天窗口裁剪归档。（需人工确认）"
            )

    if wp.spec_file.exists():
        sb = wp.spec_file.stat().st_size
        status = "OK" if sb <= MAX_SPEC_BYTES else "OVER"
        health_lines.append(f"- `Agent集群协作规范.md`（按需加载）：`{sb:,}` / `{MAX_SPEC_BYTES:,}` 字节（{status}）")

    if wp.checklist_file.exists():
        text = wp.checklist_file.read_text(encoding="utf-8")
        b = len(text.encode("utf-8"))
        items = extract_checklist_items(text)
        stale_cutoff = now_dt - timedelta(days=STALE_ITEM_DAYS)
        stale_count = 0
        for ln in items:
            m = re.search(r"last:(\d{4}-\d{2}-\d{2})", ln)
            if m:
                dt = parse_iso_ts(m.group(1) + "T00:00:00Z")
                if dt and dt < stale_cutoff:
                    stale_count += 1
        status = "OK" if (b <= MAX_CHECKLIST_BYTES and len(items) <= MAX_CHECKLIST_ITEMS) else "OVER"
        health_lines.append(
            f"- `config/review-checklist.md`：`{len(items)}` / `{MAX_CHECKLIST_ITEMS}` 条，`{b:,}` / `{MAX_CHECKLIST_BYTES:,}` 字节，超 {STALE_ITEM_DAYS} 天零复发 `{stale_count}` 条（{status}）"
        )
        if b > MAX_CHECKLIST_BYTES or len(items) > MAX_CHECKLIST_ITEMS:
            budget_proposals.append(
                f"- **[L1] `review-checklist.md` 超预算（{len(items)} 条 / {b:,} 字节）**：请合并同义条目、将已入单测/ESLint 的项毕业删除，保持 <= {MAX_CHECKLIST_ITEMS} 条。"
            )
        if stale_count > 0:
            budget_proposals.append(
                f"- **[L1] `review-checklist.md` 有 `{stale_count}` 条超过 {STALE_ITEM_DAYS} 天未复发**：建议复核是否已固化为代码门禁并淘汰，避免无效 Token 占用。"
            )

    if wp.metrics_file.exists():
        b = wp.metrics_file.stat().st_size
        with wp.metrics_file.open("rb") as stream:
            n = sum(1 for line in stream if line.strip())
        health_lines.append(
            f"- `.local/rsi-metrics.jsonl`（不进 LLM 上下文）：`{n}` / `{MAX_ACTIVE_RECORDS}` 条，`{b:,}` 字节（保留近 {RETENTION_DAYS} 天，超期自动按周归档）"
        )

    if wp.task_state_dir.exists():
        active_tasks = [
            p for p in wp.task_state_dir.rglob("*.md")
            if "归档" not in p.parts and "参考" not in p.parts
        ]
        stale_7d = [p for p in active_tasks if (now_ts - p.stat().st_mtime) / 86400 > STALE_TASK_DAYS]
        stale_14d = [p for p in active_tasks if (now_ts - p.stat().st_mtime) / 86400 > STALE_ITEM_DAYS]
        status = "OK" if len(stale_7d) == 0 else "WARN"
        health_lines.append(
            f"- `任务状态/`（活跃区）：共 `{len(active_tasks)}` 篇，超 {STALE_TASK_DAYS} 天未更新 `{len(stale_7d)}` 篇（超 {STALE_ITEM_DAYS} 天 `{len(stale_14d)}` 篇，{status}）"
        )
        if len(stale_7d) >= 5:
            budget_proposals.append(
                f"- **[L2] `任务状态/` 有 `{len(stale_7d)}` 篇超 {STALE_TASK_DAYS} 天未动**：建议每周将已完成项迁入 `归档/` 或删除，避免检索误读过时状态。（需人工确认）"
            )

    if wp.agent_photo_dir.exists():
        photo_files = [p for p in wp.agent_photo_dir.rglob("*") if p.is_file()]
        photo_mib = sum(p.stat().st_size for p in photo_files) / (1024 * 1024)
        status = "OK" if len(photo_files) <= MAX_PHOTO_FILES else "WARN"
        health_lines.append(f"- `Agent-photo/`：`{len(photo_files)}` 个文件（`{photo_mib:.1f} MiB`，{status}）")
        if len(photo_files) > MAX_PHOTO_FILES:
            budget_proposals.append(
                f"- **[L2] `Agent-photo/` 积压 `{len(photo_files)}` 张历史截图（`{photo_mib:.1f} MiB`）**：建议清理已结束任务的旧截图。（需人工确认）"
            )

    codex_sess_mib = _dir_size_bytes(wp.codex_sessions_dir) / (1024 * 1024)
    claude_proj_mib = _dir_size_bytes(wp.claude_projects_dir) / (1024 * 1024)
    if codex_sess_mib > MAX_SESSION_DISK_MIB or claude_proj_mib > MAX_SESSION_DISK_MIB:
        health_lines.append(
            f"- 本地会话日志体积：Codex `{codex_sess_mib / 1024:.2f} GiB`，Claude `{claude_proj_mib / 1024:.2f} GiB`（WARN，超 2 GiB）"
        )
        budget_proposals.append(
            f"- **[L2] 引擎历史会话日志占盘较大（Codex `{codex_sess_mib / 1024:.2f} GiB`）**：可运行 `agent-ops prune --apply` 清理超 14 天日志。（需人工确认）"
        )
    else:
        health_lines.append(
            f"- 本地会话日志体积：Codex `{codex_sess_mib / 1024:.2f} GiB`，Claude `{claude_proj_mib / 1024:.2f} GiB`（OK）"
        )

    stale_refs = audit_stale_rule_refs(wp)
    if stale_refs:
        health_lines.append(f"- 规则文档过时条目扫描：**WARN**（命中 `{len(stale_refs)}` 处：{'；'.join(stale_refs)}）")
        budget_proposals.append(
            f"- **[L2] 规则文档残留 `{len(stale_refs)}` 处已退役/过时条目**（{'；'.join(stale_refs)}）：建议清理为长期原则，避免误导新会话。（需人工确认）"
        )
    else:
        health_lines.append("- 规则文档过时条目扫描：0 处已退役/过时表述（OK）")

    gate_lines, gate_proposals = audit_graduated_gate_prose(wp)
    health_lines.extend(gate_lines)
    budget_proposals.extend(gate_proposals)

    findings = worktrees.scan_worktrees(wp, wp.local_repos(), now=now_ts, audit_unmanaged=True)
    eligible = [item for item in findings if item.reason == "eligible"]
    if eligible:
        health_lines.append(f"- 托管 worktree 有 {len(eligible)} 个已合并残留（WARN）")
        budget_proposals.append("- **[L1] 托管 worktree 清理**：运行 `agent-ops prune --worktrees --apply` 清理已核验残留。")
    else:
        health_lines.append(f"- 仓库附属 worktree 巡检：共 {len(findings)} 项，可自动清理 0 项。")
    for item in findings:
        if item.stale:
            health_lines.append(f"- worktree `{item.path}` 超过 7 天未动（WARN，{item.reason}），不可自动删除，请人工核查。")
        elif item.reason in {"inventory-error", "unknown-id", "active-agent-or-unknown"}:
            health_lines.append(f"- worktree `{item.path}` 跳过（{item.reason}）")
    return (health_lines, budget_proposals)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Workspace anti-bloat and staleness budget audit")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if any OVER budget violation is found")
    args = parser.parse_args(argv)
    health_lines, proposals = audit_file_budgets()
    print("# 工作区防膨胀与防过时体检\n")
    for ln in health_lines:
        print(ln)
    if proposals:
        print("\n## 建议动作\n")
        for p in proposals:
            print(p)
    has_over = any("OVER" in ln for ln in health_lines)
    return 1 if (args.strict and has_over) else 0
