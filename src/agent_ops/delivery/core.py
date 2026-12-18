"""交付核算基础常量、白名单字段校验与活跃/归档回执指纹对账原语。"""

from __future__ import annotations

from agent_ops.commands.health import parse_iso_ts

import hashlib
import json
import re

PHASES = {"coordination", "coding", "review", "defect-fix", "change", "environment", "false-positive", "tooling", "inspection"}
WRITER_PHASES = frozenset({"coding", "defect-fix", "tooling", "change"})
TOKEN_FIELDS = ("cache_read", "cache_write", "new_input", "output")
COUNTS = ("review_rounds", "development_rework", "ci_reruns", "scope_changes", "post_deploy_fixes")
FLAGS = ("first_ci", "human_correction", "seven_day_defect")
DIMENSIONS = ("model", "risk", "size", "task_type")
REVIEWS = {"pass", "conditional", "fix", "unverified"}
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,119}\Z")


def identifier(value):
    if not isinstance(value, str) or not IDENT.fullmatch(value):
        raise ValueError("需要非敏感标识（字母、数字或版本分隔符）")
    return value


def integer(value):
    if type(value) is not int or not 0 <= value <= 2**53:
        raise ValueError("计数必须为非负整数")
    return value


def read_input(stream):
    raw = stream.read(262145)
    if len(raw) > 262144:
        raise ValueError("元数据批次超过 256 KiB")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("需要 JSON 对象")
    return obj


def validate_quality(data):
    allowed = set(DIMENSIONS + COUNTS + FLAGS) | {"version", "baseline", "first_review", "observed_at", "complete_usage", "pull_requests", "request_count", "review_session", "review_version", "review_evidence"}
    if data.keys() - allowed:
        raise ValueError("未知交付元数据字段")
    result = {}
    for k, v in data.items():
        if k == "seven_day_defect" and "observed_at" not in data:
            raise ValueError("需要七天观察证据时间")
        if k == "pull_requests":
            if not isinstance(v, dict) or len(v) > 100 or any(type(x) not in (bool, type(None)) for x in v.values()):
                raise ValueError("PR 首次 CI 需要按 PR 编号提供布尔值或 null")
            result[k] = {str(integer(int(pr))): passed for pr, passed in v.items() if str(int(pr)) == pr and int(pr) > 0}
            if len(result[k]) != len(v):
                raise ValueError("无效 PR 编号")
        elif k in COUNTS or k == "request_count":
            result[k] = integer(v)
        elif k in FLAGS + ("complete_usage",):
            if type(v) is not bool:
                raise ValueError("状态必须为布尔值")
            result[k] = v
        elif k == "first_review":
            if v not in REVIEWS:
                raise ValueError("首审状态无效")
            result[k] = v
        elif k == "observed_at":
            if not isinstance(v, str) or not parse_iso_ts(v):
                raise ValueError("观测时间无效")
            result[k] = v
        else:
            result[k] = identifier(v)
    return result


RECEIPT_FACT_FIELDS = ("engine", "model", "phase", "version", *TOKEN_FIELDS, "reasoning")
PARTIAL_STATE_KEYS = (
    "native_task", "dispatch", "turn", "session", "phase",
    "engine", "model", "version", *TOKEN_FIELDS, "reasoning", "provider_total",
)


def _is_receipt_incomplete(event):
    return (
        not event.get("model")
        or not event.get("version")
        or any(event.get(k) is None for k in TOKEN_FIELDS)
        or event.get("reasoning") is None
    )


