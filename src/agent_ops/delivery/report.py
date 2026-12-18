"""多维交付质量与成本聚合报表：按仓库/模型/风险/规模/类型统计首审通过率、CI 一次通过率、七天复发率及 Token 中位数/P90。"""

from __future__ import annotations

from agent_ops.commands.health import RETENTION_DAYS, parse_iso_ts

import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from .core import (
    COUNTS,
    DIMENSIONS,
    REVIEWS,
    TOKEN_FIELDS,
    WRITER_PHASES,
    _checked_archive,
    binding_digest,
    event_binding_digest,
    identifier,
    merge_bucket_summaries,
    summarize_bucket,
    unknown_bucket,
    valid_binding_digests,
    validate_quality,
)

def _aggregate_archived_task(archive_rows, digest):
    requests = 0
    complete = True
    totals = {k: 0 for k in TOKEN_FIELDS}
    models = set()
    versions = set()
    bindings = set()
    receipts = []
    alias_set = set()
    has_model_phases = True
    by_mod_ph = defaultdict(lambda: defaultdict(list))
    for summary in archive_rows:
        if summary is None:
            continue
        for owners in (summary.get("usage_replay") or {}).values():
            if isinstance(owners, dict):
                alias_set.update(a for a in (owners.get(digest) or ()) if isinstance(a, str))
        info = (summary.get("usage_tasks") or {}).get(digest)
        if not isinstance(info, dict):
            continue
        reqs = info.get("requests", 0)
        requests += reqs
        if not info.get("complete"):
            complete = False
        row_totals = info.get("totals") or {}
        for k in TOKEN_FIELDS:
            val = row_totals.get(k, 0)
            totals[k] += val if type(val) is int and val >= 0 else 0
        row_models = [m for m in info.get("models", []) if isinstance(m, str) and "/" in m]
        models.update(row_models)
        versions.update(v for v in info.get("versions", []) if isinstance(v, str))
        bindings.update(b for b in info.get("bindings", []) if isinstance(b, str))
        for r in info["receipts"] if reqs else ():
            receipts.append(r)
            alias_set.update(r["ids"])
        mp = info.get("model_phases")
        if isinstance(mp, dict) and mp:
            for m_k, phs in mp.items():
                if isinstance(phs, dict):
                    for ph_k, bkt in phs.items():
                        if isinstance(bkt, dict):
                            by_mod_ph[m_k][ph_k].append(bkt)
        elif reqs > 0:
            has_model_phases = False
            if info.get("complete"):
                u_m = row_models[0] if len(row_models) == 1 else "unknown"
                u_bkt = {
                    k: {"known": (row_totals.get(k, 0) if type(row_totals.get(k, 0)) is int and row_totals.get(k, 0) >= 0 else 0), "missing": 0}
                    for k in TOKEN_FIELDS
                }
                u_bkt["total"] = {"known": sum(u_bkt[k]["known"] for k in TOKEN_FIELDS), "missing": 0}
                by_mod_ph[u_m]["unknown"].append(u_bkt)
            else:
                by_mod_ph["unknown"]["unknown"].append(unknown_bucket(reqs))
    merged_mp = {
        m_k: {ph_k: merge_bucket_summaries(bkts) for ph_k, bkts in sorted(phs.items())}
        for m_k, phs in sorted(by_mod_ph.items())
    }
    return dict(requests=requests, complete=complete, totals=totals,
                models=sorted(models), versions=sorted(versions), bindings=bindings,
                receipts=receipts, alias_set=alias_set,
                has_model_phases=has_model_phases, model_phases=merged_mp)


def _dedup_old_events(events):
    """Deduplicate archived/pre-retention events across sessions by alias; return (unique_events, had_conflict)."""
    seen = {}
    unique = []
    fields = TOKEN_FIELDS + ("engine", "model", "phase", "version", "reasoning", "provider_total")
    for ev in events:
        hits = [seen[k] for k in ev["ids"] if k in seen]
        if not hits:
            copy = dict(ev)
            unique.append(copy)
            for k in copy["ids"]:
                seen[k] = copy
            continue
        old = hits[0]
        if old["session"] == ev["session"] and old.get("version") is None:
            old["version"] = ev.get("version")
        if any(h is not old for h in hits) or any(
            old.get(k) is not None and ev.get(k) is not None and old[k] != ev[k] for k in fields
        ):
            return [], True
        cand_in = old.get("new_input") if old.get("new_input") is not None else ev.get("new_input")
        cand_pt = old.get("provider_total") if old.get("provider_total") is not None else ev.get("provider_total")
        cand_out = old.get("output") if old.get("output") is not None else ev.get("output")
        cand_cr = old.get("cache_read") if old.get("cache_read") is not None else ev.get("cache_read")
        cand_cw = old.get("cache_write") if old.get("cache_write") is not None else ev.get("cache_write")
        if cand_in is None and None not in (cand_pt, cand_out, cand_cr, cand_cw):
            if cand_pt - cand_out - cand_cr - cand_cw < 0:
                return [], True
        elif None not in (cand_in, cand_pt, cand_out, cand_cr, cand_cw):
            if cand_pt != cand_in + cand_cr + cand_cw + cand_out:
                return [], True
        for k in fields:
            if old.get(k) is None and ev.get(k) is not None:
                old[k] = ev[k]
        if old.get("new_input") is None and None not in (
            old.get("provider_total"), old.get("output"), old.get("cache_read"), old.get("cache_write")
        ):
            old["new_input"] = old["provider_total"] - old["output"] - old["cache_read"] - old["cache_write"]
        if ev["session"] < old["session"]:
            for k in ("session", "dispatch", "native_task", "turn"):
                if k in ev:
                    old[k] = ev[k]
        old["ids"] = sorted(set(old["ids"] + ev["ids"]))
        for k in old["ids"]:
            seen[k] = old
    return unique, False


