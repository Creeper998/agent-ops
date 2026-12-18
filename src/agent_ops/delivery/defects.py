"""结构化缺陷回执、同根因七天复发判定与 JUnit XML SHA-256 门禁毕业证明核验。

安全边界：所有输入仅接受词表枚举与非敏感标识符，绝不将历史散文拼接进后续 Worker 提示词或作为 shell 命令执行。
"""
import hashlib
import re
from xml.etree import ElementTree
from datetime import datetime, timezone

from .core import WRITER_PHASES, identifier
from agent_ops.commands.health import GRADUATED_GATE_RULES, find_active_graduated_gate_hits, parse_iso_ts

STATES = {"open", "verified", "graduated", "unconfirmed", "environment"}
REVIEW_TOKEN_RE = re.compile(r"(?<![a-z0-9])review(?![a-z0-9])|盲审|复审|独立评审", re.I)
REMEDIATION_RE = re.compile(
    r"整改|修复|修补|修改|解决|处理|闭环|回归|自修|返工|补测|单测|实现|开发|优化|重构|打回"
    r"|(?<![a-z0-9])(?:fix(?:es|ed|ing)?|remediat\w*|address\w*|rework\w*|patch\w*|resolv\w*|implement\w*)(?![a-z0-9])",
    re.I,
)
SCENARIOS = {
    "edit-reopen": "保存编辑后重新打开，核对持久化字段。",
    "payout-tabs-refresh": "在隔离模拟中覆盖两个标签页和在途刷新，断言只发起一次请求。",
    "draft-account": "跨屏后核对同账户草稿，再切换账户验证隔离。",
    "png-export": "同次导出失败合并计数，记录导出结果和运行环境。",
}
MISSES = {"no-match", "not-executed", "weak-assertion"}
FIELDS = {"incident", "domain", "module", "trigger", "root", "miss", "expected", "evidence", "version",
          "status", "scenario", "at", "gate", "prior", "risk", "gate_proof"}


def verified_gate(wp, item, row, *, repaired_at=None):
    """Validate one named passing assertion in a content-addressed local JUnit receipt."""
    digest = row.get("gate_proof", "")
    if not wp or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    from agent_ops.signals import regular_text
    try:
        with regular_text(wp.local_dir / "test-evidence" / (digest + ".xml")) as stream:
            text = stream.read(1048577)
        if (len(text) > 1048576 or hashlib.sha256(text.encode()).hexdigest() != digest
                or "<!DOCTYPE" in text or "<!ENTITY" in text):
            return False
        xml = ElementTree.fromstring(text)
    except (OSError, ValueError, ElementTree.ParseError):
        return False
    suites = [xml] if xml.tag == "testsuite" else xml.findall("./testsuite")
    for suite in suites:
        facts = {p.get("name"):p.get("value") for p in suite.findall("./properties/property")}
        if facts.get("repo") != item["repo"] or facts.get("version") != row["version"]:
            continue
        cases = [case for case in suite.findall("testcase") if case.get("name") == row["gate"]]
        excluded = ("skipped", "error", "failure") if row["status"] == "graduated" else ("skipped", "error")
        if len(cases) != 1 or any(cases[0].find(tag) is not None for tag in excluded):
            continue
        props = {p.get("name"): p.get("value") for p in cases[0].findall("./properties/property")}
        if row["status"] == "open" or repaired_at is not None:
            observed = parse_iso_ts(suite.get("timestamp") or "")
            if (cases[0].find("failure") is None or repaired_at is None or not observed
                    or not repaired_at < observed <= parse_iso_ts(row["at"])):
                continue
        if props.get("incident") == row["incident"] and all(props.get(k) == row[k] for k in ("module","root","trigger","expected")):
            return True
    return False


