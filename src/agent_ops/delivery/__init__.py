"""任务绑定的交付质量与 Token 成本对账引擎。

核心归因铁律：
- 绝不凭工作目录（`cwd`）或时间接近度猜测请求归属；仅认经调度绑定核验的会话 turn 或显式白名单请求回执；
- 请求/响应 ID 统一做 SHA-256 单向散列去重（支持同批幂等重投，拒绝跨工单篡改或超 14 天过期重放），不落盘任何提示词正文；
- 四列 Token（`cache_read`、`cache_write`、`new_input`、`output`）严格互斥，`reasoning` 作为 `output` 子集单独校验。
"""
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from agent_ops.commands.health import MAX_ACTIVE_RECORDS, RETENTION_DAYS, parse_iso_ts

from .core import (
    IDENT,
    PHASES,
    REVIEWS,
    TOKEN_FIELDS,
    WRITER_PHASES,
    _replay_archive,
    encode_archived_receipt,
    event_binding_digest,
    identifier,
    integer,
    read_input,
    receipt_matches,
    reconcile_archived_receipt,
    summarize_bucket,
    valid_binding_digests,
    validate_quality,
)
from .report import (
    _active_event_matches,
    _aggregate_archived_task,
    _dedup_old_events,
    _has_ambiguous_pruned_replay,
    _merge_or_conflict_active_event,
    freeze_cost,
    from_provider_log,
    measure,
    metered,
    observe,
    quality_value,
    report_lines,
    review_facts,
    summary,
    task_digest,
)

def usage_event(event, now, opened, closed, *, check_retention=True):
    allowed = {"request", "response", "engine", "session", "version", "model", "phase", "ts", "turn", "dispatch", "native_task", "provider_total", *TOKEN_FIELDS, "reasoning"}
    if not isinstance(event, dict) or event.keys() - allowed:
        raise ValueError("仅接受白名单用量元数据")
    engine = identifier(event.get("engine"))
    aliases = sorted({hashlib.sha256(f"{engine}/{k}/{identifier(event[k])}".encode()).hexdigest()
                      for k in ("request", "response") if k in event})
    ts = parse_iso_ts(str(event.get("ts", "")))
    floor = max(opened, now - timedelta(days=RETENTION_DAYS)) if check_retention else opened
    if not aliases or not ts or not floor <= ts <= min(now, closed):
        raise ValueError("请求标识缺失或事件超出工单/保留窗口")
    phase = event.get("phase")
    if phase not in PHASES:
        raise ValueError("执行阶段无效")
    row = {"session": identifier(event.get("session")), "model": identifier(event["model"]) if event.get("model") else None}
    for field in ("turn","dispatch","native_task"):
        if event.get(field):
            row[field] = identifier(event[field])
    row["version"] = identifier(event["version"]) if event.get("version") else None
    for k in TOKEN_FIELDS + ("reasoning","provider_total"):
        row[k] = integer(event[k]) if event.get(k) is not None else None
    if row["reasoning"] is not None and row["output"] is not None and row["reasoning"] > row["output"]:
        raise ValueError("推理量超过总输出")
    return dict(row, engine=engine, phase=phase, ids=aliases, ts=ts.astimezone(timezone.utc).isoformat())


