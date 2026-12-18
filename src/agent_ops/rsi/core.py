"""RSI 共享规则表与底层原语：高频标签到 L1/L2 动作映射、人工审批敏感词拦截正则、清单跨路径文件锁与原子写。"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from agent_ops.paths import WorkspacePaths

NON_CODE_REPOS = frozenset({"workspace", "project", "docs"})

OPS_PRIORITY_TAGS = {
    "stale-worktree-leak",
    "cron-or-doc-drift",
    "cron-unescaped-percent",
    "cron-minimal-path-blindspot",
    "claude-quota-blindspot",
    "pr-stale-base-no-ci-verify",
    "db-migrate-gate",
    "rule-boundary-friction",
}
OPS_SECTION = ("## [ops-workflow]", "## [ops-workflow] 运维自动化与流程收口")
RELEASE_SECTION = ("## [release-ci]", "## [release-ci] 推前与发布门禁")

TAG_ACTIONS: dict[str, tuple[str, str]] = {
    "pr-stale-base-no-ci-verify": (
        "L1",
        "推分支/提 PR 前必先 git fetch origin main 核验基线（落后先 rebase 解冲突、检查迁移脚本编号撞号并重跑受影响测试）；提 PR/重推后立即 gh pr view --json mergeable,statusCheckRollup 确认 MERGEABLE 且 CI 已启动，绝不对 CONFLICTING 零 CI 的 PR 挂延时回查。",
    ),
    "db-migrate-gate": (
        "L1",
        "合入含数据库迁移脚本（如 db/migrations）的 PR 前，必显式核对 CI 迁移检查并在预发环境先执行 migrate up 验证。",
    ),
    "cron-unescaped-percent": (
        "L1", r"crontab 命令行严禁裸写未转义 %（Vixie cron 会截断为换行致静默失效）；时间戳统一用 date -u -Iseconds 或转义 \%。"
    ),
    "cron-minimal-path-blindspot": (
        "L1",
        "crontab 必显式声明 PATH 覆盖 ~/.local/bin 与 ~/.orca/cli/bin，agent-ops 调用 orca/agy 必走统一路径解析，防极简 PATH=/usr/bin:/bin 静默失明。",
    ),
    "claude-quota-blindspot": (
        "L1",
        "Claude 无百分比快照时勿当满血连续派重 Opus；区分 used 与 remaining，高占用时用 agent-ops quota record-claude 写 .local/claude-rate-limits.json，JSONL 扫描排除 <synthetic> 占位消息。",
    ),
    "stale-worktree-leak": ("L1", "收尾用 orca worktree rm 清理已合并托管 worktree，并用 agent-ops prune --worktrees 兜底巡检。"),
    "cron-or-doc-drift": ("L1", "规范文档、定时任务与实际运行配置发生变更时同步对账，避免静默漂移。"),
    "ts-prepush-miss": (
        "L1",
        "在涉及 Store/类型/对象展开改动的提交前增加增量类型核查，降低 CI TypeScript 首轮失败率。",
    ),
    "missing-schedule-wakeup": (
        "L1",
        "发完远程触发同轮必设追踪（有连接器用事件唤醒；退回 `orca automations create --once --by` 时必配 0 Token shell `--precheck` 未完返非 0 跳过，禁裸起冷启动会话轮询）。",
    ),
    "rgl-layout-edge": (
        "L1",
        "在 config/review-checklist.md 强化 RGL 跨断点/隐藏模块合并/优先级压紧检查，并要求补齐单测。",
    ),
    "overlay-zindex-clip": (
        "L1",
        "在 config/review-checklist.md 强化顶栏/悬浮窗/Popper 层级与顶部安全区跨壳层核验。",
    ),
    "wallet-async-hydrate": (
        "L1",
        "在 config/review-checklist.md 强化异步状态恢复（空值 -> 已初始化）防未保存改动被覆写检查。",
    ),
    "i18n-or-title-violation": (
        "L1",
        "聚焦静态检查未覆盖的 JSX 内联硬编码文案，新增可见文案统一走项目 i18n。",
    ),
    "api-retry-after-cap": (
        "L1",
        "将新客户端冷却回退、上限封顶与非 2xx 错误上下文回归直接补入传输层 Vitest 单测门禁，不回写清单散文。",
    ),
    "fetch-ast-bypass": (
        "L1",
        "在 check-api-boundaries.mjs 等 AST 静态门禁同步覆盖 globalThis/window/self 属性与下标访问及可选链，防止调用形式绕过。",
    ),
    "rule-boundary-friction": (
        "L2",
        "人工审批边界出现高频摩擦，建议提交维护者评估是否微调 AGENTS.md 放权范围（L2 严禁自动改红线）。",
    ),
}

TAG_SECTION_MAP: dict[str, tuple[str, str]] = {
    "cron-unescaped-percent": OPS_SECTION,
    "cron-minimal-path-blindspot": OPS_SECTION,
    "claude-quota-blindspot": OPS_SECTION,
    "stale-worktree-leak": OPS_SECTION,
    "cron-or-doc-drift": OPS_SECTION,
    "rgl-layout-edge": ("## [frontend-layout]", "## [frontend-layout] 布局、响应式与跨屏状态（RGL / Viewport）"),
    "overlay-zindex-clip": ("## [frontend-state]", "## [frontend-state] 异步状态、交互中断与浮层层级"),
    "wallet-async-hydrate": ("## [frontend-state]", "## [frontend-state] 异步状态、交互中断与浮层层级"),
    "i18n-or-title-violation": ("## [frontend-ui]", "## [frontend-ui] 路由隔离、i18n 与 UI 风格底线"),
    "api-retry-after-cap": ("## [frontend-api]", "## [frontend-api] 传输层熔断、错误上下文与响应校验"),
    "fetch-ast-bypass": ("## [frontend-api]", "## [frontend-api] 传输层熔断、错误上下文与响应校验"),
    "ts-prepush-miss": RELEASE_SECTION,
    "missing-schedule-wakeup": RELEASE_SECTION,
    "pr-stale-base-no-ci-verify": RELEASE_SECTION,
    "db-migrate-gate": RELEASE_SECTION,
}

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PROPOSAL_LINE_RE = re.compile(r"^\s*-\s+\*\*\[(L[12])\]\s*(.+?)\*\*([^：:]*)[：:]\s*(.+)$")
ANY_L2_BULLET_RE = re.compile(r"^\s*-\s+.*\[L2\]", re.IGNORECASE)
TAG_EXTRACT_RE = re.compile(r"`([^`\n]+)`")
HIT_COUNT_SUFFIX_RE = re.compile(r"（\s*\d+\s*次\s*）|\(\s*\d+\s*次\s*\)")
TAG_COUNT_PAREN_RE = re.compile(r"([（(]\s*`[^`\n]+`)\s*[，,]\s*\d+\s*次\s*([）)])")
TITLE_PAREN_TAG_RE = re.compile(r"[（(][^）)]*`([^`\n]+)`[^）)]*[）)]\s*$")
TITLE_TRAILING_TAG_RE = re.compile(r"(?:^|\s)`([^`\n]+)`\s*$")
HITS_EXTRACT_RE = re.compile(r"(\d+)\s*次")
TRAILING_AUTO_GATE_RE = re.compile(r"（[^（）]*可自动[^（）]*）\s*$")
HUMAN_APPROVAL_RE = re.compile(
    r"(?:\[L2\]|需\s*人工\s*确认|必须经\s*人工\s*拍板|L2\s*红区|严禁自动改红线|AGENTS\.md\s*放权|人工审批|人工确认|人工拍板)",
    re.IGNORECASE,
)


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _single_line(text: str) -> str:
    return re.sub(r"[\r\n\u2028\u2029]+", " ", str(text)).strip()


def _normalize_tag(value: str) -> str:
    return _single_line(value).replace("`", "").strip().lower()


def _extract_title_tag(title: str) -> str:
    m_paren = TITLE_PAREN_TAG_RE.search(title)
    if m_paren:
        return _normalize_tag(m_paren.group(1))
    stripped = HIT_COUNT_SUFFIX_RE.sub("", title).strip()
    m_trail = TITLE_TRAILING_TAG_RE.search(stripped)
    if m_trail:
        return _normalize_tag(m_trail.group(1))
    return ""


def _normalized_tags(values) -> list[str]:
    tags = (_normalize_tag(value) for value in values if isinstance(value, str))
    return list(dict.fromkeys(tag for tag in tags if tag))


def _has_l2_tag(tag: str, topic: str) -> bool:
    candidates = [tag, *TAG_EXTRACT_RE.findall(topic)]
    return any(TAG_ACTIONS.get(t, ("", ""))[0] == "L2" for t in _normalized_tags(candidates))


def validate_date_str(date_str: str | None) -> str:
    if date_str is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not isinstance(date_str, str) or "\n" in date_str or "\r" in date_str or not DATE_RE.fullmatch(date_str):
        raise ValueError(f"非法日期格式（需严格 YYYY-MM-DD）：{date_str!r}")
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"不存在的日历日期：{date_str!r}") from exc
    return date_str


def _fsync_dir(directory: Path) -> None:
    try:
        dfd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _write_text_atomic(path: Path, text: str, *, preserve_mode: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    orig_mode: int | None = None
    if preserve_mode and path.exists():
        try:
            orig_mode = path.stat().st_mode & 0o777
        except OSError:
            orig_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if orig_mode is not None:
            os.chmod(tmp_name, orig_mode)
        os.replace(tmp_name, path)
        _fsync_dir(path.parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _checklist_lock(paths: WorkspacePaths) -> Iterator[None]:
    lock_file = paths.checklist_lock_file
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


