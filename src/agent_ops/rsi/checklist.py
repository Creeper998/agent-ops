"""`config/review-checklist.md` 条目命中续命（`rsi hit`）、提案分级校验与 L1 幂等写入。

安全守卫：
写入前同时校验标签表、标题与正文中的人工审批/放权特征词，防止伪装成 `[L1]` 的越权规则混入自动清单；
超出 30 条或 6 KiB 上限时直接计为 `skipped_budget` 拒绝写入，倒逼旧条目向代码 Lint/单测门禁毕业销账。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from agent_ops.paths import WorkspacePaths
from agent_ops.commands.health import (
    CHECKLIST_ITEM_RE,
    MAX_CHECKLIST_BYTES,
    MAX_CHECKLIST_ITEMS,
    extract_checklist_items,
    find_active_graduated_gate_hits,
)
from .core import (
    ANY_L2_BULLET_RE,
    HIT_COUNT_SUFFIX_RE,
    HITS_EXTRACT_RE,
    HUMAN_APPROVAL_RE,
    PROPOSAL_LINE_RE,
    TAG_COUNT_PAREN_RE,
    TAG_SECTION_MAP,
    TRAILING_AUTO_GATE_RE,
    _checklist_lock,
    _extract_title_tag,
    _has_l2_tag,
    _normalize_tag,
    _single_line,
    _write_text_atomic,
    utc_now_iso,
    validate_date_str,
)

def hit_checklist_items(
    keyword: str,
    paths: WorkspacePaths | None = None,
    date_str: str | None = None,
) -> list[str]:
    """Refresh [last:YYYY-MM-DD | hits:N] on matching review-checklist.md items atomically under lock."""
    wp = paths or WorkspacePaths.from_env()
    kw = keyword.strip().lower()
    if not kw:
        return []
    today = validate_date_str(date_str)
    meta_re = re.compile(r"\[last:\d{4}-\d{2}-\d{2}\s*\|\s*hits:(\d+)\]")

    with _checklist_lock(wp):
        if not wp.checklist_file.exists():
            return []
        raw_text = wp.checklist_file.read_text(encoding="utf-8")
        lines = raw_text.split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        updated_lines: list[str] = []
        matched: list[str] = []
        for ln in lines:
            if CHECKLIST_ITEM_RE.match(ln) and kw in ln.lower():
                m = meta_re.search(ln)
                if m:
                    new_hits = int(m.group(1)) + 1
                    new_ln = meta_re.sub(f"[last:{today} | hits:{new_hits}]", ln, count=1)
                    updated_lines.append(new_ln)
                    matched.append(new_ln)
                    continue
            updated_lines.append(ln)

        if matched:
            updated_text = "\n".join(updated_lines) + "\n"
            updated_bytes = len(updated_text.encode("utf-8"))
            if updated_bytes > MAX_CHECKLIST_BYTES:
                raise ValueError(
                    f"更新命中计数后清单将达 {updated_bytes:,}/{MAX_CHECKLIST_BYTES:,} 字节，超出硬预算，请先精简清单"
                )
            _write_text_atomic(wp.checklist_file, updated_text, preserve_mode=True)
        return matched


def _publish_proposals(
    wp: WorkspacePaths,
    *,
    report_md: str,
    structured: list[dict[str, Any]],
    now_dt: datetime,
    days: int,
) -> None:
    payload = {
        "generated_at": utc_now_iso(now_dt),
        "window_days": days,
        "proposals": structured,
    }
    _write_text_atomic(wp.proposals_file, report_md, preserve_mode=True)
    _write_text_atomic(wp.proposals_json_file, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", preserve_mode=True)


def _classify_markdown_proposal_line(raw: str) -> dict[str, Any] | None:
    m = PROPOSAL_LINE_RE.match(raw)
    if not m:
        if ANY_L2_BULLET_RE.match(raw):
            return {
                "level": "L2",
                "kind": "gate",
                "tag": "",
                "hits": 1,
                "topic": _single_line(raw.lstrip(" -*")),
                "body": _single_line(raw.lstrip(" -*")),
            }
        return None

    level = m.group(1)
    topic = _single_line(m.group(2))
    extra_ctx = _single_line(m.group(3))
    raw_body = _single_line(m.group(4))
    full_topic = f"{topic}{extra_ctx}" if extra_ctx else topic

    tag = _extract_title_tag(topic)
    hits_m = HITS_EXTRACT_RE.search(topic)
    hits = int(hits_m.group(1)) if hits_m else 1

    # Strict L2 enforcement: never allow conflicting [L1] tag to override known L2 tags or human-approval text.
    if (
        level == "L2"
        or _has_l2_tag(tag, topic)
        or HUMAN_APPROVAL_RE.search(raw) is not None
    ):
        return {
            "level": "L2",
            "kind": "gate",
            "tag": tag,
            "hits": hits,
            "topic": full_topic,
            "body": raw_body,
        }

    if _is_non_checklist_l1(full_topic):
        return {
            "level": "L1",
            "kind": "scheduling",
            "tag": tag,
            "hits": hits,
            "topic": full_topic,
            "body": TRAILING_AUTO_GATE_RE.sub("", raw_body).strip(),
        }

    # Explicit canonical mapping for CI pass-rate proposal
    if "ci 首轮通过率偏低" in full_topic.lower():
        tag = "ts-prepush-miss"

    return {
        "level": "L1",
        "kind": "checklist",
        "tag": tag,
        "hits": hits,
        "topic": full_topic,
        "body": TRAILING_AUTO_GATE_RE.sub("", raw_body).strip(),
    }



@dataclass(frozen=True)
class ApplyL1Result:
    applied: list[str]
    skipped_duplicate: list[str]
    skipped_budget: list[str]
    skipped_non_checklist: list[str]
    skipped_l2: list[str]
    dry_run: bool
    item_count_after: int
    bytes_after: int


def _is_non_checklist_l1(topic: str) -> bool:
    low = topic.lower()
    return any(
        kw in low
        for kw in (
            "review-checklist.md",
            "托管 worktree 清理",
            "单轮额度超阈值",
            "缓存命中率偏低",
        )
    )


def _infer_section(topic: str, body: str, tag: str) -> tuple[str, str]:
    tag = _normalize_tag(tag)
    if tag in TAG_SECTION_MAP:
        return TAG_SECTION_MAP[tag]
    combined = f"{topic} {body}".lower()
    if any(k in combined for k in ("tsc", "typescript", "ci ", "ci首轮", "ci 首轮", "schedule", "推送")):
        return ("## [release-ci]", "## [release-ci] 推前与发布门禁")
    if any(k in combined for k in ("rgl", "layout", "断点", "溢出", "viewport")):
        return ("## [frontend-layout]", "## [frontend-layout] 布局、响应式与跨屏状态（RGL / Viewport）")
    if any(k in combined for k in ("wallet", "钱包", "popper", "z-index", "悬浮")):
        return ("## [frontend-state]", "## [frontend-state] 钱包状态、交互中断与浮层层级")
    if any(k in combined for k in ("title", "i18n", "tooltip", "样式", "文案")):
        return ("## [frontend-ui]", "## [frontend-ui] 路由隔离、i18n 与 UI 风格底线")
    if any(k in combined for k in ("retry-after", "fetch", "zod", "api", "熔断")):
        return ("## [frontend-api]", "## [frontend-api] 传输层熔断、错误上下文与响应校验")
    return ("## [general-l1]", "## [general-l1] 通用工程防坑")


def _strip_hit_count_suffix(s: str) -> str:
    cleaned = HIT_COUNT_SUFFIX_RE.sub("", s)
    return TAG_COUNT_PAREN_RE.sub(r"\1\2", cleaned).strip()


def _normalize_text(s: str) -> str:
    # Preserve semantic parenthetical qualifiers (e.g. （登录前）vs（登录后）); strip only hit-count suffixes.
    cleaned = _strip_hit_count_suffix(s).replace("`", "").replace("*", "")
    return re.sub(r"[\s，。、：:；;！？!?,.\-]+", "", cleaned).strip().lower()


def _extract_item_title_and_body(line: str) -> tuple[str, str]:
    m = re.search(r"\*\*(.+?)\*\*[：:]\s*(.+)$", line)
    if not m:
        return "", ""
    return _normalize_text(m.group(1)), _normalize_text(m.group(2))


def _extract_item_tag(line: str) -> str:
    m = re.search(r"\*\*(.+?)\*\*[：:]", line)
    if not m:
        return ""
    return _extract_title_tag(m.group(1))


def _checklist_has_duplicate(existing_items: list[str], tag: str, title: str, body: str) -> bool:
    target_tag = _normalize_tag(tag)
    if target_tag:
        for line in existing_items:
            if _extract_item_tag(line) == target_tag:
                return True

    norm_title = _normalize_text(title)
    norm_body = _normalize_text(body)
    for ln in existing_items:
        ex_title, ex_body = _extract_item_title_and_body(ln)
        if norm_title and norm_body and ex_title == norm_title and ex_body == norm_body:
            return True
        if norm_body and ex_body and len(norm_body) >= 12 and norm_body == ex_body:
            return True
    return False


def _insert_into_section(text: str, section_prefix: str, section_header: str, new_line: str) -> str:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    sec_idx = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith(section_prefix):
            sec_idx = i
            break
    if sec_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(section_header)
        lines.append(new_line)
        return "\n".join(lines) + "\n"

    insert_at = sec_idx + 1
    while insert_at < len(lines) and not lines[insert_at].startswith("## "):
        insert_at += 1
    while insert_at > sec_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, new_line)
    return "\n".join(lines) + "\n"


def _load_proposals_for_apply(wp: WorkspacePaths) -> list[dict[str, Any]]:
    """Prefer structured .local/rsi-proposals.json when fresh; fallback to section-scoped Markdown parsing."""
    use_json = False
    if wp.proposals_json_file.exists():
        if not wp.proposals_file.exists():
            use_json = True
        else:
            try:
                use_json = wp.proposals_json_file.stat().st_mtime >= wp.proposals_file.stat().st_mtime
            except OSError:
                use_json = False

    if use_json:
        try:
            data = json.loads(wp.proposals_json_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("proposals"), list):
                return [p for p in data["proposals"] if isinstance(p, dict)]
        except (OSError, json.JSONDecodeError):
            pass

    if not wp.proposals_file.exists():
        return []

    raw_lines = wp.proposals_file.read_text(encoding="utf-8").split("\n")
    # If full report with proposal heading, scan only inside the proposal section to prevent report-body injection.
    section_start = None
    for idx, ln in enumerate(raw_lines):
        if ln.strip().startswith("## 自动提炼改进提案"):
            section_start = idx + 1
            break
    if section_start is not None:
        scan_lines: list[str] = []
        for ln in raw_lines[section_start:]:
            if ln.strip().startswith("## "):
                break
            scan_lines.append(ln)
    else:
        scan_lines = raw_lines

    parsed: list[dict[str, Any]] = []
    for raw in scan_lines:
        item = _classify_markdown_proposal_line(raw)
        if item is not None:
            parsed.append(item)
    return parsed


def apply_l1_proposals(
    *,
    apply: bool = False,
    paths: WorkspacePaths | None = None,
    date_str: str | None = None,
) -> ApplyL1Result:
    """Promote mature [L1] proposals into review-checklist.md under shared file lock
    with exact dedup, 30-item / 6 KiB hard budget enforcement, and strict [L2] exclusion."""
    wp = paths or WorkspacePaths.from_env()
    today = validate_date_str(date_str)

    with _checklist_lock(wp):
        current_text = (
            wp.checklist_file.read_text(encoding="utf-8")
            if wp.checklist_file.exists()
            else "# 工程高频坑检查清单（L1 绿区自进化库）\n"
        )
        proposals = _load_proposals_for_apply(wp)
        if not proposals:
            items_now = extract_checklist_items(current_text)
            return ApplyL1Result(
                applied=[],
                skipped_duplicate=[],
                skipped_budget=[],
                skipped_non_checklist=[],
                skipped_l2=[],
                dry_run=not apply,
                item_count_after=len(items_now),
                bytes_after=len(current_text.encode("utf-8")),
            )

        applied: list[str] = []
        skipped_duplicate: list[str] = []
        skipped_budget: list[str] = []
        skipped_non_checklist: list[str] = []
        skipped_l2: list[str] = []

        working_text = current_text
        gate_status_cache: dict[str, bool | None] = {}
        for prop in proposals:
            level = str(prop.get("level", "L2"))
            kind = str(prop.get("kind", "checklist"))
            tag = _normalize_tag(str(prop.get("tag", "")))
            topic = _single_line(str(prop.get("topic", "")))
            raw_body = _single_line(str(prop.get("body", "")))
            hits = max(1, int(prop.get("hits", 1)))

            # Re-verify L2 boundary unconditionally even on structured JSON input.
            if (
                level != "L1"
                or kind == "gate"
                or _has_l2_tag(tag, topic)
                or HUMAN_APPROVAL_RE.search(f"{topic} {raw_body}") is not None
            ):
                skipped_l2.append(f"{topic}（需人工确认，绝不自动写入）")
                continue

            if kind in ("scheduling", "budget") or _is_non_checklist_l1(topic):
                skipped_non_checklist.append(f"{topic}（调度/元告警类提案，不写入检查清单）")
                continue

            clean_body = TRAILING_AUTO_GATE_RE.sub("", raw_body).strip()
            if "不回写清单" in clean_body:
                skipped_non_checklist.append(f"{topic}（门禁/单测演进类提案，不回写检查清单）")
                continue

            graduated_hits = find_active_graduated_gate_hits(
                f"{topic}：{clean_body}",
                paths=wp,
                rule_status_cache=gate_status_cache,
            )
            if graduated_hits:
                ids = ", ".join(r.rule_id for r in graduated_hits)
                skipped_non_checklist.append(f"{topic}（已由现役代码门禁 {ids} 锁死，跳过回写检查清单）")
                continue

            existing_items = extract_checklist_items(working_text)
            if _checklist_has_duplicate(existing_items, tag, topic, clean_body):
                skipped_duplicate.append(topic)
                continue

            title_base = _strip_hit_count_suffix(topic)
            if tag and tag != _extract_title_tag(title_base):
                title_label = f"{title_base}（`{tag}`）"
            else:
                title_label = title_base
            new_line = f"- [ ] `[last:{today} | hits:{hits}]` **{title_label}**：{clean_body}"
            sec_prefix, sec_header = _infer_section(topic, clean_body, tag)
            candidate_text = _insert_into_section(working_text, sec_prefix, sec_header, new_line)

            cand_items = extract_checklist_items(candidate_text)
            cand_bytes = len(candidate_text.encode("utf-8"))
            if len(cand_items) > MAX_CHECKLIST_ITEMS or cand_bytes > MAX_CHECKLIST_BYTES:
                skipped_budget.append(
                    f"{topic}（写入后将达 {len(cand_items)}/{MAX_CHECKLIST_ITEMS} 条、"
                    f"{cand_bytes:,}/{MAX_CHECKLIST_BYTES:,} 字节，触发硬预算拦截）"
                )
                continue

            working_text = candidate_text
            applied.append(new_line)

        if apply and applied:
            _write_text_atomic(wp.checklist_file, working_text, preserve_mode=True)

        final_items = extract_checklist_items(working_text)
        return ApplyL1Result(
            applied=applied,
            skipped_duplicate=skipped_duplicate,
            skipped_budget=skipped_budget,
            skipped_non_checklist=skipped_non_checklist,
            skipped_l2=skipped_l2,
            dry_run=not apply,
            item_count_after=len(final_items),
            bytes_after=len(working_text.encode("utf-8")),
        )


