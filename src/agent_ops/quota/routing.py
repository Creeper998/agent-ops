"""基于存活引擎拓扑（3-alive / 2-alive / 1-alive / 0-alive）的任务槽位（T1–T7）动态路由。

核心调度不变量：
- 3 活 / 2 活死保“写手（T2/T3）”与“盲审（T4/T5）”跨厂异构；2 活时若主力进入黄区而搭档在绿区，自动对调重活防单家烧穿；
- 1 活自动降级为单仓最多 1 个编码 Worker：常规复审（T5）允许同厂干净会话并打标，高危复审（T4）强制停 Gate；
  若仅存的 1 家也掉入黄区（10%–25%），立即冻结新增 T2/T3 编码；
- 0 活（三家全红）进入休眠态，所有自动化任务跳过零消耗。
"""

from __future__ import annotations

from typing import Any

from .base import UNMETERED_GREEN_SCORE

def effective_score(probe: dict[str, Any]) -> float:
    """Numeric score for comparing remaining headroom; unmetered GREEN ranks below high metered GREEN."""
    if probe["status"] == "RED":
        return -1.0
    rem = probe.get("remaining_percent")
    if rem is None:
        return UNMETERED_GREEN_SCORE if probe["status"] == "GREEN" else 15.0
    return float(rem)


def pick_highest(candidates: list[str], probes: dict[str, dict[str, Any]], prefer_green: bool = True) -> str:
    if prefer_green:
        greens = [e for e in candidates if probes[e]["status"] == "GREEN"]
        if greens:
            candidates = greens
    return max(candidates, key=lambda e: (effective_score(probes[e]), e == "codex", e == "antigravity"))


