"""Orca 本地调度库（`~/.orca/orchestration.db`）只读准入核验（SQLite `?mode=ro`，绝不读取消息正文或任务规格）。

用于证明：
1. 工单恢复/交接操作确实来自原总控或已接管全部关联 Run 的合法接班会话；
2. 写手与首审评审分属独立派发的受管会话（核验首审盲审独立性，防止自写自审覆盖首审结论）。
"""
import json
import os
import sqlite3
from contextlib import closing

from .core import PHASES, WRITER_PHASES, identifier


def db(wp, name):
    path = wp.home_dir / ".orca" / name
    if path.resolve() != path.absolute():
        raise ValueError("Orca 元数据目录不可验证")
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.5))


def transferred(wp,item,caller):
    """Prove a recovery via the current owner of every previously registered Orca run."""
    links = item.get("scheduled_tasks",[])
    if not links or not caller:
        return False
    try:
        caller = identifier(caller)
        with db(wp,"orchestration.db") as con:
            for link in links:
                task_id, run_id = link.get("task"), link.get("run")
                if not task_id or not run_id:
                    return False
                row = con.execute("""SELECT r.coordinator_orca_session_id FROM runs r JOIN tasks t ON t.run_id=r.id
                    WHERE t.id=? AND r.id=?""",(task_id,run_id)).fetchone()
                if row != (caller,):
                    return False
    except (ValueError,OSError,sqlite3.Error):
        return False
    return True


def register(wp, item, items, native_task, phase, version):
    native_task = identifier(native_task)
    raw_caller = os.environ.get("ORCA_AGENT_SESSION_ID")
    caller = identifier(raw_caller) if raw_caller else None
    if not caller or caller != item.get("coordinator_session"):
        raise ValueError("须由开工总控登记原生任务")
    with db(wp, "orchestration.db") as con:
        row = con.execute("""SELECT t.run_id,r.coordinator_orca_session_id
            FROM tasks t JOIN runs r ON r.id=t.run_id WHERE t.id=?""", (native_task,)).fetchone()
        launched = con.execute("SELECT 1 FROM dispatch_contexts WHERE task_id=? LIMIT 1",(native_task,)).fetchone()
    if not row or row[1] != caller:
        raise ValueError("原生任务与总控不符")
    link = dict(task=native_task, run=row[0], phase=phase, version=identifier(version) if version else None)
    for other in items:
        for existing in other.get("scheduled_tasks", []):
            if existing["task"] == native_task:
                if other["id"] == item["id"] and existing == link:
                    return
                raise ValueError("原生任务已关联另一事项、阶段或版本")
    if launched:
        raise ValueError("已派发的原生任务不能追补绑定")
    item.setdefault("scheduled_tasks", []).append(link)


def current(wp, item, identity, phase):
    if not identity:
        return None
    engine, session, orca = identity
    if engine != "codex":
        # PHASES imported from .core
        if phase not in PHASES:
            return None
        # Scheduler authority comes from a unique live assignment; this is not a metering turn.
        with db(wp, "orchestration.db") as con:
            rows = con.execute("""SELECT id,task_id,run_id,assignee_handle FROM dispatch_contexts WHERE
                assignee_orca_session_id=? AND status='dispatched' AND capability_revoked_at IS NULL""",(orca,)).fetchall()
        if len(rows) != 1:
            return None
        dispatch,task,run,handle = rows[0]
        if not handle or handle != os.environ.get("ORCA_TERMINAL_HANDLE"):
            return None
        link = next((l for l in item.get("scheduled_tasks",[]) if
                     (l["task"],l["run"],l["phase"]) == (task,run,phase)),None)
        if not link:
            return None
        binding = dict(authority="dispatch",queue_item=item["id"],engine="orca",session=orca,orca=orca,
                       dispatch=identifier(dispatch),task=task,run=run,turn=None,phase=phase,version=link["version"])
        if engine != "orca":
            binding["native_engine"] = engine
            binding["native_session"] = session
        return binding
    with db(wp, "agent-session-domain.db") as con:
        rows = con.execute("""SELECT DISTINCT
            json_extract(a.admission_body_json,'$.from.orchestration.taskId'),
            json_extract(a.admission_body_json,'$.from.orchestration.dispatchId'),
            json_extract(a.admission_body_json,'$.from.orchestration.runId'),a.codex_turn_id
            FROM journal_chat_state s JOIN journal_items i ON
             i.session_id=s.session_id AND i.epoch=s.epoch AND i.item_id=s.derived_turn_item_id
            JOIN journal_submission_attempts a ON a.session_id=s.session_id AND a.epoch=s.epoch
             AND a.codex_turn_id=i.provider_turn_id
            WHERE s.session_id=? AND a.codex_thread_id=? AND a.dispatch_state='accepted'""",
            (orca,session)).fetchall()
    if len(rows) != 1:
        return None
    native_task, dispatch, run, turn = rows[0]
    link = next((l for l in item.get("scheduled_tasks",[]) if l["task"] == native_task and l["run"] == run and l["phase"] == phase),None)
    if not link:
        return None
    with db(wp, "orchestration.db") as con:
        verified = con.execute("""SELECT 1 FROM dispatch_contexts WHERE id=? AND task_id=? AND run_id=?
            AND assignee_orca_session_id=? AND status='dispatched' AND capability_revoked_at IS NULL""",
            (dispatch,native_task,run,orca)).fetchone()
    if not verified:
        return None
    return dict(queue_item=item["id"], engine=engine, session=session, orca=orca, dispatch=identifier(dispatch),
                task=native_task, run=run, turn=identifier(turn), phase=phase, version=link["version"])


