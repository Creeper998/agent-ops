"""原生引擎会话登记（`queue attach`）与按已绑定 `session_id + turn_id` 精确提取供应商请求级 Token 用量。

采用无写锁预读 + 提交前二次校验工单快照与文件 `inode/size/mtime` 签名的乐观并发控制，避免扫描大日志时长时间阻塞队列锁。
"""
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
import os
import stat
import sqlite3
from datetime import datetime, timezone

from agent_ops import delivery
from . import admission


def current_session():
    orca = os.environ.get("ORCA_AGENT_SESSION_ID")
    if not orca:
        return None
    for engine, key in (("codex", "CODEX_THREAD_ID"), ("claude", "CLAUDE_CODE_SESSION_ID"), ("claude", "CLAUDE_SESSION_ID")):
        native = os.environ.get(key)
        if native and delivery.IDENT.fullmatch(native) and delivery.IDENT.fullmatch(orca):
            return engine, native, orca
    return ("orca", orca, orca) if delivery.IDENT.fullmatch(orca) else None


def log_path(wp, engine, session):
    native = delivery.identifier(session)
    if engine == "claude":
        root, pattern = wp.claude_projects_dir, f"*/{native}.jsonl"
    elif engine == "codex":
        root, pattern = wp.codex_sessions_dir, f"*/*/*/rollout-*-{native}.jsonl"
    else:
        raise ValueError("缺少此引擎的请求级元数据适配")
    found = [p for p in root.glob(pattern) if p.resolve() == p.absolute() and p.is_file()]
    return found[0] if len(found) == 1 else None


def enroll(wp, item, phase, version=None):
    try:
        binding = admission.current(wp, item, current_session(), phase)
    except (OSError, ValueError, sqlite3.Error):
        binding = None
    if binding is None or version and binding["version"] != version:
        raise ValueError("缺少本事项的调度、会话与当前 turn 绑定")
    entries = item.setdefault("execution_sessions", [])
    if binding not in entries:
        if len(entries) >= 32:
            raise ValueError("超过会话绑定上限")
        entries.append(binding)
    return binding


# JSON1 projects only scalar metering fields. Neither message content nor thread totals
# are materialized in Python or written to a database.
METER_SQL = """
WITH source(doc) AS (VALUES(CAST(? AS TEXT))), meter AS (
    SELECT doc, json_extract(doc,'$.type') IS 'token_usage_record' AS record
    FROM source WHERE json_valid(doc)
)
SELECT json_extract(doc,'$.payload.turn_id'), json_extract(doc,'$.timestamp'),
       CASE WHEN record THEN json_extract(doc,'$.payload.response_id') ELSE json_extract(doc,'$.payload.response.id') END,
       CASE WHEN NOT record THEN json_extract(doc,'$.payload.request_id') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.model') ELSE json_extract(doc,'$.payload.response.model') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.usage.input_tokens') ELSE json_extract(doc,'$.payload.response.usage.input_tokens') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.usage.cached_input_tokens') ELSE json_extract(doc,'$.payload.response.usage.input_tokens_details.cached_tokens') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.usage.cache_write_input_tokens') ELSE json_extract(doc,'$.payload.response.usage.input_tokens_details.cache_write_tokens') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.usage.output_tokens') ELSE json_extract(doc,'$.payload.response.usage.output_tokens') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.usage.reasoning_output_tokens') ELSE json_extract(doc,'$.payload.response.usage.output_tokens_details.reasoning_tokens') END,
       CASE WHEN record THEN json_extract(doc,'$.payload.usage.total_tokens') ELSE json_extract(doc,'$.payload.response.usage.total_tokens') END
FROM meter WHERE (record OR json_extract(doc,'$.payload.type')='response.completed')
"""


def decode(raw, engine, session, connection=None, turns=None, missing=None):
    if engine != "codex" or not (b'"response.completed"' in raw or b'"token_usage_record"' in raw):
        return None
    if connection is None:
        with closing(sqlite3.connect(":memory:")) as connection:
            return decode(raw, engine, session, connection, turns, missing)
    row = connection.execute(METER_SQL,(raw,)).fetchone()
    if not row:
        return None
    turn, ts, response, request, model, total, cached, written, output, reasoning, combined = row
    if not turn:
        if missing is not None:
            missing.add(None)
        return None
    if turns is not None and turn not in turns:
        return None
    if not (response or request):
        if missing is not None:
            missing.add(turn)
        return None
    for value in (total, cached, written, output, reasoning, combined):
        if value is not None:
            delivery.integer(value)
    if None not in (combined,total,output) and combined != total + output:
        raise ValueError("请求级总量不符")
    event = dict(engine=engine, session=session,model=model,turn=delivery.identifier(turn),ts=ts,
                 cache_read=cached,cache_write=written,new_input=total-cached-written if None not in (total,cached,written) else None,
                 output=output,reasoning=reasoning,provider_total=combined)
    if total is not None:
        event["_input_tokens"] = total
    for field, value in (("request",request),("response",response)):
        if value:
            event[field] = delivery.identifier(value)
    return event