def resolve_routing(config: dict[str, Any], probes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    active_order = config["active_engines"]
    alive = sorted([e for e in active_order if probes[e]["status"] != "RED"])
    greens = [e for e in alive if probes[e]["status"] == "GREEN"]
    yellows = [e for e in alive if probes[e]["status"] == "YELLOW"]

    warnings: list[str] = []
    constraints: dict[str, Any] = {
        "max_concurrent_coders_per_repo": 3,
        "same_vendor_review": False,
        "t4_high_risk_requires_gate": False,
        "coding_frozen": False,
        "t1_high_allowed": bool(greens),
    }

    if not alive:
        return {
            "combination_id": "none_0",
            "combination_label": "⓪ 三家全红休眠",
            "topology": "0-alive",
            "alive_engines": [],
            "green_engines": [],
            "yellow_engines": [],
            "constraints": {
                "max_concurrent_coders_per_repo": 0,
                "same_vendor_review": False,
                "t4_high_risk_requires_gate": True,
                "coding_frozen": True,
                "t1_high_allowed": False,
            },
            "warnings": ["全部三个主力引擎均在红区或冷却中；所有自动化任务跳过，挂 1 条 Gate 等待重置。"],
            "assignments": {},
        }

    # Match one of the 7 canonical combinations
    combo_id = None
    for cid, cdef in config["combinations"].items():
        if sorted(cdef["alive"]) == alive:
            combo_id = cid
            break
    if combo_id is None:
        raise RuntimeError(f"Unexpected alive engine set: {alive}")

    cdef = config["combinations"][combo_id]
    topology = cdef["topology"]
    raw_roles: dict[str, str] = dict(cdef["roles"])

    # Resolve dynamic placeholders
    resolved_engines: dict[str, str] = {}
    for task_key, target in raw_roles.items():
        if target == "highest_remaining_green":
            resolved_engines[task_key] = pick_highest(alive, probes, prefer_green=True)
        elif target == "highest_remaining":
            resolved_engines[task_key] = pick_highest(alive, probes, prefer_green=True)
        else:
            resolved_engines[task_key] = target

    # Dynamic adjustments by topology & yellow-zone guardrails
    if topology == "3-alive":
        # If preferred engine for a slot is YELLOW while another GREEN engine is available:
        # 1) Keep T2/T3 on a GREEN engine if preferred coder is YELLOW
        if probes[resolved_engines["T2"]]["status"] == "YELLOW" and greens:
            alt_coder = pick_highest(greens, probes, prefer_green=True)
            resolved_engines["T2"] = alt_coder
            resolved_engines["T3"] = alt_coder
            warnings.append(f"3活黄区保护：首选编码引擎进入黄区，T2/T3 自动切至绿区 {alt_coder}")
        # 2) Ensure T4/T5 reviewer is different from T2 coder and prefers GREEN
        coder_eng = resolved_engines["T2"]
        if resolved_engines["T4"] == coder_eng or (
            probes[resolved_engines["T4"]]["status"] == "YELLOW"
            and any(e != coder_eng for e in greens)
        ):
            rev_cands = [e for e in greens if e != coder_eng] or [e for e in alive if e != coder_eng]
            alt_rev = pick_highest(rev_cands, probes, prefer_green=True)
            resolved_engines["T4"] = alt_rev
            resolved_engines["T5"] = alt_rev
            warnings.append(f"3活异构保护：T4/T5 独立复审切换至 {alt_rev}（与编码 {coder_eng} 异构）")
        # 3) T1-high prefers GREEN engine
        if probes[resolved_engines["T1-high"]]["status"] == "YELLOW" and greens:
            alt_t1 = pick_highest(greens, probes, prefer_green=True)
            resolved_engines["T1-high"] = alt_t1
            warnings.append(f"3活保护：T1-high 切换至绿区 {alt_t1}")

    elif topology == "2-alive":
        coder_eng = resolved_engines["T2"]
        rev_eng = resolved_engines["T4"]
        # If coder is YELLOW and reviewer is GREEN, swap so GREEN takes heavy coding and YELLOW stays on review
        if probes[coder_eng]["status"] == "YELLOW" and probes[rev_eng]["status"] == "GREEN":
            coder_eng, rev_eng = rev_eng, coder_eng
            resolved_engines["T2"] = coder_eng
            resolved_engines["T3"] = coder_eng
            resolved_engines["T4"] = rev_eng
            resolved_engines["T5"] = rev_eng
            warnings.append(f"2活黄区保护：编码切给绿区 {coder_eng}，{rev_eng} 保留做跨厂独立复审")
        # If reviewer is YELLOW and coder is GREEN, move T1-medium, T6, T7 to GREEN coder; reserve YELLOW for review
        if probes[rev_eng]["status"] == "YELLOW" and probes[coder_eng]["status"] == "GREEN":
            resolved_engines["T1-medium"] = coder_eng
            resolved_engines["T1-high"] = coder_eng
            resolved_engines["T6"] = coder_eng
            resolved_engines["T7"] = coder_eng
            warnings.append(
                f"2活复审保护：{rev_eng} 进入黄区，T1/T6/T7 挪给绿区 {coder_eng}，{rev_eng} 专留给 T4/T5 独立复审"
            )

    elif topology == "1-alive":
        sole = alive[0]
        constraints["max_concurrent_coders_per_repo"] = config["circuit_breakers"][
            "one_alive_max_concurrent_coders_per_repo"
        ]
        constraints["same_vendor_review"] = True
        constraints["t4_high_risk_requires_gate"] = True
        warnings.append(
            f"1活战时模式（仅剩 {sole}）：单仓最多 1 个编码 Worker；常规复审标注「单引擎同厂复审」；T4 高危改动做完编码与单测后强制停 Gate。"
        )
        if probes[sole]["status"] == "YELLOW":
            constraints["coding_frozen"] = True
            constraints["t1_high_allowed"] = False
            warnings.append(
                f"1活黄区保底线（{sole} 仅剩 {probes[sole]['remaining_percent']}%）：冻结新增 T2/T3 编码任务，仅保留 T1 应急沟通与 T7 轻量巡检。"
            )

    # Materialize exact model & effort for each task key
    assignments: dict[str, dict[str, Any]] = {}
    task_models = config["task_models"]
    for task_key in ("T1-high", "T1-medium", "T2", "T3", "T4", "T5", "T6", "T7"):
        eng = resolved_engines[task_key]
        tier = probes[eng]["status"]
        # Use YELLOW model spec if engine is YELLOW, else GREEN
        spec = task_models[task_key][eng]["YELLOW" if tier == "YELLOW" else "GREEN"]
        blocked = False
        reason = None
        if constraints["coding_frozen"] and task_key in ("T2", "T3"):
            blocked = True
            reason = "1活黄区冻结新增编码，仅留应急与巡检"
        if task_key == "T1-high" and not constraints["t1_high_allowed"]:
            spec = task_models["T1-medium"][eng]["YELLOW"]
            reason = "无绿区引擎，T1-high 自动降档至 medium"
        assignments[task_key] = {
            "task": task_key,
            "description": task_models[task_key]["description"],
            "agent": eng,
            "model": spec["model"],
            "effort": spec["effort"],
            "engine_status": tier,
            "blocked": blocked,
            "note": reason,
        }

    return {
        "combination_id": combo_id,
        "combination_label": cdef["label"],
        "topology": topology,
        "alive_engines": alive,
        "green_engines": greens,
        "yellow_engines": yellows,
        "constraints": constraints,
        "warnings": warnings,
        "assignments": assignments,
    }


def pick_task(
    config: dict[str, Any],
    probes: dict[str, dict[str, Any]],
    routing: dict[str, Any],
    task_key: str,
    exclude: set[str],
) -> dict[str, Any] | None:
    if task_key not in config["task_models"]:
        raise ValueError(f"Unknown task key: {task_key}")
    if routing["topology"] == "0-alive":
        return None
    if not exclude:
        item = routing["assignments"].get(task_key)
        if not item or item.get("blocked"):
            return None
        return item

    # Explicit exclusion (e.g. pick reviewer excluding coder engine)
    alive = [e for e in routing["alive_engines"] if e not in exclude]
    if not alive:
        # Fallback to same-vendor clean session when no other engine is alive
        if task_key in ("T4", "T5") and routing["alive_engines"]:
            item = dict(routing["assignments"][task_key])
            item["same_vendor_fallback"] = True
            if task_key == "T4":
                item["requires_gate"] = True
            return item
        return None

    chosen = pick_highest(alive, probes, prefer_green=True)
    tier = probes[chosen]["status"]
    spec = config["task_models"][task_key][chosen]["YELLOW" if tier == "YELLOW" else "GREEN"]
    if task_key in ("T2", "T3") and routing["constraints"]["coding_frozen"]:
        return None
    return {
        "task": task_key,
        "description": config["task_models"][task_key]["description"],
        "agent": chosen,
        "model": spec["model"],
        "effort": spec["effort"],
        "engine_status": tier,
        "blocked": False,
        "excluded": sorted(exclude),
    }



