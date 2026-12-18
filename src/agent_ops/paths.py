"""工作区路径解析、零配置仓库发现与 GitHub 远端安全提取。

核心不变量：
1. 工作区定位优先级：显式 `--workspace` > `$AGENT_OPS_WORKSPACE` > 从当前目录向上查找
   `config/agent-routing.json`（自动跳过 `agent-ops` 包自身及其独立 worktree 检出，防仓内配置劫持）
   > `<workspace>/agent-ops` 包父目录回退 > 当前目录。`init` 模式禁用向上查找与包父目录回退，确保只初始化目标目录。
2. 零配置与作用域隔离：未配置 `pilot_repos` 或为空数组时，自动发现工作区下 1 至 2 层 Git 仓库并解析 `.git/config`
   中的 GitHub `origin`；一旦显式配置 `pilot_repos`，严格限制在已配置范围内，且所有路径经 `.resolve()` 校验不得越出工作区。
3. 安全读取护栏：拒绝软链 `.git` / `commondir` / `config` 与非常规文件（防 FIFO 阻塞），指针文件限流 4 KiB、
   配置文件限流 256 KiB；URL 解析严格锁定主机名 `github.com`，拦截伪造域名与 `..` 路径段。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
_VALID_GH_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SCP_GITHUB_RE = re.compile(r"^(?:[^@/\s:]+@)?github\.com:([^/\s]+)/([^/\s]+?)/?$")
_GIT_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:[#;].*)?$")
_REMOTE_ORIGIN_SECTION_RE = re.compile(r'^\s*remote\s+"origin"\s*$')
_GIT_URL_KV_RE = re.compile(r"^\s*url\s*=\s*(.+?)\s*$")
_MAX_GIT_CONFIG_BYTES = 256 * 1024
_MAX_GIT_PTR_BYTES = 4096


def _is_agent_ops_package_dir(candidate: Path, pkg: Path) -> bool:
    """判断目录是否为 agent-ops 源码包或其独立 worktree 检出，防止仓内跟踪的 agent-routing.json 劫持工作区发现。"""
    if candidate == pkg:
        return True
    return (candidate / "bin" / "agent-ops").is_file() and (candidate / "src" / "agent_ops" / "paths.py").is_file()


def discover_workspace_root(
    *,
    cwd: Path | None = None,
    package_root: Path | None = None,
    walk_parents: bool = True,
    include_package_parent: bool = True,
) -> Path:
    """按优先级定位工作区根目录：向上查找 config/agent-routing.json -> 包父目录回退 -> 起始目录。"""
    start = (Path(cwd) if cwd is not None else Path.cwd()).resolve()
    pkg = (Path(package_root) if package_root is not None else PACKAGE_ROOT).resolve()
    candidates = (start, *start.parents) if walk_parents else (start,)
    for candidate in candidates:
        if walk_parents and _is_agent_ops_package_dir(candidate, pkg):
            continue
        if (candidate / "config" / "agent-routing.json").is_file():
            return candidate
    if include_package_parent:
        if (pkg.parent / "config" / "agent-routing.json").is_file():
            return pkg.parent
        if walk_parents and start.is_relative_to(pkg):
            return pkg.parent
    return start


def _normalize_github_slug(owner: str, repo: str) -> str | None:
    clean_owner = owner.strip()
    clean_repo = repo.strip().removesuffix(".git")
    for seg in (clean_owner, clean_repo):
        if not seg or seg in (".", "..") or not _VALID_GH_SEG_RE.fullmatch(seg):
            return None
    return f"{clean_owner}/{clean_repo}"


def _parse_github_url(raw_url: str) -> str | None:
    """从 HTTPS/SSH URL 或 SCP 语法（git@github.com:owner/repo.git）严格提取 owner/repo。

    仅接受主机名精确为 github.com 且路径恰好两段的地址，拒绝伪造子域名（如 evilgithub.com）或端口误当 owner。
    """
    url = raw_url.strip()
    if not url:
        return None
    if "://" in url:
        try:
            parsed = urlparse(url)
            _ = parsed.port
        except ValueError:
            return None
        if (parsed.hostname or "").lower() != "github.com":
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) != 2:
            return None
        return _normalize_github_slug(parts[0], parts[1])
    m = _SCP_GITHUB_RE.fullmatch(url)
    if not m:
        return None
    return _normalize_github_slug(m.group(1), m.group(2))


def _read_first_line_bounded(path: Path, max_bytes: int = _MAX_GIT_PTR_BYTES) -> str:
    with path.open("rb") as fh:
        raw = fh.read(max_bytes)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    return lines[0].strip() if lines else ""


def _resolve_git_config_file(repo_dir: Path) -> Path | None:
    """定位仓库的 .git/config 普通文件，兼容常规克隆（.git 目录）与子模块/worktree（.git 指针文件 + commondir）。"""
    git_entry = repo_dir / ".git"
    try:
        if git_entry.is_symlink():
            return None
        if git_entry.is_dir():
            cfg = git_entry / "config"
            return cfg if cfg.is_file() and not cfg.is_symlink() else None
        if not git_entry.is_file():
            return None
        first_line = _read_first_line_bounded(git_entry)
        if not first_line.startswith("gitdir:"):
            return None
        raw_gd = first_line[7:].strip()
        if not raw_gd:
            return None
        gitdir = (Path(raw_gd) if Path(raw_gd).is_absolute() else (repo_dir / raw_gd)).resolve()
        commondir_fp = gitdir / "commondir"
        if commondir_fp.is_file() and not commondir_fp.is_symlink():
            cd_raw = _read_first_line_bounded(commondir_fp)
            if cd_raw:
                gitdir = (Path(cd_raw) if Path(cd_raw).is_absolute() else (gitdir / cd_raw)).resolve()
        cfg = gitdir / "config"
        return cfg if cfg.is_file() and not cfg.is_symlink() else None
    except OSError:
        return None


def _git_origin_github_slug(repo_dir: Path) -> str | None:
    """零子进程逐行扫描 [remote "origin"] 的 url 项，兼容无等号布尔项（如 bare）与重复 fetch 行。"""
    cfg_path = _resolve_git_config_file(repo_dir)
    if cfg_path is None:
        return None
    try:
        with cfg_path.open("rb") as fh:
            text = fh.read(_MAX_GIT_CONFIG_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return None
    in_origin = False
    for line in text.splitlines():
        sec_m = _GIT_SECTION_RE.match(line)
        if sec_m:
            in_origin = bool(_REMOTE_ORIGIN_SECTION_RE.match(sec_m.group(1)))
            continue
        if not in_origin:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", ";")):
            continue
        kv_m = _GIT_URL_KV_RE.match(line)
        if not kv_m:
            continue
        val = kv_m.group(1).strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        slug = _parse_github_url(val)
        if slug:
            return slug
    return None


def _is_executable_file(p: Path) -> bool:
    try:
        st = p.stat()
        return stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o111) and os.access(p, os.X_OK)
    except OSError:
        return False


def resolve_cli_binary(
    name: str,
    home_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    if home_dir is not None and env is None:
        base_home = Path(os.path.abspath(home_dir))
        if name == "orca":
            cand = base_home / ".orca" / "cli" / "bin" / "orca"
            return str(cand) if _is_executable_file(cand) else "orca"
        if name == "agy":
            cand = base_home / ".local" / "bin" / "agy"
            return str(cand) if _is_executable_file(cand) else "agy"
        return name

    eff_env = env if env is not None else os.environ
    path_val = eff_env.get("PATH", "") if env is not None else os.environ.get("PATH")
    base_home = Path(os.path.abspath(home_dir if home_dir is not None else Path.home()))

    def _which(cmd: str) -> str | None:
        if path_val == "":
            return None
        found = shutil.which(cmd, path=path_val)
        if found and _is_executable_file(Path(found)):
            return os.path.abspath(found)
        return None

    if name == "orca":
        env_cmd = eff_env.get("ORCA_CLI_COMMAND", "").strip()
        if env_cmd:
            if "/" in env_cmd:
                p = Path(env_cmd)
                if _is_executable_file(p):
                    return str(p.resolve())
            elif w := _which(env_cmd):
                return w
        if w := _which("orca"):
            return w
        cand = base_home / ".orca" / "cli" / "bin" / "orca"
        if _is_executable_file(cand):
            return str(cand)
        return "orca"
    if name == "agy":
        if w := _which("agy"):
            return w
        cand = base_home / ".local" / "bin" / "agy"
        if _is_executable_file(cand):
            return str(cand)
        return "agy"
    return _which(name) or name


@dataclass(frozen=True)
class WorkspacePaths:
    workspace_root: Path
    package_root: Path
    home_dir: Path

    @classmethod
    def from_env(
        cls,
        workspace_root: Path | str | None = None,
        package_root: Path | str | None = None,
        home_dir: Path | str | None = None,
        *,
        cwd: Path | str | None = None,
        walk_parents: bool = True,
        include_package_parent: bool = True,
    ) -> "WorkspacePaths":
        pkg = Path(package_root or PACKAGE_ROOT).resolve()
        home = Path(home_dir or Path.home()).resolve()
        env_ws = os.environ.get("AGENT_OPS_WORKSPACE", "").strip()
        if workspace_root is not None:
            if isinstance(workspace_root, str):
                cleaned = workspace_root.strip()
                if not cleaned:
                    raise ValueError("workspace_root must not be empty")
                ws = Path(cleaned).resolve()
            else:
                ws = workspace_root.resolve()
        elif env_ws:
            ws = Path(env_ws).resolve()
        else:
            ws = discover_workspace_root(
                cwd=Path(cwd) if cwd is not None else None,
                package_root=pkg,
                walk_parents=walk_parents,
                include_package_parent=include_package_parent,
            )
        return cls(workspace_root=ws, package_root=pkg, home_dir=home)

    def _pilot_repos_config(self) -> list[object]:
        if not self.routing_config.is_file():
            return []
        try:
            data = json.loads(self.routing_config.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        repos = data.get("pilot_repos") if isinstance(data, dict) else None
        return repos if isinstance(repos, list) else []

    def has_configured_pilot_repos(self) -> bool:
        return bool(self._pilot_repos_config())

    def _resolve_configured_repo_rel(self, entry: object) -> str | None:
        if isinstance(entry, str):
            raw = entry.strip()
        elif isinstance(entry, dict):
            raw_path = str(entry.get("path") or "").strip()
            raw = raw_path if raw_path else str(entry.get("name") or "").strip()
        else:
            return None
        if not raw:
            return None
        ws_real = self.workspace_root.resolve()
        pkg_real = self.package_root.resolve()
        p = Path(raw)
        cand = p if p.is_absolute() else (self.workspace_root / p)
        try:
            target = cand.resolve()
        except OSError:
            return None
        if target == ws_real or target == pkg_real or not target.is_relative_to(ws_real):
            return None
        return target.relative_to(ws_real).as_posix()

    def _scan_local_git_repos(self) -> tuple[str, ...]:
        if not self.workspace_root.is_dir():
            return ()
        ws_real = self.workspace_root.resolve()
        pkg_real = self.package_root.resolve()
        found: list[str] = []
        try:
            children = sorted(self.workspace_root.iterdir(), key=lambda p: p.name)
        except OSError:
            return ()
        for child in children:
            if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                continue
            try:
                if child.resolve() == pkg_real:
                    continue
            except OSError:
                continue
            if (child / ".git").exists():
                found.append(child.name)
                continue
            try:
                grands = sorted(child.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for grand in grands:
                if grand.name.startswith(".") or grand.is_symlink() or not grand.is_dir():
                    continue
                try:
                    grand_real = grand.resolve()
                except OSError:
                    continue
                if grand_real == pkg_real or not grand_real.is_relative_to(ws_real):
                    continue
                if (grand / ".git").exists():
                    found.append(f"{child.name}/{grand.name}")
        return tuple(found)

    def local_repos(self) -> tuple[str, ...]:
        """Return workspace-relative repo paths from pilot_repos config, or auto-discover 1-2 deep git repos."""
        entries = self._pilot_repos_config()
        if entries:
            configured: list[str] = []
            for entry in entries:
                rel_str = self._resolve_configured_repo_rel(entry)
                if rel_str and rel_str not in configured:
                    configured.append(rel_str)
            return tuple(configured)
        return self._scan_local_git_repos()

    def github_repos(self) -> tuple[str, ...]:
        """Return owner/repo GitHub slugs from pilot_repos config, falling back to local origin remotes."""
        entries = self._pilot_repos_config()
        if entries:
            configured: list[str] = []
            for entry in entries:
                slug: str | None = None
                if isinstance(entry, dict):
                    raw_gh = str(entry.get("github") or "").strip().strip("/")
                    if "/" in raw_gh:
                        parts = raw_gh.split("/")
                        if len(parts) == 2:
                            slug = _normalize_github_slug(parts[0], parts[1])
                if slug is None:
                    rel = self._resolve_configured_repo_rel(entry)
                    if rel:
                        slug = _git_origin_github_slug(self.workspace_root / rel)
                if slug and slug not in configured:
                    configured.append(slug)
            return tuple(configured)
        discovered: list[str] = []
        for rel in self._scan_local_git_repos():
            slug = _git_origin_github_slug(self.workspace_root / rel)
            if slug and slug not in discovered:
                discovered.append(slug)
        return tuple(discovered)

    @property
    def local_dir(self) -> Path:
        return self.workspace_root / ".local"

    @property
    def signals_baseline_file(self) -> Path:
        return self.local_dir / "signals-baseline.json"

    @property
    def signals_ignore_file(self) -> Path:
        return self.local_dir / "signals-ignore.json"

    @property
    def signals_bundle_file(self) -> Path:
        return self.local_dir / "signals-latest-bundle.md"

    @property
    def signals_bundle_json_file(self) -> Path:
        return self.local_dir / "signals-latest-bundle.json"

    @property
    def signals_lock_file(self) -> Path:
        return self.local_dir / "signals.lock"

    @property
    def config_dir(self) -> Path:
        return self.workspace_root / "config"

    @property
    def routing_config(self) -> Path:
        return self.config_dir / "agent-routing.json"

    @property
    def checklist_file(self) -> Path:
        ws = self.config_dir / "review-checklist.md"
        if ws.exists():
            return ws
        pkg = self.package_root / "config" / "review-checklist.md"
        return pkg if pkg.exists() else ws

    @property
    def cooldown_file(self) -> Path:
        return self.local_dir / "agent-quota-cooldown.json"

    @property
    def claude_rate_limits_file(self) -> Path:
        return self.local_dir / "claude-rate-limits.json"

    @property
    def metrics_file(self) -> Path:
        return self.local_dir / "rsi-metrics.jsonl"

    @property
    def weekly_archive_file(self) -> Path:
        return self.local_dir / "rsi-archive-weekly.jsonl"

    @property
    def proposals_file(self) -> Path:
        return self.local_dir / "rsi-proposals.md"

    @property
    def proposals_json_file(self) -> Path:
        return self.local_dir / "rsi-proposals.json"

    @property
    def checklist_lock_file(self) -> Path:
        # Keyed by resolved checklist path so distinct AGENT_OPS_WORKSPACE values sharing
        # the same review-checklist.md always synchronize on the exact same lock file.
        digest = hashlib.sha256(str(self.checklist_file.resolve()).encode("utf-8")).hexdigest()[:12]
        return self.home_dir / ".cache" / "agent-ops" / f"review-checklist-{digest}.lock"

    @property
    def task_queue_file(self) -> Path:
        return self.local_dir / "task-queue.jsonl"

    @property
    def task_queue_lock_file(self) -> Path:
        return self.local_dir / "task-queue.lock"

    @property
    def task_queue_notify_file(self) -> Path:
        return self.local_dir / "task-queue-notify.json"

    @property
    def audit_report_file(self) -> Path:
        return self.local_dir / "automation-latest-report.md"

    @property
    def root_agents_file(self) -> Path:
        return self.workspace_root / "AGENTS.md"

    @property
    def spec_file(self) -> Path:
        return self.workspace_root / "Agent集群协作规范.md"

    @property
    def task_state_dir(self) -> Path:
        return self.workspace_root / "任务状态"

    @property
    def agent_photo_dir(self) -> Path:
        return self.workspace_root / "Agent-photo"

    @property
    def codex_global_agents(self) -> Path:
        return self.home_dir / ".codex" / "AGENTS.md"

    @property
    def codex_sessions_dir(self) -> Path:
        return self.home_dir / ".codex" / "sessions"

    @property
    def claude_projects_dir(self) -> Path:
        return self.home_dir / ".claude" / "projects"

    @property
    def claude_memory_index(self) -> Path:
        slug = "-" + str(self.workspace_root).strip("/").replace("/", "-")
        return self.claude_projects_dir / slug / "memory" / "MEMORY.md"