def _reconcile_turn_events(raw_events):
    """Merge complementary cross-format records for the same call; leave conflicts unmerged for quarantine."""
    if len(raw_events) <= 1:
        for ev in raw_events:
            ev.pop("_input_tokens", None)
        return raw_events
    parent = list(range(len(raw_events)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_alias = {}
    for idx, ev in enumerate(raw_events):
        for k in ("request", "response"):
            if k in ev:
                key = (ev["turn"], k, ev[k])
                if key in by_alias:
                    r1, r2 = find(by_alias[key]), find(idx)
                    if r1 != r2:
                        parent[max(r1, r2)] = min(r1, r2)
                else:
                    by_alias[key] = idx
    components = defaultdict(list)
    for idx, ev in enumerate(raw_events):
        components[find(idx)].append(ev)
    fields = ("model", "cache_read", "cache_write", "new_input", "output", "reasoning",
              "provider_total", "_input_tokens", "request", "response")
    out = []
    for group in components.values():
        if len(group) == 1:
            single = dict(group[0])
            single.pop("_input_tokens", None)
            out.append(single)
            continue
        conflict = False
        for k in fields:
            vals = {ev[k] for ev in group if ev.get(k) is not None}
            if len(vals) > 1:
                conflict = True
                break
        if conflict:
            for ev in group:
                copy = dict(ev)
                copy.pop("_input_tokens", None)
                out.append(copy)
            continue
        merged = dict(group[0])
        for other in group[1:]:
            for k in fields:
                if merged.get(k) is None and other.get(k) is not None:
                    merged[k] = other[k]
            ts_m = delivery.parse_iso_ts(str(merged.get("ts") or ""))
            ts_o = delivery.parse_iso_ts(str(other.get("ts") or ""))
            if ts_o and (not ts_m or ts_o < ts_m):
                merged["ts"] = other["ts"]
        total_in = merged.pop("_input_tokens", None)
        if total_in is None and None not in (merged.get("provider_total"), merged.get("output")):
            total_in = merged["provider_total"] - merged["output"]
        if merged.get("new_input") is None and None not in (total_in, merged.get("cache_read"), merged.get("cache_write")):
            derived = total_in - merged["cache_read"] - merged["cache_write"]
            if derived < 0:
                raise ValueError("请求级总量不符")
            merged["new_input"] = derived
        if None not in (merged.get("provider_total"), merged.get("output"), merged.get("new_input"),
                        merged.get("cache_read"), merged.get("cache_write")):
            if merged["provider_total"] != (merged["new_input"] + merged["cache_read"]
                                           + merged["cache_write"] + merged["output"]):
                raise ValueError("请求级总量不符")
        out.append(merged)
    return out


@dataclass
class ScanResult:
    events: list
    notes: list
    files: dict
    scheduler_files: dict


def signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def scan_session(wp, engine, session, turns, result):
    path = log_path(wp, engine, session)
    if not path:
        result.notes.append("有调度绑定，缺供应商计量")
        return
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream, closing(sqlite3.connect(":memory:")) as connection:
        st = os.fstat(fd)
        result.files[path] = signature(st)
        end = st.st_size
        if not stat.S_ISREG(st.st_mode) or end > 32 * 1024 * 1024:
            result.notes.append("会话计量文件不可用或超过 32 MiB")
            return
        raw_events = []
        native_ids, missing, seen = set(), set(), set()
        while stream.tell() < end:
            line = stream.readline(min(1048577, end-stream.tell()))
            if not line.endswith(b"\n") or len(line) > 1048576:
                missing.update(turns)
                while line and not line.endswith(b"\n") and stream.tell() < end:
                    line = stream.readline(min(1048577, end-stream.tell()))
                continue
            if b'"session_meta"' in line:
                identity = connection.execute("""WITH source(doc) AS (VALUES(CAST(? AS TEXT)))
                    SELECT json_extract(doc,'$.payload.id') FROM source WHERE json_valid(doc)
                    AND json_extract(doc,'$.type')='session_meta'""",(line,)).fetchone()
                if identity:
                    native_ids.add(identity[0])
            event = decode(line,engine,session,connection,turns,missing)
            if event:
                raw_events.append(event)
                seen.add(event["turn"])
                if len(raw_events) > 8192:
                    result.notes.append("超出请求明细上限")
                    return
    if native_ids != {session}:
        result.notes.append("有调度绑定，计量来源会话未核实")
        return
    reconciled = _reconcile_turn_events(raw_events)
    if len(reconciled) > 2048:
        result.notes.append("超出请求明细上限")
        return
    events = []
    for event in reconciled:
        binding = turns[event["turn"]]
        events.append(dict(event, phase=binding["phase"], version=binding.get("version"),
                           dispatch=binding["dispatch"], native_task=binding["task"]))
    result.events.extend(events)
    if None in missing:
        result.notes.append("计量缺 turn，无法归属")
    for turn in turns:
        result.notes.append("部分请求无可靠标识" if turn in missing else "有请求回执" if turn in seen else "无请求级回执")


def scheduler_stamps(wp):
    stamps = {}
    for name in ("orchestration.db","agent-session-domain.db"):
        for suffix in ("","-wal"):
            path = wp.home_dir / ".orca" / (name + suffix)
            try:
                stamps[path] = signature(path.stat())
            except OSError:
                stamps[path] = None
    return stamps


def inventory(wp, item):
    try:
        return admission.expected_turns(wp,item)
    except (OSError,ValueError,sqlite3.Error):
        return set(), False


def prepare(wp,item):
    result = ScanResult([], [], {}, scheduler_stamps(wp))
    expected, complete = inventory(wp,item)
    groups = defaultdict(dict)
    bound = set()
    for b in item.get("execution_sessions",[]):
        if b.get("authority") == "dispatch" and admission.belongs(item,b):
            result.notes.append("有评审调度绑定，缺供应商计量" if b.get("phase") == "review" else "有调度绑定，缺供应商计量")
            continue
        identity = tuple(b.get(k) for k in ("task","dispatch","orca","session","turn"))
        if not admission.belongs(item,b) or complete and identity not in expected:
            result.notes.append("缺调度 turn 绑定")
            continue
        bound.add(identity)
        turns = groups[b["engine"],b["session"]]
        if b["turn"] in turns and turns[b["turn"]] != b:
            result.notes.append("同一 turn 的调度绑定冲突")
            turns[b["turn"]] = None
        else:
            turns[b["turn"]] = b
    if expected - bound or not complete:
        result.notes.append("缺调度 turn 绑定")
    if admission.unmetered_coordinator(item):
        result.notes.append("总控直接执行缺可归属计量")
    for (engine,session),turns in groups.items():
        try:
            scan_session(wp,engine,session,{k:v for k,v in turns.items() if v},result)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            result.notes.append("来源不可读或格式不足")
    newer = scheduler_stamps(wp)
    if newer != result.scheduler_files:
        if inventory(wp,item) != (expected,complete):
            result.notes.append("采集期间调度变化，覆盖未知")
        result.scheduler_files = newer
    return result


@contextmanager
def prepared_task(wp,task,repo=None,select=None):
    """Read provider files without writer locks. Revalidate the item and file versions before booking."""
    from agent_ops import queue, rsi
    for _ in range(2):
        snapshot = next((i for i in queue.read_queue_snapshot(wp) if i["id"]==task),None)
        if snapshot is None or repo is not None and snapshot.get("repo") != repo:
            raise queue.QueueNotFoundError("找不到事项绑定")
        prepared = prepare(wp,snapshot)
        result = select(prepared) if select else prepared
        with queue._queue_lock(wp):
            items = queue.read_queue_snapshot(wp)
            item = next((i for i in items if i["id"]==task),None)
            if item != snapshot:
                continue
            with rsi.metrics_lock(wp):
                try:
                    if any(signature(path.stat()) != stamp for path,stamp in prepared.files.items()):
                        continue
                except FileNotFoundError:
                    continue
                if scheduler_stamps(wp) != prepared.scheduler_files:
                    prepared.notes.append("结算期间调度变化，覆盖未知")
                yield item,items,result
                return
    raise queue.QueueConflictError("采集期间工单或计量文件持续变化，请重试")


def collect_locked(wp,item,now,prepared):
    count = None
    notes = list(prepared.notes)
    if prepared.events:
        count, missing_fields = delivery.collect_task_locked(wp, item, prepared.events, now, notes)
        if missing_fields:
            notes.append("请求计量分项缺失")
    complete = bool(count and notes and all(note == "有请求回执" for note in notes))
    return {"binding_schema":2, "coverage_complete":complete, "requests_seen":count, "sessions":sum(admission.belongs(item,b) for b in item.get("execution_sessions", [])),
            "sources":notes or ["缺调度 turn 绑定"]}


def attach(wp, task, phase, version):
    from agent_ops import queue
    with queue._queue_lock(wp):
        items = queue.read_queue_snapshot(wp)
        item = next((r for r in items if r["id"] == task and r["status"] == "running"), None)
        if not item:
            raise ValueError("缺少进行中事项")
        enroll(wp, item, phase, version)
        queue._write_items_atomic(wp, items)


def collect_task(wp, task, repo):
    with prepared_task(wp,task,repo) as (item,_,prepared):
        return collect_locked(wp,item,datetime.now(timezone.utc),prepared)