def _active_event_matches(active_ev, candidate_ev):
    fields = TOKEN_FIELDS + ("engine", "model", "phase", "version", "reasoning")
    if all(candidate_ev.get(k) is not None for k in ("native_task", "dispatch", "turn", "version")):
        if event_binding_digest(active_ev) != event_binding_digest(candidate_ev):
            return False
    return all(candidate_ev.get(k) is None or active_ev.get(k) == candidate_ev.get(k) for k in fields)


def _merge_or_conflict_active_event(active_ev, candidate_ev):
    if active_ev.get("session") == candidate_ev.get("session"):
        for bk in ("native_task", "dispatch", "turn"):
            if active_ev.get(bk) is not None and candidate_ev.get(bk) is not None and active_ev[bk] != candidate_ev[bk]:
                return "conflict"
    fields = TOKEN_FIELDS + ("engine", "model", "phase", "version", "reasoning", "provider_total")
    if any(active_ev.get(k) is not None and candidate_ev.get(k) is not None and active_ev[k] != candidate_ev[k] for k in fields):
        return "conflict"
    cand_in = active_ev.get("new_input") if active_ev.get("new_input") is not None else candidate_ev.get("new_input")
    cand_pt = active_ev.get("provider_total") if active_ev.get("provider_total") is not None else candidate_ev.get("provider_total")
    cand_out = active_ev.get("output") if active_ev.get("output") is not None else candidate_ev.get("output")
    cand_cr = active_ev.get("cache_read") if active_ev.get("cache_read") is not None else candidate_ev.get("cache_read")
    cand_cw = active_ev.get("cache_write") if active_ev.get("cache_write") is not None else candidate_ev.get("cache_write")
    if cand_in is None and None not in (cand_pt, cand_out, cand_cr, cand_cw):
        if cand_pt - cand_out - cand_cr - cand_cw < 0:
            return "conflict"
    elif None not in (cand_in, cand_pt, cand_out, cand_cr, cand_cw):
        if cand_pt != cand_in + cand_cr + cand_cw + cand_out:
            return "conflict"
    did_change = False
    for k in (*fields, "native_task", "dispatch", "turn"):
        if active_ev.get(k) is None and candidate_ev.get(k) is not None:
            active_ev[k] = candidate_ev[k]
            did_change = True
    if active_ev.get("new_input") is None and None not in (
        active_ev.get("provider_total"), active_ev.get("output"), active_ev.get("cache_read"), active_ev.get("cache_write")
    ):
        active_ev["new_input"] = active_ev["provider_total"] - active_ev["output"] - active_ev["cache_read"] - active_ev["cache_write"]
        did_change = True
    merged_ids = sorted(set(active_ev["ids"] + candidate_ev["ids"]))
    if merged_ids != active_ev["ids"]:
        active_ev["ids"] = merged_ids
        did_change = True
    return "completed" if did_change else "unchanged"


def _has_ambiguous_pruned_replay(archive_rows, ev_dt):
    for s in archive_rows:
        if not isinstance(s, dict) or not s.get("usage_floor"):
            continue
        floor = parse_iso_ts(s.get("usage_floor") or "")
        if floor and s.get("usage_floor_utc") is not True:
            archived_at = parse_iso_ts(s.get("archived_at") or "")
            if archived_at is None:
                return True
            floor = max(floor, archived_at)
        if floor is not None and ev_dt > floor:
            continue
        if s.get("conflicted_tasks"):
            return True
        if not s.get("usage_tasks"):
            return True
    return False



def distribution(values):
    if not values:
        return {"n": 0, "median": None, "p90": None}
    return {"n": len(values), "median": median(values), "p90": sorted(values)[math.ceil(.9 * len(values))-1]}


def measure(values, population, direction, target, baseline=None, baseline_upper=None):
    known = [int(v) for v in values if v is not None]
    coverage = len(known) / population if population else 0
    rate = sum(known) / len(known) if known else None
    enough = coverage >= .9 and len(known) >= 30 and (target is not None or baseline is not None)
    threshold = target if target is not None else baseline
    high_threshold = target if target is not None else (baseline if baseline_upper is None else baseline_upper)
    status = "不足"
    lower = sum(known) / population if population else None
    upper = (sum(known) + population - len(known)) / population if population else None
    if enough:
        if direction == "min":
            passed, failed = lower >= high_threshold, upper < threshold
        elif direction == "lower":
            passed, failed = upper < threshold, lower >= high_threshold
        else:
            passed, failed = upper <= threshold, lower > high_threshold
        if passed or failed:
            status = "达标" if passed else "未达标"
    return dict(n=len(known), population=population, unknown=population-len(known), coverage=coverage,
                rate=rate, rate_lower=lower, rate_upper=upper, target=threshold, status=status)