def store_usage(wp, task, repo, payload, now=None, *, provider=False):
    from . import execution
    now = now or datetime.now(timezone.utc)
    if (payload.get("task"),payload.get("repo")) != (task,repo):
        raise ValueError("批次与事项或仓不符")
    def verified_receipts(prepared):
        batch_data = from_provider_log(wp,payload,prepared) if provider else payload
        if set(batch_data) != {"task","repo","events"}:
            raise ValueError("批次含无效字段")
        batch = batch_data["events"]
        if not isinstance(batch,list) or not 1 <= len(batch) <= 256:
            raise ValueError("每批需要 1–256 个请求")
        aliases = defaultdict(list)
        for event in prepared.events:
            for k in ("request","response"):
                if k in event:
                    aliases[event["engine"],k,event[k]].append(event)
        pending = set()
        for claimed in batch:
            if not isinstance(claimed,dict):
                raise ValueError("无效请求")
            keys = [(claimed.get("engine"),k,identifier(claimed[k])) for k in ("request","response") if k in claimed]
            matches = [e for e in aliases[keys[0]] if all(e.get(k)==v for _,k,v in keys)
                       and e["session"] == claimed.get("session")] if keys else []
            if not matches or any(any(e.get(k) != v for k,v in claimed.items()) for e in matches):
                raise ValueError("请求与已绑定会话的供应商原始计量不符")
            pending.update(keys)
        # Reconcile connected request/response aliases once, outside both writer locks.
        seen_keys, verified = set(), {}
        while pending:
            key = pending.pop()
            seen_keys.add(key)
            for e in aliases[key]:
                verified[id(e)] = e
                for k in ("request","response"):
                    if k in e and (e["engine"],k,e[k]) not in seen_keys:
                        pending.add((e["engine"],k,e[k]))
        return list(verified.values())

    with execution.prepared_task(wp,task,repo,verified_receipts) as (item,_,verified):
        if not item.get("started_at"):
            raise ValueError("缺少该事项的开工绑定")
        count = book_locked(wp, item, verified, now)
        if not count:
            raise ValueError("请求计量冲突，已隔离为未知")
    return count