def _mask_partial_payload(repo, task, salt, raw_bytes):
    out = bytearray(len(raw_bytes))
    seed = json.dumps([repo, task, salt, "partial-v1"], ensure_ascii=False).encode()
    for off in range(0, len(raw_bytes), 32):
        blk = hashlib.sha256(seed + (off // 32).to_bytes(4, "big")).digest()
        chunk = raw_bytes[off:off + 32]
        for j, b in enumerate(chunk):
            out[off + j] = b ^ blk[j]
    return bytes(out)


def _encode_partial_state(repo, task, salt, event):
    raw = json.dumps([event.get(k) for k in PARTIAL_STATE_KEYS], ensure_ascii=False).encode()
    return _mask_partial_payload(repo, task, salt, raw).hex()


def _decode_partial_state(repo, task, salt, hex_str):
    raw = _mask_partial_payload(repo, task, salt, bytes.fromhex(hex_str))
    vals = json.loads(raw.decode("utf-8"))
    if not isinstance(vals, list) or len(vals) != len(PARTIAL_STATE_KEYS):
        raise ValueError("归档残缺回执掩码无效")
    return dict(zip(PARTIAL_STATE_KEYS, vals))


def receipt_field_hashes(salt, event):
    return [
        hashlib.sha256(json.dumps([salt, k, event[k]], ensure_ascii=False).encode()).hexdigest()[:16]
        if event.get(k) is not None else None
        for k in RECEIPT_FACT_FIELDS
    ]


def encode_archived_receipt(event, repo=None, task=None):
    ids = list(event.get("ids") or [])
    salt = ids[0] if ids else ""
    out = {
        "ids": ids,
        "binding": event_binding_digest(event),
        "fields": receipt_field_hashes(salt, event) if salt else [],
    }
    if repo and task and salt and _is_receipt_incomplete(event):
        out["partial"] = _encode_partial_state(repo, task, salt, event)
    return out


def receipt_matches(archived_rec, event, *, strict=True):
    ids = archived_rec.get("ids") or []
    expected = archived_rec.get("fields") or []
    if not ids or not expected:
        return True
    actual = receipt_field_hashes(ids[0], event)
    if strict:
        return (
            (not all(event.get(k) is not None for k in ("native_task", "dispatch", "turn", "version"))
             or archived_rec.get("binding") == event_binding_digest(event))
            and all(act_h is None or exp_h == act_h for exp_h, act_h in zip(expected, actual))
        )
    if archived_rec.get("binding") and all(event.get(k) is not None for k in ("native_task", "dispatch", "turn", "version")):
        if event_binding_digest(event) != archived_rec["binding"]:
            return False
    return all(exp_h is None or act_h is None or exp_h == act_h for exp_h, act_h in zip(expected, actual))


def _update_archived_model_phases_on_completion(info, repo, task, old_ev, new_ev):
    mp = info.get("model_phases")
    if not isinstance(mp, dict):
        return
    old_m = f"{old_ev['engine']}/{old_ev['model']}" if (old_ev.get("engine") and old_ev.get("model")) else "unknown"
    old_ph = old_ev.get("phase") or "unknown"
    new_m = f"{new_ev['engine']}/{new_ev['model']}" if (new_ev.get("engine") and new_ev.get("model")) else "unknown"
    new_ph = new_ev.get("phase") or "unknown"
    if (old_m, old_ph) == (new_m, new_ph) and old_m in mp and old_ph in mp[old_m]:
        bkt = mp[old_m][old_ph]
        for k in TOKEN_FIELDS:
            if old_ev.get(k) is None and new_ev.get(k) is not None:
                bkt[k]["missing"] = max(0, bkt[k].get("missing", 0) - 1)
                bkt[k]["known"] = (bkt[k].get("known") or 0) + new_ev[k]
        old_tot_ok = all(old_ev.get(k) is not None for k in TOKEN_FIELDS)
        new_tot_ok = all(new_ev.get(k) is not None for k in TOKEN_FIELDS)
        if not old_tot_ok and new_tot_ok and "total" in bkt:
            bkt["total"]["missing"] = max(0, bkt["total"].get("missing", 0) - 1)
            bkt["total"]["known"] = (bkt["total"].get("known") or 0) + sum(new_ev[k] for k in TOKEN_FIELDS)
        return
    # Model or phase changed from unknown -> known: rebuild (old_m, old_ph) from remaining partial receipts.
    remaining = []
    for r in info.get("receipts") or ():
        if isinstance(r, dict) and r.get("partial") and r.get("ids"):
            try:
                st = _decode_partial_state(repo, task, r["ids"][0], r["partial"])
            except (ValueError, KeyError, TypeError):
                continue
            rm = f"{st['engine']}/{st['model']}" if (st.get("engine") and st.get("model")) else "unknown"
            rph = st.get("phase") or "unknown"
            if (rm, rph) == (old_m, old_ph):
                remaining.append(st)
    if old_m in mp and old_ph in mp[old_m]:
        if remaining:
            mp[old_m][old_ph] = summarize_bucket(remaining)
        else:
            mp[old_m].pop(old_ph, None)
            if not mp[old_m]:
                mp.pop(old_m, None)
    new_bkt = summarize_bucket([new_ev])
    phs = mp.setdefault(new_m, {})
    phs[new_ph] = merge_bucket_summaries([phs[new_ph], new_bkt]) if new_ph in phs else new_bkt


def reconcile_archived_receipt(info, archived_rec, event, repo=None, task=None):
    """Reconcile an incoming event against an archived receipt: return 'conflict', 'completed', or 'unchanged'."""
    ids = archived_rec.get("ids") or []
    if not ids:
        return "unchanged"
    salt = ids[0]
    if archived_rec.get("partial") and repo and task:
        try:
            old_ev = _decode_partial_state(repo, task, salt, archived_rec["partial"])
        except (ValueError, KeyError, TypeError):
            return "conflict"
        if old_ev.get("session") == event.get("session"):
            for bk in ("native_task", "dispatch", "turn"):
                if old_ev.get(bk) is not None and event.get(bk) is not None and old_ev[bk] != event[bk]:
                    return "conflict"
        fields = TOKEN_FIELDS + ("engine", "model", "phase", "version", "reasoning", "provider_total")
        if any(old_ev.get(k) is not None and event.get(k) is not None and old_ev[k] != event[k] for k in fields):
            return "conflict"
        cand_in = old_ev.get("new_input") if old_ev.get("new_input") is not None else event.get("new_input")
        cand_pt = old_ev.get("provider_total") if old_ev.get("provider_total") is not None else event.get("provider_total")
        cand_out = old_ev.get("output") if old_ev.get("output") is not None else event.get("output")
        cand_cr = old_ev.get("cache_read") if old_ev.get("cache_read") is not None else event.get("cache_read")
        cand_cw = old_ev.get("cache_write") if old_ev.get("cache_write") is not None else event.get("cache_write")
        if cand_in is None and None not in (cand_pt, cand_out, cand_cr, cand_cw):
            if cand_pt - cand_out - cand_cr - cand_cw < 0:
                return "conflict"
        elif None not in (cand_in, cand_pt, cand_out, cand_cr, cand_cw):
            if cand_pt != cand_in + cand_cr + cand_cw + cand_out:
                return "conflict"
        new_ev = dict(old_ev)
        did_complete = False
        for k in (*fields, "native_task", "dispatch", "turn", "session"):
            if new_ev.get(k) is None and event.get(k) is not None:
                new_ev[k] = event[k]
                did_complete = True
        if new_ev.get("new_input") is None and None not in (
            new_ev.get("provider_total"), new_ev.get("output"), new_ev.get("cache_read"), new_ev.get("cache_write")
        ):
            new_ev["new_input"] = new_ev["provider_total"] - new_ev["output"] - new_ev["cache_read"] - new_ev["cache_write"]
            did_complete = True
        if not did_complete:
            return "unchanged"
        archived_rec["binding"] = event_binding_digest(new_ev)
        archived_rec["fields"] = receipt_field_hashes(salt, new_ev)
        if _is_receipt_incomplete(new_ev):
            archived_rec["partial"] = _encode_partial_state(repo, task, salt, new_ev)
        else:
            archived_rec.pop("partial", None)
        if isinstance(info, dict):
            totals = info.setdefault("totals", {k: 0 for k in TOKEN_FIELDS})
            for k in TOKEN_FIELDS:
                if old_ev.get(k) is None and new_ev.get(k) is not None:
                    totals[k] = int(totals.get(k, 0)) + new_ev[k]
            if new_ev.get("engine") and new_ev.get("model"):
                info["models"] = sorted({*(info.get("models") or ()), f"{new_ev['engine']}/{new_ev['model']}"})
            recs = [r for r in (info.get("receipts") or ()) if isinstance(r, dict)]
            if old_ev.get("version") is None and new_ev.get("version") is not None:
                vers = set(info.get("versions") or ())
                vers.add(new_ev["version"])
                if recs and all(bool(r.get("fields")) and r["fields"][3] is not None for r in recs):
                    vers.discard("")
                info["versions"] = sorted(vers)
            if recs:
                info["bindings"] = sorted({r["binding"] for r in recs if r.get("binding")})
                info["complete"] = all(
                    bool(r.get("fields")) and r["fields"][1] is not None
                    and all(r["fields"][4 + j] is not None for j in range(len(TOKEN_FIELDS)))
                    for r in recs
                )
            _update_archived_model_phases_on_completion(info, repo, task, old_ev, new_ev)
        return "completed"
    return "unchanged" if receipt_matches(archived_rec, event, strict=False) else "conflict"


def unknown_bucket(n=1):
    return {k: {"known": None, "missing": n} for k in (*TOKEN_FIELDS, "total")}


def summarize_bucket(evts):
    out = {}
    for k in TOKEN_FIELDS:
        vals = [e.get(k) for e in evts]
        out[k] = {
            "known": sum(v for v in vals if v is not None) if any(v is not None for v in vals) else None,
            "missing": vals.count(None),
        }
    req_totals = [
        sum(e[k] for k in TOKEN_FIELDS) if all(e.get(k) is not None for k in TOKEN_FIELDS) else None
        for e in evts
    ]
    out["total"] = {
        "known": sum(v for v in req_totals if v is not None) if any(v is not None for v in req_totals) else None,
        "missing": req_totals.count(None),
    }
    return out


def merge_bucket_summaries(buckets):
    out = {}
    for k in (*TOKEN_FIELDS, "total"):
        known_vals = [b[k]["known"] for b in buckets if isinstance(b, dict) and k in b and b[k].get("known") is not None]
        missing_sum = sum(b[k].get("missing", 0) for b in buckets if isinstance(b, dict) and k in b)
        out[k] = {
            "known": sum(known_vals) if known_vals else None,
            "missing": missing_sum,
        }
    return out


def binding_digest(task, dispatch, turn, session, phase, version):
    return hashlib.sha256(json.dumps([task, dispatch, turn, session, phase, version], ensure_ascii=False).encode()).hexdigest()


def event_binding_digest(event):
    return binding_digest(
        event.get("native_task"), event.get("dispatch"), event.get("turn"),
        event.get("session"), event.get("phase"), event.get("version"),
    )


def valid_binding_digests(item):
    from . import admission
    return {
        binding_digest(b.get("task"), b.get("dispatch"), b.get("turn"), b.get("session"), b.get("phase"), b.get("version"))
        for b in item.get("execution_sessions", [])
        if b.get("turn") and admission.belongs(item, b)
    }


def _readable_receipt(rec):
    # "partial" is completion state, not evidence, and pruning drops it: it cannot decide whether a row is bad.
    try:
        return (isinstance(rec["ids"], list) and bool(rec["ids"]) and all(isinstance(a, str) for a in rec["ids"])
                and isinstance(rec["binding"], str) and isinstance(rec["fields"], list)
                and len(rec["fields"]) == len(RECEIPT_FACT_FIELDS))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _bad_archive_row(row):
    """Every counted request in usage_tasks must carry one readable receipt."""
    tasks = row.get("usage_tasks") or {}
    if not isinstance(tasks, dict):
        return True
    for info in tasks.values():
        reqs = info.get("requests", 0) if isinstance(info, dict) else None
        if type(reqs) is not int or reqs < 0:
            return True
        receipts = info.get("receipts")
        if reqs and not (isinstance(receipts, list) and len(receipts) == reqs and all(map(_readable_receipt, receipts))):
            return True
    return False


def _checked_archive(rows):
    """Treat a bad row like an unparsable line: reported as corrupt and never read as usage."""
    return [None if row is None or _bad_archive_row(row) else row for row in rows]


def _replay_archive(wp, now):
    """rsi.replay_archive for writers: refuse before anything on disk can change."""
    from agent_ops import rsi
    rows, changed = rsi.replay_archive(wp, now)
    if any(map(_bad_archive_row, rows)):
        raise ValueError("归档格式损坏，无法核对重放")
    return rows, changed