def review_facts(item):
    from . import admission
    r = item.get("first_review_receipt") or {}
    if r.get("queue_item") != item["id"] or not all(r.get(k) for k in ("dispatch","session","revision","verdict")):
        return {}
    bound = any(admission.belongs(item,b) and b["phase"] == "review" and
                b.get("authority","turn") == r.get("authority","turn") and
                all(b.get(k) == r.get(k) for k in ("dispatch","turn","session")) for b in item.get("execution_sessions",[]))
    if not bound or any(b.get("session") == r["session"] and b.get("phase") in WRITER_PHASES
                        for b in item.get("execution_sessions",[])):
        return {}
    return dict(first_review=r["verdict"],review_session=r["session"],review_version=r["revision"],review_evidence=r["dispatch"])


def quality_value(item, name, now):
    q = item.get("quality", {})
    if item["status"] == "cancelled":
        return None
    review = q.get("first_review")
    if name in ("first_pass", "first_fix"):
        confirmed = review_facts(item)
        if not confirmed or any(q.get(k) != v for k,v in confirmed.items()):
            return None
        return review == ("pass" if name == "first_pass" else "fix") if review in REVIEWS - {"unverified"} else None
    if name == "three_rounds":
        return q["review_rounds"] >= 3 if "review_rounds" in q else None
    if name == "seven_day_defect":
        closed, observed = parse_iso_ts(item["updated_at"]), parse_iso_ts(q.get("observed_at", ""))
        if not closed or not observed or not closed + timedelta(days=7) <= observed <= now:
            return None
    return q.get(name)


def metered(item, event):
    from . import admission
    return any(b.get("turn") and admission.belongs(item,b) and b.get("dispatch") == event.get("dispatch") and
               b.get("turn") == event.get("turn") and b.get("task") == event.get("native_task") and
               b.get("session") == event.get("session") and b.get("phase") == event.get("phase") and
               b.get("version") == event.get("version") for b in item.get("execution_sessions",[]))


def verified_cost(quality, events):
    if not quality.get("version") or not quality.get("complete_usage") or not events or quality.get("request_count") != len(events):
        return None
    if quality.get("model") not in {e["model"] for e in events}:
        return None
    if any(not e.get("model") or e["version"] != quality.get("version") or
           any(e[k] is None for k in TOKEN_FIELDS) for e in events):
        return None
    return {k: sum(e[k] for e in events) for k in TOKEN_FIELDS}


def freeze_cost(wp, item):
    """Keep only four task totals in the delivery after raw requests roll off."""
    from . import admission
    from agent_ops import rsi
    if "token_totals" in item:
        return
    quality = item.get("quality", {})
    if item.get("usage_collection") and (not item["usage_collection"]["sources"] or
            any(note != "有请求回执" for note in item["usage_collection"]["sources"])):
        return
    if admission.unmetered_coordinator(item):
        return
    if any(b.get("authority") == "dispatch" and admission.belongs(item, b) for b in item.get("execution_sessions", [])):
        return
    if not quality.get("complete_usage") or not quality.get("version"):
        return
    if not wp.metrics_file.exists() and not wp.weekly_archive_file.exists():
        return
    opened = parse_iso_ts(item.get("started_at") or "")
    now = datetime.now(timezone.utc)
    rows, malformed, archive_rows = rsi.consistent_metrics_snapshot(wp)
    archive_rows = _checked_archive(archive_rows)
    if malformed or any(r is None for r in archive_rows):
        return
    conflicts, legacy_floor, archive_bad = archive_facts(wp, now, RETENTION_DAYS, since=opened, archive_rows=archive_rows)
    digest = task_digest(item["repo"], item["id"])
    if archive_bad or digest in conflicts or legacy_floor and (not opened or opened <= legacy_floor):
        return
    arch = _aggregate_archived_task(archive_rows, digest)
    if not arch["bindings"] <= valid_binding_digests(item):
        return
    active_row = next(
        (r for r in rows if r.get("kind") == "usage" and r.get("repo") == item["repo"] and r.get("task") == item["id"]),
        None,
    )
    if active_row and (active_row.get("usage_conflicts") or any(not metered(item, e) for e in active_row["usage_events"])):
        return
    active_events = [
        e for e in (active_row["usage_events"] if active_row else [])
        if not arch["alias_set"].intersection(e.get("ids", []))
    ]
    total_reqs = arch["requests"] + len(active_events)
    if not total_reqs or quality.get("request_count") != total_reqs:
        return
    if arch["requests"] and (not arch["complete"] or arch["versions"] != [quality["version"]]):
        return
    if any(not e.get("model") or e.get("version") != quality["version"] or any(e[k] is None for k in TOKEN_FIELDS) for e in active_events):
        return
    raw_models = {m.split("/", 1)[1] for m in arch["models"]} | {e["model"] for e in active_events if e.get("model")}
    if quality.get("model") not in raw_models:
        return
    item["token_totals"] = {k: arch["totals"][k] + sum(e[k] for e in active_events) for k in TOKEN_FIELDS}
    item["usage_models"] = sorted(set(arch["models"]) | {e["engine"] + "/" + e["model"] for e in active_events if e.get("model")})