def book_locked(wp, item, batch, now, issues=None, *, check_retention=True):
    from agent_ops import rsi
    rsi._recover_pending_prune_locked(wp)
    task, repo = item["id"], item["repo"]
    opened = parse_iso_ts(item["started_at"])
    closed = parse_iso_ts(item["updated_at"]) if item["status"] in {"done", "cancelled"} else now
    if not opened or not closed:
        raise ValueError("缺少可信工单时间窗口")
    events = [usage_event(e, now, opened, closed, check_retention=check_retention) for e in batch]
    rows, malformed = rsi.active_metrics(wp)
    if malformed:
        rows.append(dict(kind="malformed-count",count=malformed))
        if issues is not None:
            issues.append("活跃计量含损坏行")
    archive, changed = _replay_archive(wp,now)
    archived_ids = {}
    for summary in archive:
        if "usage_replay" in summary or "usage_tasks" in summary:
            rec_lookup = {}
            for t_owner, t_info in (summary.get("usage_tasks") or {}).items():
                if isinstance(t_info, dict):
                    for rec in t_info.get("receipts") or ():
                        if isinstance(rec, dict):
                            for a in rec.get("ids") or ():
                                rec_lookup[t_owner, a] = rec
            if "usage_replay" in summary:
                for owners in summary["usage_replay"].values():
                    for owner,ids in owners.items():
                        for alias in ids:
                            archived_ids[alias] = (summary, owner, ids, rec_lookup.get((owner, alias)))
            for (t_owner, a), rec in rec_lookup.items():
                archived_ids.setdefault(a, (summary, t_owner, None, rec))
            continue
        # Historical summaries without request fingerprints cannot distinguish owners.
        floor = parse_iso_ts(summary.get("usage_floor") or "")
        if floor and summary.get("usage_floor_utc") is not True:
            archived_at = parse_iso_ts(summary.get("archived_at") or "")
            if archived_at is None:
                raise ValueError("旧归档缺少可信边界")
            floor = max(floor,archived_at)
        if floor and any(parse_iso_ts(e["ts"]) <= floor for e in events):
            raise ValueError("请求已落入旧归档窗口")
    had_archive_conflict = False
    completed_in_archive = 0
    # Propagate alternate IDs even when a replay with a new alias arrives late in the batch.
    def propagate(event, target_digest, ev_repo, ev_task):
        nonlocal changed, had_archive_conflict, completed_in_archive
        matches = [archived_ids[k] for k in event["ids"] if k in archived_ids]
        if not matches:
            return False
        summary, owner, aliases, first_rec = matches[0]
        distinct_recs = {id(m[3]) for m in matches if m[3] is not None}
        owner_mismatch = any(m[1] != target_digest for m in matches)
        rec_conflict = len(distinct_recs) > 1 or owner_mismatch
        if not rec_conflict and first_rec is not None:
            t_info = (summary.get("usage_tasks") or {}).get(owner)
            rec_state = reconcile_archived_receipt(t_info, first_rec, event, ev_repo, ev_task)
            if rec_state == "conflict":
                rec_conflict = True
            elif rec_state == "completed":
                changed = True
                if target_digest == digest:
                    completed_in_archive += 1
        for saved, previous_owner, _, _ in matches:
            if previous_owner != target_digest or rec_conflict:
                affected = {previous_owner, target_digest}
                existing_c = set(saved.get("conflicted_tasks") or ())
                if not affected.issubset(existing_c):
                    saved["conflicted_tasks"] = sorted(affected.union(existing_c))
                    changed = True
                if target_digest == digest:
                    had_archive_conflict = True
        if not rec_conflict and not owner_mismatch:
            for alias in event["ids"]:
                if alias not in archived_ids:
                    if aliases is not None:
                        aliases.append(alias)
                    if first_rec is not None and alias not in first_rec["ids"]:
                        first_rec["ids"].append(alias)
                    archived_ids[alias] = (summary, owner, aliases, first_rec)
                    changed = True
        return True

    digest = task_digest(repo,task)
    pending = events
    cleaned = False
    while archived_ids:
        before = len(archived_ids)
        pending = [event for event in pending if not propagate(event, digest, repo, task)]
        for row in rows:
            existing = row.get("usage_events",[])
            if not existing:
                continue
            active_owner = task_digest(row["repo"],row["task"])
            retained = [e for e in existing if not propagate(e, active_owner, row["repo"], row["task"])]
            if len(retained) < len(existing):
                row["usage_events"] = retained
                cleaned = True
        if len(archived_ids) == before:
            break
    if changed:
        rsi.write_archive(wp,archive)
    if cleaned:
        rows = [r for r in rows if r.get("kind") != "usage" or r.get("usage_events") or r.get("usage_conflicts")]
        rsi._write_text_atomic(wp.metrics_file,"".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows))
    if had_archive_conflict and issues is not None and "请求归属或用量冲突，已隔离" not in issues:
        issues.append("请求归属或用量冲突，已隔离")
    if not pending:
        if had_archive_conflict:
            return 0
        if completed_in_archive:
            return completed_in_archive
        raise ValueError("请求已归档")
    events = pending
    seen = {}
    quarantined = {alias for row in rows for e in row.get("usage_conflicts", []) for alias in e["ids"]}
    for row in rows:
        for e in row.get("usage_events", []):
            for key in e["ids"]:
                seen[key] = (row, e)
    target = next((r for r in rows if r.get("kind") == "usage" and r["task"] == task and r["repo"] == repo), None)
    if target is None:
        target = dict(task=task, repo=repo, kind="usage", ts=now.isoformat(), usage_events=[])
        rows.append(target)
    for event in events:
        poisoned = bool(quarantined.intersection(event["ids"]))
        hits = [seen[k] for k in event["ids"] if k in seen]
        if hits or poisoned:
            owner, old = hits[0] if hits else (target,event)
            if owner is target and old["session"] == event["session"] and old.get("version") is None:
                old["version"] = event.get("version")
            fields = TOKEN_FIELDS + ("engine", "model", "phase", "version", "reasoning", "provider_total")
            is_conflict = (
                poisoned or owner is not target or any(hit[1] is not old for hit in hits)
                or any(old.get(k) is not None and event.get(k) is not None and old[k] != event[k] for k in fields)
            )
            if not is_conflict:
                cand_in = old.get("new_input") if old.get("new_input") is not None else event.get("new_input")
                cand_pt = old.get("provider_total") if old.get("provider_total") is not None else event.get("provider_total")
                cand_out = old.get("output") if old.get("output") is not None else event.get("output")
                cand_cr = old.get("cache_read") if old.get("cache_read") is not None else event.get("cache_read")
                cand_cw = old.get("cache_write") if old.get("cache_write") is not None else event.get("cache_write")
                if cand_in is None and None not in (cand_pt, cand_out, cand_cr, cand_cw):
                    if cand_pt - cand_out - cand_cr - cand_cw < 0:
                        is_conflict = True
                elif None not in (cand_in, cand_pt, cand_out, cand_cr, cand_cw):
                    if cand_pt != cand_in + cand_cr + cand_cw + cand_out:
                        is_conflict = True
            if is_conflict:
                # Both sides came from enrolled sources. Exclude ambiguous facts irrespective of arrival order.
                ids = set(event["ids"])
                affected = [target]
                timestamps = [parse_iso_ts(event["ts"])]
                for conflict_owner, conflict in hits:
                    if conflict in conflict_owner["usage_events"]:
                        conflict_owner["usage_events"].remove(conflict)
                    ids.update(conflict["ids"])
                    timestamps.append(parse_iso_ts(conflict["ts"]))
                    if not any(conflict_owner is r for r in affected):
                        affected.append(conflict_owner)
                for r in affected:
                    conflicts = r.setdefault("usage_conflicts", [])
                    matching = [c for c in conflicts if ids.intersection(c["ids"])]
                    for c in matching:
                        ids.update(c["ids"])
                        timestamps.append(parse_iso_ts(c["ts"]))
                        conflicts.remove(c)
                    conflicts.append({"ids": sorted(ids), "ts": max(timestamps).isoformat()})
                quarantined.update(ids)
                continue
            for k in fields:
                if old.get(k) is None and event.get(k) is not None:
                    old[k] = event[k]
            if old.get("new_input") is None and None not in (
                old.get("provider_total"), old.get("output"), old.get("cache_read"), old.get("cache_write")
            ):
                old["new_input"] = old["provider_total"] - old["output"] - old["cache_read"] - old["cache_write"]
            old["sessions"] = sorted({*old.get("sessions", [old["session"]]), event["session"]})
            if event["session"] < old["session"]:
                # Keep the representative session, dispatch and turn from the same receipt.
                for k in ("session","dispatch","native_task","turn"):
                    if k in event:
                        old[k] = event[k]
            old["ids"] = sorted(set(old["ids"] + event["ids"]))
            event = old
        else:
            if "token_totals" in item:
                raise ValueError("已封存完整用量，拒绝新增请求")
            if len(target["usage_events"]) >= 2048:
                raise ValueError("单事项请求明细上限，成本覆盖不足")
            target["usage_events"].append(event)
        for key in event["ids"]:
            seen[key] = (target, event)
    # Archive per task, measured from the oldest retained request.
    retained = target["usage_events"] + target.get("usage_conflicts", [])
    if not retained:
        return 0
    target["ts"] = min(parse_iso_ts(e["ts"]) for e in retained).astimezone(timezone.utc).isoformat()
    rsi._write_text_atomic(wp.metrics_file, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    rsi._prune_metrics(wp, now, RETENTION_DAYS, MAX_ACTIVE_RECORDS, archive_snapshot=archive)
    incoming_ids = {key for e in events for key in e["ids"]}
    if issues is not None and (had_archive_conflict or incoming_ids.intersection(quarantined)):
        if "请求归属或用量冲突，已隔离" not in issues:
            issues.append("请求归属或用量冲突，已隔离")
    if had_archive_conflict:
        return 0
    return completed_in_archive + len({id(seen[key][1]) for key in incoming_ids - quarantined if key in seen})


def collect_task_locked(wp, item, batch, now, issues):
    """Reconcile full session rescan against unified archived + active receipts without duplication or tearing."""
    from agent_ops import rsi
    rsi._recover_pending_prune_locked(wp)
    opened = parse_iso_ts(str(item.get("started_at") or ""))
    closed = parse_iso_ts(str(item.get("updated_at") or "")) if item.get("status") in {"done", "cancelled"} else now
    if not opened or not closed:
        issues.append("存在归档、归属或时间冲突，本批未确认")
        return None, False
    try:
        validated = [usage_event(e, now, opened, closed, check_retention=False) for e in batch]
    except ValueError:
        issues.append("存在归档、归属或时间冲突，本批未确认")
        return None, False
    deduped, batch_conflict = _dedup_old_events(validated)
    if batch_conflict:
        if "请求归属或用量冲突，已隔离" not in issues:
            issues.append("请求归属或用量冲突，已隔离")
        return None, False

    digest = task_digest(item["repo"], item["id"])
    valid_bindings = valid_binding_digests(item)
    cutoff = now - timedelta(days=RETENTION_DAYS)
    rows_before, malformed_before = rsi.active_metrics(wp)
    if malformed_before and "活跃计量含损坏行" not in issues:
        issues.append("活跃计量含损坏行")
    try:
        archive_init, arch_compacted = _replay_archive(wp, now)
    except ValueError:
        issues.append("存在归档、归属或时间冲突，本批未确认")
        return None, False

    for summary in archive_init:
        if "usage_replay" in summary or "usage_tasks" in summary:
            continue
        floor = parse_iso_ts(summary.get("usage_floor") or "")
        if floor and summary.get("usage_floor_utc") is not True:
            archived_at = parse_iso_ts(summary.get("archived_at") or "")
            if archived_at is None:
                issues.append("存在归档、归属或时间冲突，本批未确认")
                return None, False
            floor = max(floor, archived_at)
        if floor and any(parse_iso_ts(e["ts"]) <= floor for e in deduped):
            issues.append("存在归档、归属或时间冲突，本批未确认")
            return None, False

    init_conflicts = {c for s in archive_init for c in s.get("conflicted_tasks", [])}
    if digest in init_conflicts:
        if arch_compacted:
            rsi.write_archive(wp, archive_init)
        if "请求归属或用量冲突，已隔离" not in issues:
            issues.append("请求归属或用量冲突，已隔离")
        return None, False

    archived_by_alias = {}
    for summary in archive_init:
        for t_owner, t_info in (summary.get("usage_tasks") or {}).items():
            if isinstance(t_info, dict):
                for rec in t_info.get("receipts") or ():
                    if isinstance(rec, dict):
                        for a in rec.get("ids") or ():
                            archived_by_alias[a] = (summary, t_owner, rec)
        for owners in (summary.get("usage_replay") or {}).values():
            for t_owner, ids in owners.items():
                for a in ids:
                    archived_by_alias.setdefault(a, (summary, t_owner, None))

    active_by_alias = {}
    active_quarantined = {a for r in rows_before for c in r.get("usage_conflicts", []) for a in c["ids"]}
    for r in rows_before:
        for e in r.get("usage_events", []):
            for a in e["ids"]:
                active_by_alias[a] = (r, e)

    archive_dirty = arch_compacted
    metrics_dirty = False
    to_book_aliases = set()
    for ev in deduped:
        arch_hits = [archived_by_alias[a] for a in ev["ids"] if a in archived_by_alias]
        if arch_hits:
            distinct_recs = {id(h[2]) for h in arch_hits if h[2] is not None}
            has_conflict = len(distinct_recs) > 1 or any(h[1] != digest for h in arch_hits)
            first_summary, _, first_rec = arch_hits[0]
            if not has_conflict and first_rec is not None:
                t_info = (first_summary.get("usage_tasks") or {}).get(digest)
                rec_state = reconcile_archived_receipt(t_info, first_rec, ev, item["repo"], item["id"])
                if rec_state == "conflict":
                    has_conflict = True
                elif rec_state == "completed":
                    archive_dirty = True
            if has_conflict:
                for saved, prev_owner, _ in arch_hits:
                    affected = {prev_owner, digest}
                    existing_c = set(saved.get("conflicted_tasks") or ())
                    if not affected.issubset(existing_c):
                        saved["conflicted_tasks"] = sorted(affected.union(existing_c))
                        archive_dirty = True
                if archive_dirty:
                    rsi.write_archive(wp, archive_init)
                if "请求归属或用量冲突，已隔离" not in issues:
                    issues.append("请求归属或用量冲突，已隔离")
                return None, False
            if first_rec is not None:
                for a in ev["ids"]:
                    if a not in archived_by_alias:
                        if a not in first_rec["ids"]:
                            first_rec["ids"].append(a)
                        at_dt = parse_iso_ts(ev["ts"]).astimezone(timezone.utc)
                        if "usage_replay" in first_summary and at_dt >= cutoff:
                            bucket = first_summary["usage_replay"].setdefault(at_dt.isoformat(), {}).setdefault(digest, [])
                            if a not in bucket:
                                bucket.append(a)
                                bucket.sort()
                        archived_by_alias[a] = (first_summary, digest, first_rec)
                        archive_dirty = True
            continue

        ev_dt = parse_iso_ts(ev["ts"])
        if ev_dt < cutoff:
            if active_quarantined.intersection(ev["ids"]):
                if archive_dirty:
                    rsi.write_archive(wp, archive_init)
                if "请求归属或用量冲突，已隔离" not in issues:
                    issues.append("请求归属或用量冲突，已隔离")
                return None, False
            act_hits = [active_by_alias[a] for a in ev["ids"] if a in active_by_alias]
            if not act_hits:
                if event_binding_digest(ev) not in valid_bindings or not metered(item, ev):
                    if archive_dirty:
                        rsi.write_archive(wp, archive_init)
                    issues.append("存在归档、归属或时间冲突，本批未确认")
                    return None, False
                if _has_ambiguous_pruned_replay(archive_init, ev_dt):
                    if archive_dirty:
                        rsi.write_archive(wp, archive_init)
                    if "旧归档重放边界不可区分，覆盖未知" not in issues:
                        issues.append("旧归档重放边界不可区分，覆盖未知")
                    return None, False
                to_book_aliases.update(ev["ids"])
                continue
            act_row, act_ev = act_hits[0]
            act_state = (
                "conflict"
                if (act_row.get("repo"), act_row.get("task")) != (item["repo"], item["id"]) or any(h[1] is not act_ev for h in act_hits)
                else _merge_or_conflict_active_event(act_ev, ev)
            )
            if act_state == "conflict":
                ids_c = set(ev["ids"])
                ts_c = [ev_dt]
                target_row = next(
                    (r for r in rows_before if r.get("kind") == "usage" and r.get("repo") == item["repo"] and r.get("task") == item["id"]),
                    None,
                )
                if target_row is None:
                    target_row = dict(task=item["id"], repo=item["repo"], kind="usage", ts=now.isoformat(), usage_events=[])
                    rows_before.append(target_row)
                affected_rows = [target_row]
                for c_owner, c_ev in act_hits:
                    if c_ev in c_owner.get("usage_events", []):
                        c_owner["usage_events"].remove(c_ev)
                    ids_c.update(c_ev["ids"])
                    ts_c.append(parse_iso_ts(c_ev["ts"]))
                    if not any(c_owner is r for r in affected_rows):
                        affected_rows.append(c_owner)
                for r in affected_rows:
                    r.setdefault("usage_conflicts", []).append({"ids": sorted(ids_c), "ts": max(ts_c).isoformat()})
                if malformed_before:
                    rows_before.append(dict(kind="malformed-count", count=malformed_before))
                rsi._write_text_atomic(wp.metrics_file, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows_before))
                if archive_dirty:
                    rsi.write_archive(wp, archive_init)
                if "请求归属或用量冲突，已隔离" not in issues:
                    issues.append("请求归属或用量冲突，已隔离")
                return None, False
            if act_state == "completed":
                metrics_dirty = True
                for a in act_ev["ids"]:
                    active_by_alias[a] = (act_row, act_ev)
        else:
            to_book_aliases.update(ev["ids"])

    if metrics_dirty:
        rows_to_write = list(rows_before)
        if malformed_before:
            rows_to_write.append(dict(kind="malformed-count", count=malformed_before))
        rsi._write_text_atomic(wp.metrics_file, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows_to_write))
    if archive_dirty:
        rsi.write_archive(wp, archive_init)

    if to_book_aliases:
        to_book_raw = [
            raw_ev for raw_ev, val_ev in zip(batch, validated)
            if to_book_aliases.intersection(val_ev["ids"])
        ]
        try:
            book_locked(wp, item, to_book_raw, now, issues=issues, check_retention=False)
        except ValueError as exc:
            if str(exc) != "请求已归档":
                issues.append("存在归档、归属或时间冲突，本批未确认")
                return None, False

    rsi._prune_metrics(wp, now, RETENTION_DAYS, MAX_ACTIVE_RECORDS)

    rows_after, malformed_after, archive_after = rsi.consistent_metrics_snapshot(wp)
    if malformed_after and "活跃计量含损坏行" not in issues:
        issues.append("活跃计量含损坏行")
    if any(r is None for r in archive_after):
        issues.append("存在归档、归属或时间冲突，本批未确认")
        return None, False

    arch_conflicts = {c for s in archive_after if s for c in s.get("conflicted_tasks", [])}
    active_row = next(
        (r for r in rows_after if r.get("kind") == "usage" and r.get("repo") == item["repo"] and r.get("task") == item["id"]),
        None,
    )
    if digest in arch_conflicts or (active_row and active_row.get("usage_conflicts")):
        if "请求归属或用量冲突，已隔离" not in issues:
            issues.append("请求归属或用量冲突，已隔离")
        return None, False

    arch_after = _aggregate_archived_task(archive_after, digest)
    active_evts = [
        e for e in (active_row.get("usage_events", []) if active_row else [])
        if not arch_after["alias_set"].intersection(e.get("ids", []))
    ]
    if any(not metered(item, e) for e in active_evts) or any(event_binding_digest(e) not in valid_bindings for e in deduped):
        issues.append("存在归档、归属或时间冲突，本批未确认")
        return None, False

    post_arch_alias = {a: rec for rec in arch_after["receipts"] for a in rec.get("ids") or ()}
    post_act_alias = {a: e for e in active_evts for a in e.get("ids") or ()}
    matched_arch_ids = set()
    matched_act_ids = set()
    for ev in deduped:
        rec_hits = {id(post_arch_alias[a]): post_arch_alias[a] for a in ev["ids"] if a in post_arch_alias}
        act_hits = {id(post_act_alias[a]): post_act_alias[a] for a in ev["ids"] if a in post_act_alias}
        if rec_hits and act_hits:
            issues.append("存在归档、归属或时间冲突，本批未确认")
            return None, False
        if len(rec_hits) == 1:
            rec_id, rec = next(iter(rec_hits.items()))
            if rec_id in matched_arch_ids or not receipt_matches(rec, ev, strict=True):
                issues.append("存在归档、归属或时间冲突，本批未确认")
                return None, False
            matched_arch_ids.add(rec_id)
        elif len(act_hits) == 1:
            act_id, act_ev = next(iter(act_hits.items()))
            if act_id in matched_act_ids or not _active_event_matches(act_ev, ev):
                issues.append("存在归档、归属或时间冲突，本批未确认")
                return None, False
            matched_act_ids.add(act_id)
        else:
            issues.append("存在归档、归属或时间冲突，本批未确认")
            return None, False

    if not arch_after["bindings"] <= valid_bindings or arch_after["requests"] + len(active_evts) != len(deduped):
        issues.append("存在归档、归属或时间冲突，本批未确认")
        return None, False

    total_count = arch_after["requests"] + len(active_evts)
    missing_fields = (
        (arch_after["requests"] > 0 and not arch_after["complete"])
        or any(not e.get("model") or any(e.get(k) is None for k in TOKEN_FIELDS) for e in active_evts)
    )
    return (total_count if total_count > 0 else None), missing_fields