def record(item, items, raw, now=None, wp=None):
    now = now or datetime.now(timezone.utc)
    if not isinstance(raw, dict) or raw.keys() - FIELDS:
        raise ValueError("缺陷记录只接受结构化标识")
    required = {"incident", "domain", "risk", "module", "trigger", "expected", "evidence", "status", "scenario", "at"}
    if not required <= raw.keys() or raw["status"] not in STATES or raw["scenario"] not in (*SCENARIOS, "other"):
        raise ValueError("缺少缺陷证据、分类或场景")
    at = parse_iso_ts(str(raw["at"]))
    if not at or at > now:
        raise ValueError("缺陷证据时间无效")
    row = {k: identifier(v) for k, v in raw.items() if k != "at"}
    row["at"] = at.astimezone(timezone.utc).isoformat()
    status = row["status"]
    if status not in {"unconfirmed", "environment"} and not {"root", "miss", "version"} <= row.keys():
        raise ValueError("确认缺陷需要根因、遗漏原因和版本")
    if "miss" in row and row["miss"] not in MISSES:
        raise ValueError("遗漏原因无效")
    if status == "graduated" and ("gate" not in row or not verified_gate(wp, item, row)):
        raise ValueError("毕业需要回归门禁证据")
    history = [(i["id"], r) for i in items if i["repo"] == item["repo"] for r in i.get("defects", [])]
    same = [(owner, r) for owner, r in history if row["incident"] == r["incident"]]
    for _, previous in same:
        if all(previous.get(k) == v for k, v in row.items()) and previous.keys() - {"recurrence", "occurred_at","failure_proof_verified"} == row.keys():
            return previous
    if same:
        owner, previous = same[-1]
        transitions = {"open": {"verified"}, "verified": {"graduated"}, "unconfirmed": {"open", "environment"}}
        if (owner != item["id"] or row["status"] not in transitions.get(previous["status"], set())
                or at <= parse_iso_ts(previous["at"]) or any(previous.get(k) and previous[k] != row.get(k)
                    for k in (("root",) if previous["status"] != "unconfirmed" else ()) + ("domain", "module", "scenario", "risk"))):
            raise ValueError("同一故障不可重复计数或跳过验证")
        if status == "graduated" and any(previous.get(k) != row.get(k) for k in ("trigger","expected","version")):
            raise ValueError("毕业断言与已验证修复不符")
        row["recurrence"] = previous.get("recurrence")
        if previous.get("occurred_at"):
            row["occurred_at"] = previous["occurred_at"]
        if previous.get("failure_proof_verified"):
            row["failure_proof_verified"] = True
    else:
        if status == "graduated":
            raise ValueError("尚无已验证修复证据")
        row["recurrence"] = None
    if status == "open" or (not same and status == "verified"):
        occurred = min((parse_iso_ts(r["at"]) for _,r in same), default=at)
        row["occurred_at"] = occurred.isoformat()
        candidates = [r for _, r in history if r["status"] == "verified" and r["incident"] != row["incident"]
                      and r["module"] == row["module"] and r.get("root") == row.get("root")
                      and parse_iso_ts(r["at"]) < occurred]
        row["recurrence"] = None
        if candidates or row.get("prior"):
            prior = next((r for r in candidates if r["incident"] == row.get("prior")), None)
            if (not prior or not row.get("gate") or prior.get("gate_proof") == row.get("gate_proof")
                    or not verified_gate(wp,item,row,repaired_at=parse_iso_ts(prior["at"]))):
                raise ValueError("疑似复发需关联已验证修复、遗漏原因及回归检查")
            row["recurrence"] = row["prior"]
            row["failure_proof_verified"] = True
    if len(item.get("defects", [])) >= 64:
        raise ValueError("事项缺陷证据超过记录上限")
    item.setdefault("defects", []).append(row)
    return row


def add_observation(wp, task, repo, data):
    from agent_ops import queue
    with queue._queue_lock(wp):
        items = queue.read_queue_snapshot(wp)
        item = next((i for i in items if i["id"] == task and i["repo"] == repo), None)
        if not item or item["status"] not in {"running", "blocked", "done"}:
            raise ValueError("缺陷与已启动事项不符")
        record(item, items, data, wp=wp)
        queue._write_items_atomic(wp, items)


def _is_blind_review_item(item):
    if item.get("blind_review") or (item.get("active_phase") or item.get("start_phase")) == "review":
        return True
    domain = str(item.get("domain") or "")
    if REVIEW_TOKEN_RE.search(domain) and not REMEDIATION_RE.search(domain):
        return True
    if item.get("active_phase") in WRITER_PHASES:
        return False
    title = str(item.get("title") or "")
    return bool(REVIEW_TOKEN_RE.search(title) and not REMEDIATION_RE.search(title))


def checks(wp, item, items):
    domain, risk = item.get("domain"), item.get("auth_tier")
    if not domain or _is_blind_review_item(item):
        return []
    latest = {}
    for other in items:
        if other.get("repo") != item.get("repo"):
            continue
        for r in other.get("defects", []):
            if r.get("domain") == domain and r.get("risk") == risk:
                latest[r["incident"]] = r
    result = []
    ranked = sorted(latest.values(), key=lambda r: (bool(r.get("failure_proof_verified")), r["at"]), reverse=True)
    for r in ranked:
        if r["status"] == "graduated" and not verified_gate(wp,item,r):
            pass  # Lost or legacy evidence restores the reminder.
        elif r["status"] not in {"open", "verified"}:
            continue
        check = SCENARIOS.get(r["scenario"])
        if check is None:
            check = f"检查引用 {r['module']}/{r['root']}，触发 {r['trigger']}，断言 {r['expected']}，证据 {r['evidence']}。"
        if check not in result:
            result.append(check)
    # Only emit references to the maintained checklist, never its prose or historic free text.
    if (len(result) < 3 and wp.checklist_file.is_file() and not wp.checklist_file.is_symlink()
            and re.fullmatch(r"[a-z0-9-]{1,64}", domain)):
        section = None
        gate_cache = {}
        for n, line in enumerate(wp.checklist_file.read_text().splitlines(), 1):
            if line.startswith("## "):
                section = line.startswith("## [" + domain + "]")
            elif section and line.startswith("- [ ]"):
                if risk == "B" and not re.search(r"账户|钱包|多签|签名|权限|资金|交易|提款|转账|下单|强平", line):
                    continue
                candidates = tuple(rule for rule in GRADUATED_GATE_RULES if rule.repo == item["repo"] and rule.matches_prose(line))
                if candidates and find_active_graduated_gate_hits(line, wp, candidates, rule_status_cache=gate_cache):
                    continue
                result.append(f"L1 检查项 config/review-checklist.md:{n}")
                if len(result) >= 3:
                    break
    return result[:3]