def task_digest(repo, task):
    return hashlib.sha256(json.dumps([repo,task], ensure_ascii=False).encode()).hexdigest()


def archive_facts(wp, now, days, *, since=None, archive_rows=None):
    malformed_count = 0
    archived_conflicts = set()
    legacy_floor = None
    from agent_ops.rsi import metric_rows
    source = metric_rows(wp.weekly_archive_file) if archive_rows is None else archive_rows
    for archived in source:
        if archived is None:
            malformed_count += 1
            continue
        at = parse_iso_ts(archived.get("archived_at") or "")
        if archived.get("usage_floor") and "conflicted_tasks" not in archived:
            floor = at or now
            legacy_floor = max(legacy_floor or floor, floor)
        archived_conflicts.update(archived.get("conflicted_tasks", []))
        in_window = at is None or now - timedelta(days=days) <= at <= now or (since is not None and at >= since)
        if in_window:
            m_val = archived.get("malformed_metrics", 0)
            malformed_count += m_val if type(m_val) is int and m_val >= 0 else 1
    return archived_conflicts, legacy_floor, malformed_count


def summary(wp, records, now, days, malformed_count=0, *, archive_rows=None):
    from . import admission
    from agent_ops import queue, rsi
    try:
        items = queue.read_queue_snapshot(wp)
    except queue.QueueCorruptError:
        return {"status": "不足", "reason": "队列损坏"}
    if records is None and archive_rows is None:
        records, snap_malformed, archive_rows = rsi.consistent_metrics_snapshot(wp)
        malformed_count += snap_malformed
    elif archive_rows is None:
        archive_rows = rsi.consistent_metrics_snapshot(wp)[2]
    archive_rows = _checked_archive(archive_rows)
    bad_dates = sum(i["status"] in ("done", "cancelled") and not parse_iso_ts(str(i.get("updated_at", ""))) for i in items)
    undated = sum(not parse_iso_ts(str(r.get("ts", ""))) for r in records if r.get("kind") != "usage")
    settled = [i for i in items if i["status"] in ("done", "cancelled") and parse_iso_ts(str(i.get("updated_at", "")))]
    current = [i for i in settled if now - timedelta(days=days) <= parse_iso_ts(i["updated_at"]) <= now]
    mature_end = now - timedelta(days=7)
    matured = [i for i in settled if mature_end - timedelta(days=days) <= mature_end and mature_end - timedelta(days=days) <= parse_iso_ts(i["updated_at"]) <= mature_end]
    owners = {(i["repo"],i["id"]): i for i in items}
    arch_by_pair = {
        pair: _aggregate_archived_task(archive_rows, task_digest(*pair))
        for pair in owners
    }
    usage = {}
    unbound_requests = 0
    for row in records:
        if row.get("kind") != "usage":
            continue
        key_pair = row["repo"],row["task"]
        owner = owners.get(key_pair)
        receipts = row.get("usage_events",[])
        arch_aliases = arch_by_pair[key_pair]["alias_set"] if key_pair in arch_by_pair else set()
        verified = [
            e for e in receipts
            if owner and metered(owner, e) and not arch_aliases.intersection(e.get("ids", []))
        ]
        already_archived = sum(
            1 for e in receipts
            if owner and metered(owner, e) and arch_aliases.intersection(e.get("ids", []))
        )
        usage[key_pair] = verified
        unbound_requests += len(receipts) - len(verified) - already_archived
    conflicts = {(r.get("repo"),r.get("task")) for r in records if r.get("usage_conflicts")}
    archived_conflicts, legacy_floor, archive_bad = archive_facts(wp, now, days, archive_rows=archive_rows)
    malformed_count += archive_bad
    conflicts.update(k for k in owners if task_digest(*k) in archived_conflicts)
    groups = defaultdict(list)
    def key(i):
        q = i.get("quality", {})
        pair = (i["repo"], i["id"])
        arch_m = arch_by_pair[pair]["models"] if pair in arch_by_pair and pair not in conflicts else []
        act_m = [e["engine"] + "/" + e["model"] for e in usage.get(pair, []) if e.get("model")]
        models = i.get("usage_models") or sorted(set(arch_m) | set(act_m))
        return (i["repo"], *(q.get(k) for k in DIMENSIONS), ",".join(models) or q.get("model"))
    def group(i):
        q = i.get("quality", {})
        return key(i), q.get("version"), q.get("baseline")

    for item in current:
        groups[group(item)].append(item)
    followups = defaultdict(list)
    for item in matured:
        followups[group(item)].append(item)
    def cost(i):
        from . import admission
        q = i.get("quality", {})
        events = usage.get((i["repo"], i["id"]), [])
        if i["status"] != "done" or (i["repo"],i["id"]) in conflicts:
            return None
        if admission.unmetered_coordinator(i):
            return None
        if any(b.get("authority") == "dispatch" and admission.belongs(i, b) for b in i.get("execution_sessions", [])):
            return None
        if legacy_floor and i.get("token_totals") and parse_iso_ts(i["updated_at"]) <= legacy_floor:
            return None
        collection = i.get("usage_collection")
        if collection is not None and (not collection["sources"] or any(note != "有请求回执" for note in collection["sources"])):
            return None
        totals = i.get("token_totals") if collection and collection.get("binding_schema") == 2 else None
        totals = totals or verified_cost(q, events)
        return sum(totals.values()) if totals is not None else None
    result = []
    thresholds = {"first_pass": (.8, "min"), "first_fix": (.2, "max"), "three_rounds": (.05, "max"),
                  "first_ci": (.98, "min"), "recurrence": (.1, "max"), "seven_day_defect": (None, "max"),
                  "human_correction": (None, "lower")}
    def attributed_count(batch):
        return sum(bool(i.get("quality", {}).get("version")) and all(key(i)) for i in batch)

    def quality_coverage(batch):
        known = sum(quality_value(i, "first_pass", now) is not None and
                    i.get("quality", {}).get("review_rounds") is not None for i in batch)
        return known / len(batch) if batch else None

    global_quality = quality_coverage(current)
    mature_quality = quality_coverage(matured)
    global_attributed = attributed_count(current)
    mature_attributed = attributed_count(matured)
    def samples(batch, name):
        if name == "first_ci":
            by_pr, missing = {}, []
            for i in batch:
                prs = i.get("quality", {}).get("pull_requests")
                if prs is None or i["status"] == "cancelled":
                    missing.append(None)
                    continue
                for pr, outcome in prs.items():
                    if pr in by_pr and by_pr[pr] != outcome:
                        by_pr[pr] = None
                    else:
                        by_pr[pr] = outcome
            return list(by_pr.values()) + missing
        if name == "recurrence":
            values = []
            for i in batch:
                if i["status"] == "cancelled":
                    values.append(None)
                    continue
                repairs = [d for d in i.get("defects", []) if d["status"] == "verified"]
                closed = parse_iso_ts(str(i.get("updated_at") or ""))
                observed = parse_iso_ts(i.get("quality", {}).get("observed_at", ""))
                matured_obs = bool(closed and observed and closed + timedelta(days=7) <= observed <= now)
                if not repairs and not matured_obs:
                    values.append(None)
                for d in repairs:
                    end = parse_iso_ts(d["at"]) + timedelta(days=7)
                    if not observed or not end <= observed <= now:
                        values.append(None)
                        continue
                    hits = [r for other in items if other["repo"] == i["repo"]
                            for r in other.get("defects",[]) if r.get("recurrence") == d["incident"]
                            and r["status"] in {"open", "verified", "graduated"}
                            and parse_iso_ts(r.get("occurred_at",r["at"])) <= end]
                    values.append(True if any(r.get("failure_proof_verified") for r in hits) else None if hits else False)
            return values
        return [quality_value(i, name, now) for i in batch]

    def compatible_cancellations(basket, dims, version, baseline=None):
        # Unknown dimensions stay unknown. Show their worst-case denominator separately
        # in every compatible cohort without duplicating them in the overall population.
        if not version or not all(dims):
            return []
        matches = []
        for i in basket:
            if i["status"] != "cancelled":
                continue
            q = i.get("quality", {})
            known_version = q.get("version") or i.get("start_harness_version")
            if known_version and known_version != version or baseline and q.get("baseline") not in (None,baseline):
                continue
            observed = list(key(i))
            pair_i = (i["repo"], i["id"])
            if not i.get("usage_models") and not usage.get(pair_i) and not (pair_i in arch_by_pair and arch_by_pair[pair_i]["models"]):
                observed[-1] = None
            if all(value is None or value == target for value,target in zip(observed,dims)):
                matches.append(i)
        return matches

    for dims, version, base in dict.fromkeys([*groups, *followups]):
        cohort = dims, version, base
        rows = groups[cohort]
        mature_rows = followups[cohort]
        def _item_start_ts(r):
            closed_ts = parse_iso_ts(r["updated_at"])
            started_ts = parse_iso_ts(str(r.get("started_at") or ""))
            return min(started_ts, closed_ts) if started_ts else closed_ts

        earliest = min(_item_start_ts(r) for r in (rows + mature_rows))
        history = [i for i in settled if base and base != version and key(i) == dims and
                   i.get("quality", {}).get("version") == base and parse_iso_ts(i["updated_at"]) < earliest]
        def with_cancellations(assigned, candidates):
            ids = {i["id"] for i in assigned}
            return assigned + [i for i in candidates if i["id"] not in ids]
        assigned_n = len(rows)
        rows = with_cancellations(rows,compatible_cancellations(current,dims,version,base))
        mature_rows = with_cancellations(mature_rows,compatible_cancellations(matured,dims,version,base))
        if history:
            history = with_cancellations(history,[i for i in compatible_cancellations(settled,dims,base)
                                                  if parse_iso_ts(i["updated_at"]) < earliest])
        history_quality = quality_coverage(history) or 0
        group_quality = quality_coverage(rows) or 0
        mature_group_quality = quality_coverage(mature_rows) or 0
        metrics = {}
        for name, (threshold, direction) in thresholds.items():
            prior_values = samples(history, name)
            prior = measure(prior_values, len(prior_values), direction, 0)
            followup = name in ("recurrence", "seven_day_defect")
            basket = matured if followup else current
            attributed = mature_attributed if followup else global_attributed
            values = samples(mature_rows if followup else rows, name)
            has_prior = prior["n"] >= 30 and prior["coverage"] >= .9
            metric = measure(values, len(values), direction, threshold,
                             prior["rate_lower"] if has_prior else None,
                             prior["rate_upper"] if has_prior else None)
            coverage = min(mature_quality or 0, mature_group_quality) if followup else min(global_quality or 0, group_quality)
            if (not all(dims) or not version or not base or prior["n"] < 30 or prior["coverage"] < .9
                    or len(mature_rows if followup else rows) < 30 or len(history) < 30
                    or bad_dates or malformed_count or attributed < .9 * len(basket) or (coverage or 0) < .9 or history_quality < .9):
                metric["status"] = "不足"
            metric.update(baseline_n=prior["n"], baseline_coverage=prior["coverage"], baseline_rate=prior["rate"])
            metrics[name] = metric
        costs = distribution([v for i in rows if (v := cost(i)) is not None])
        previous = distribution([v for i in history if (v := cost(i)) is not None])
        cost_status = "不足"
        if not bad_dates and not malformed_count and min(global_quality or 0, group_quality) >= .9 and history_quality >= .9 and global_attributed >= .9 * len(current) and all(dims) and min(costs["n"], previous["n"]) >= 30 and costs["n"] >= .9 * len(rows) and previous["n"] >= .9 * len(history) and previous["median"]:
            cost_status = "达标" if costs["median"] <= .7 * previous["median"] else "未达标"
        result.append(dict(cohort=dims, version=version, baseline=base, n=len(rows), possible_unassigned_cancellations=len(rows)-assigned_n, metrics=metrics,
                           quality_coverage=group_quality, mature_quality_coverage=mature_group_quality, cost=costs, baseline_cost=previous, cost_target=.30, cost_status=cost_status,
                           cost_coverage=costs["n"] / len(rows) if rows else None, baseline_tasks=len(history), mature_n=len(mature_rows),
                           reviews=dict(Counter(i["quality"]["first_review"] if quality_value(i,"first_pass",now) is not None else
                                    "unverified" if i.get("quality",{}).get("first_review") else "unknown" for i in rows)),
                           counts={k: distribution([i["quality"][k] for i in rows if k in i.get("quality", {})]) for k in COUNTS}))
    mp_buckets = defaultdict(lambda: defaultdict(list))
    for i in current:
        pair = (i["repo"], i["id"])
        if pair in conflicts:
            continue
        act_evts = usage.get(pair, [])
        by_act = defaultdict(lambda: defaultdict(list))
        for e in act_evts:
            m_k = f"{e['engine']}/{e['model']}" if (e.get("engine") and e.get("model")) else "unknown"
            by_act[m_k][e["phase"]].append(e)
        for m_k, phs in by_act.items():
            for ph_k, evts in phs.items():
                mp_buckets[m_k][ph_k].append(summarize_bucket(evts))
        legacy_covered = bool(legacy_floor and parse_iso_ts(i["updated_at"]) <= legacy_floor)
        arch = arch_by_pair.get(pair)
        arch_valid = bool(not legacy_covered and arch and arch["requests"] > 0 and arch["bindings"] <= valid_binding_digests(i))
        if arch_valid:
            for m_k, phs in arch["model_phases"].items():
                for ph_k, bkt in phs.items():
                    mp_buckets[m_k][ph_k].append(bkt)
        elif (
            i["status"] == "done"
            and not act_evts
            and (
                (legacy_covered and (i.get("token_totals") or (i.get("usage_collection") or {}).get("requests_seen")))
                or (arch and arch["requests"] == 0 and arch["alias_set"])
            )
        ):
            mp_buckets["unknown"]["unknown"].append(unknown_bucket(1))

        dispatch_tasks = set()
        for b in i.get("execution_sessions", []):
            if b.get("authority") == "dispatch" and admission.belongs(i, b):
                eng = b.get("native_engine") or b.get("engine") or "unknown"
                m_k = f"{eng}/unknown" if eng != "unknown" else "unknown"
                mp_buckets[m_k][b["phase"]].append(unknown_bucket(1))
                if b.get("task"):
                    dispatch_tasks.add(b["task"])

        if i["status"] == "done":
            metered_tasks = {e.get("native_task") for e in act_evts if e.get("native_task")}
            if arch_valid:
                for b in i.get("execution_sessions", []):
                    if b.get("turn") and admission.belongs(i, b):
                        b_dig = binding_digest(
                            b.get("task"), b.get("dispatch"), b.get("turn"),
                            b.get("session"), b.get("phase"), b.get("version"),
                        )
                        if b_dig in arch["bindings"] and b.get("task"):
                            metered_tasks.add(b["task"])
            if not (legacy_covered or (arch and arch["requests"] > 0 and not arch["bindings"])):
                for link in i.get("scheduled_tasks", []):
                    t_name = link.get("task")
                    if t_name and t_name not in dispatch_tasks and t_name not in metered_tasks:
                        mp_buckets["unknown"][link.get("phase") or "unknown"].append(unknown_bucket(1))
            if admission.unmetered_coordinator(i):
                direct_phs = set(i.get("coordinator_phases", []))
                for fld in ("start_phase", "active_phase"):
                    val = i.get(fld)
                    if val and val != "coordination":
                        direct_phs.add(val)
                bound_coord = {
                    (b.get("orca"), b.get("phase"))
                    for b in i.get("execution_sessions", [])
                    if b.get("turn") and admission.belongs(i, b) and b.get("orca")
                }
                coord_id = i.get("coordinator_session") or i.get("start_session")
                miss_phs = sorted(ph for ph in direct_phs if not coord_id or (coord_id, ph) not in bound_coord)
                for ph in (miss_phs or ["unknown"]):
                    mp_buckets["unknown"][ph].append(unknown_bucket(1))

    model_phases = {
        m_k: {ph_k: merge_bucket_summaries(bkts) for ph_k, bkts in sorted(phs.items())}
        for m_k, phs in sorted(mp_buckets.items())
    }
    phase_list = defaultdict(list)
    model_list = defaultdict(list)
    all_cell_buckets = []
    for m_k, phs in model_phases.items():
        for ph_k, merged_bkt in phs.items():
            phase_list[ph_k].append(merged_bkt)
            model_list[m_k].append(merged_bkt)
            all_cell_buckets.append(merged_bkt)
    phase_usage = {ph_k: merge_bucket_summaries(bkts) for ph_k, bkts in sorted(phase_list.items())}
    model_usage = {m_k: merge_bucket_summaries(bkts) for m_k, bkts in sorted(model_list.items())}
    usage_totals = merge_bucket_summaries(all_cell_buckets) if all_cell_buckets else {}
    return dict(n=len(current), unbound_requests=unbound_requests, usage_conflict_tasks=len(conflicts), invalid_queue_dates=bad_dates, malformed_metrics=malformed_count, undated_metrics=undated, mature_n=len(matured), quality_coverage=global_quality, followup_quality_coverage=mature_quality, attribution_coverage=global_attributed / len(current) if current else None, cancelled=sum(i["status"] == "cancelled" for i in current),
                unattributed=len(current) - global_attributed, phases=phase_usage, models=model_usage, model_phases=model_phases, usage_totals=usage_totals,
                legacy_untrusted=sum(r.get("kind") != "usage" for r in records if
                                     (ts := parse_iso_ts(r.get("ts", ""))) and now-timedelta(days=days) <= ts <= now),
                cohorts=result)