def writer_session(wp,item,review):
    # WRITER_PHASES imported from .core
    if review["orca"] in item.get("coordinator_writers",[]):
        return True
    native_writers = set(item.get("coordinator_native_writers",[]))
    if native_writers.intersection(filter(None,(review.get("session"),review.get("native_session")))):
        return True
    if item.get("start_phase") in WRITER_PHASES and item.get("start_session") == review["orca"]:
        return True
    known_writer = bool(item.get("coordinator_writers")) or bool(
        item.get("start_session") and item.get("start_phase") in WRITER_PHASES)
    for b in item.get("execution_sessions",[]):
        if b.get("phase") not in WRITER_PHASES:
            continue
        if belongs(item,b):
            known_writer = True
        if (b.get("orca") and b.get("orca") == review["orca"]
                or b.get("session") and b.get("session") == review["session"]
                or b.get("native_session") and b.get("native_session") in {review.get("session"),review.get("native_session")}):
            return True
    cur_handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    with db(wp,"orchestration.db") as scheduler:
        for link in item.get("scheduled_tasks",[]):
            if link["phase"] not in WRITER_PHASES:
                continue
            rows = scheduler.execute("""SELECT id,assignee_orca_session_id,assignee_handle FROM dispatch_contexts
                WHERE task_id=? AND run_id=?""",(link["task"],link.get("run"))).fetchall()
            for dispatch,orca,handle in rows:
                known_writer = True
                if not orca or orca == review["orca"] or (handle and cur_handle and handle == cur_handle):
                    return True
                if review["engine"] == "codex":
                    with db(wp,"agent-session-domain.db") as journal:
                        found = journal.execute("""SELECT 1 FROM journal_submission_attempts WHERE session_id=?
                            AND codex_thread_id=? AND dispatch_state='accepted'
                            AND json_extract(admission_body_json,'$.from.orchestration.dispatchId')=? LIMIT 1""",
                            (orca,review["session"],dispatch)).fetchone()
                    if found:
                        return True
    if not known_writer:
        raise ValueError("缺少可核验的写手身份，首审独立性未知")
    return False


def belongs(item, binding):
    dispatch_bound = (binding.get("authority") == "dispatch" and binding.get("phase") in PHASES
                      and binding.get("orca") and binding.get("session") == binding["orca"])
    return bool(binding.get("dispatch") and (binding.get("turn") or dispatch_bound) and binding.get("queue_item") == item["id"] and
                any(link["task"] == binding.get("task") and link["phase"] == binding.get("phase") and
                    link.get("version") == binding.get("version") for link in item.get("scheduled_tasks", [])))


def unmetered_coordinator(item):
    """True when the coordinator entered a direct non-coordination phase without a verified turn binding."""
    direct_phases = set(item.get("coordinator_phases", []))
    for field in ("start_phase", "active_phase"):
        val = item.get(field)
        if val and val != "coordination":
            direct_phases.add(val)
    writers = set(item.get("coordinator_writers", []))
    if not direct_phases and not writers:
        return False
    bound_sessions = {
        (b.get("orca"), b.get("phase"))
        for b in item.get("execution_sessions", [])
        if b.get("turn") and belongs(item, b) and b.get("orca")
    }
    coord = item.get("coordinator_session") or item.get("start_session")
    if writers and any(not any(orca == w for orca, _ in bound_sessions) for w in writers):
        return True
    if direct_phases and (not coord or any((coord, ph) not in bound_sessions for ph in direct_phases)):
        return True
    return False


def expected_turns(wp, item):
    """Enumerate accepted submission identities for explicitly registered native tasks only."""
    links = item.get("scheduled_tasks", [])
    if not links:
        return set(), False
    review_receipts = {(b["task"],b["dispatch"],b["orca"]) for b in item.get("execution_sessions",[])
                       if b.get("authority") == "dispatch" and belongs(item,b)}
    expected = set()
    complete = True
    sessions = {}
    with db(wp, "orchestration.db") as scheduler:
        for link in links:
            dispatches = scheduler.execute(
                "SELECT id,assignee_orca_session_id FROM dispatch_contexts WHERE task_id=? AND run_id=?",
                (link["task"], link.get("run"))).fetchall()
            if not dispatches:
                complete = False
            for dispatch, orca in dispatches:
                if (link["task"],dispatch,orca) in review_receipts:
                    continue
                sessions.setdefault(orca, {})[dispatch] = (link["task"], link["run"])
    if not sessions:
        return expected, complete
    with db(wp, "agent-session-domain.db") as journal:
        for orca, dispatched in sessions.items():
            observed = set()
            for task, run, dispatch, session, turn in journal.execute("""
                    SELECT DISTINCT json_extract(admission_body_json,'$.from.orchestration.taskId'),
                        json_extract(admission_body_json,'$.from.orchestration.runId'),
                        json_extract(admission_body_json,'$.from.orchestration.dispatchId'),
                        codex_thread_id,codex_turn_id FROM journal_submission_attempts
                    WHERE session_id=? AND dispatch_state='accepted'
                        AND json_extract(admission_body_json,'$.from.orchestration.dispatchId')
                            IN (SELECT value FROM json_each(?))""", (orca, json.dumps(list(dispatched)))):
                if dispatched.get(dispatch) != (task,run):
                    continue
                if not session or not turn:
                    complete = False
                    continue
                observed.add(dispatch)
                expected.add((task, dispatch, orca, session, turn))
            if dispatched.keys() - observed:
                complete = False
    return expected, complete