def observe(wp, task, repo, payload, now=None):
    """Attach later observation to the original closure, without moving its timestamp."""
    from agent_ops import queue, rsi
    now = now or datetime.now(timezone.utc)
    fields = {"version", "observed_at", "human_correction", "seven_day_defect", "post_deploy_fixes", "complete_usage", "request_count"}
    if payload.keys() - fields or not {"version", "observed_at"} <= payload.keys():
        raise ValueError("观测需关联修复版本及观测时间")
    new = validate_quality(payload)
    at = parse_iso_ts(new["observed_at"])
    with queue._queue_lock(wp), rsi.metrics_lock(wp):
        items = queue.read_queue_snapshot(wp)
        item = next((i for i in items if i["id"] == task and i["repo"] == repo), None)
        if not item or item["status"] != "done" or item.get("quality", {}).get("version") != new["version"]:
            raise ValueError("找不到指定版本的已交付事项")
        closed = parse_iso_ts(item["updated_at"])
        previous = parse_iso_ts(item["quality"].get("observed_at", ""))
        if not closed <= at <= now or previous and at < previous:
            raise ValueError("无效观测窗口")
        if "seven_day_defect" in new and at < closed + timedelta(days=7):
            raise ValueError("交付后七天观测尚未完成")
        if previous and at == previous and any(k in item["quality"] and item["quality"][k] != v for k, v in new.items()):
            raise ValueError("同一观测时间的结果冲突")
        if "token_totals" in item and any(k in new and new[k] != item["quality"].get(k) for k in ("complete_usage", "request_count")):
            raise ValueError("用量已封存")
        item["quality"].update(new)
        freeze_cost(wp, item)
        queue._write_items_atomic(wp, items)


def from_provider_log(wp, manifest, prepared=None):
    """Resolve explicit request IDs inside one provider-owned session; ignore payload text."""
    from . import admission, execution
    from agent_ops import queue
    if set(manifest) != {"task", "repo", "engine", "session", "requests", "phase", "version"}:
        raise ValueError("会话绑定需要事项、仓、引擎、会话、请求清单、阶段和版本")
    wanted = manifest["requests"]
    if not isinstance(wanted, list) or not 1 <= len(wanted) <= 256:
        raise ValueError("需要显式绑定 1–256 个请求")
    wanted = {identifier(r) for r in wanted}
    if prepared is None:
        item = next((i for i in queue.read_queue_snapshot(wp) if i["id"] == manifest["task"] and i["repo"] == manifest["repo"]), None)
        if not item:
            raise ValueError("缺少工单绑定")
        prepared = execution.prepare(wp,item)
    found, covered = [], set()
    for event in prepared.events:
        if any(event[k] != manifest[k] for k in ("engine","session","phase","version")):
            continue
        aliases = wanted.intersection((event.get("request"),event.get("response")))
        if aliases:
            found.append(event)
            covered.update(aliases)
    if wanted != covered:
        raise ValueError("部分请求缺少可归属用量，保留未知")
    return {"task": manifest["task"], "repo": manifest["repo"], "events": found}


def report_lines(report):
    if "n" not in report:
        return ["- 交付核算：不足，" + report["reason"]]

    def pct(value):
        return "未知" if value is None else f"{value:.1%}"

    lines = [f'- 交付核算：事项 {report["n"]}，取消 {report["cancelled"]}，未归属 {report["unattributed"]}，'
             f'归属覆盖 {pct(report["attribution_coverage"])}，质量覆盖 {pct(report["quality_coverage"])}，'
             f'七天观测候选 {report["mature_n"]}，旧 RSI 未验证 {report["legacy_untrusted"]}，'
             f'时间缺失 {report["invalid_queue_dates"] + report["undated_metrics"]}，格式损坏 {report["malformed_metrics"]}。']
    labels = {"first_pass":"首审通过", "first_fix":"首轮整改", "three_rounds":"三轮及以上", "first_ci":"PR 首次 CI",
              "recurrence":"复发", "seven_day_defect":"交付七天缺陷", "human_correction":"人工纠正"}
    for g in report["cohorts"]:
        if not g["version"] or not all(g["cohort"]):
            continue
        def interval(m):
            if m["unknown"] and m["n"]:
                return f'{pct(m["rate_lower"])}–{pct(m["rate_upper"])}'
            return pct(m["rate"])
        entries = [f'{labels[name]} {interval(m)}（{m["n"]}/{m["population"]}，{m["status"]}）'
                   for name, m in g["metrics"].items()]
        lines.append(f'- 可比交付：{"/".join(g["cohort"])}，版本 {g["version"]}，基准 {g["baseline"] or "未知"}，'
                     f'样本 {g["n"]}。' + "，".join(entries) +
                     f'。Token 中位数/P90 {g["cost"]["median"]}/{g["cost"]["p90"]}，'
                     f'基准 {g["baseline_cost"]["median"]}/{g["baseline_cost"]["p90"]}（{g["cost_status"]}）。')
    if len(lines) == 1:
        lines.append("- 可比交付：不足，缺少可归属版本或同类样本。")
    if report.get("model_phases"):
        def fmt_cell(cell):
            val = "未知" if cell["known"] is None else str(cell["known"])
            return f"{val}(缺{cell['missing']})" if cell["missing"] else val

        def fmt_bucket(bkt):
            cols = "/".join(fmt_cell(bkt[k]) for k in TOKEN_FIELDS)
            tot = fmt_cell(bkt["total"]) if "total" in bkt else "未知"
            return f"四列[{cols}] 合计={tot}"

        cross_parts = [
            f"{m_k}×{ph_k}: {fmt_bucket(bkt)}"
            for m_k, phs in sorted(report["model_phases"].items())
            for ph_k, bkt in sorted(phs.items())
        ]
        tot_str = f" | 总汇总: {fmt_bucket(report['usage_totals'])}" if report.get("usage_totals") else ""
        lines.append("- 阶段与模型用量：模型×阶段 " + "；".join(cross_parts) + tot_str + "。")
    attributed_cohorts = [g for g in report["cohorts"] if g["version"] and all(g["cohort"])]
    if attributed_cohorts:
        count_labels = {
            "review_rounds": "审核轮次",
            "development_rework": "真实开发整改",
            "ci_reruns": "CI重跑",
            "scope_changes": "需求变更",
            "post_deploy_fixes": "上线后补修",
        }
        for g in attributed_cohorts:
            rev_str = "、".join(f"{k}={v}" for k, v in sorted(g["reviews"].items())) or "无"
            cnt_str = "，".join(
                f"{count_labels[k]}中位数={ '未知' if g['counts'][k]['median'] is None else g['counts'][k]['median'] }(n={g['counts'][k]['n']})"
                for k in COUNTS
            )
            lines.append(f'- 评审与返工明细：{"/".join(g["cohort"])}@{g["version"]} 首审分布[{rev_str}]；{cnt_str}。')
    return lines

