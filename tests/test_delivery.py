import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_ops import delivery, execution, queue, rsi
from agent_ops.rsi import metrics as rsi_metrics
from agent_ops.paths import WorkspacePaths


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wp = WorkspacePaths.from_env(tmp.name, home_dir=tmp.name)
        self.wp.local_dir.mkdir()
        self.now = datetime.now(timezone.utc)
        self.start = (self.now - timedelta(hours=1)).isoformat()
        self.event = dict(request="r1", response="s1", engine="codex", model="m", version="v1", session="s",
                          phase="coding", ts=self.now.isoformat(), new_input=20, cache_read=30, cache_write=5,
                          output=20, reasoning=10)
        self.items = [dict(id=name, repo="tools", status="running", started_at=self.start) for name in ("t", "t2")]
        queue._write_items_atomic(self.wp, self.items)

    def native_task(self, worker, coordinator):
        root=self.wp.home_dir/".orca"
        root.mkdir(exist_ok=True)
        with sqlite3.connect(root/"orchestration.db") as c:
            c.executescript("""CREATE TABLE IF NOT EXISTS tasks(id TEXT,run_id TEXT);
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                CREATE TABLE IF NOT EXISTS dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);""")
            c.execute("INSERT OR IGNORE INTO runs VALUES ('run',?)",(coordinator,))
            c.execute("INSERT INTO tasks VALUES (?,'run')",("task-"+worker,))

    def dispatch(self, worker, orca, native=None, turn="turn"):
        root=self.wp.home_dir/".orca"
        with sqlite3.connect(root/"orchestration.db") as c:
            c.execute("INSERT INTO dispatch_contexts VALUES (?,?,'run',?,'dispatched',null,?)",("dispatch-"+worker,"task-"+worker,orca,"handle-"+orca))
        with sqlite3.connect(root/"agent-session-domain.db") as c:
            c.executescript("""CREATE TABLE IF NOT EXISTS journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                CREATE TABLE IF NOT EXISTS journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                CREATE TABLE IF NOT EXISTS journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,
                    dispatch_state TEXT,admission_body_json TEXT);""")
            c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES (?,1,?)",(orca,turn))
            c.execute("INSERT INTO journal_items VALUES (?,1,?,?)",(orca,turn,turn))
            origin={"from":{"orchestration":{"taskId":"task-"+worker,"dispatchId":"dispatch-"+worker,"runId":"run"}}}
            c.execute("INSERT INTO journal_submission_attempts VALUES (?,1,?,?,'accepted',?)",(orca,turn,native or worker,json.dumps(origin)))

    @staticmethod
    def review_fixture(item):
        q=item["quality"]
        item["first_review_receipt"]=dict(queue_item=item["id"],session=q["review_session"],revision=q["review_version"],
            dispatch=q["review_evidence"],turn="turn",verdict=q["first_review"])
        item["scheduled_tasks"]=[dict(task="native-review",phase="review",version=None)]
        item["execution_sessions"]=[dict(queue_item=item["id"],task="native-review",session=q["review_session"],turn="turn",phase="review",dispatch=q["review_evidence"])]

    @staticmethod
    def meter_fixture(item,event):
        item.setdefault("scheduled_tasks",[]).append(dict(task="code",phase="coding",version=event["version"]))
        item.setdefault("execution_sessions",[]).append(dict(queue_item=item["id"],task="code",phase="coding",
            version=event["version"],session=event["session"],turn="tx",dispatch="dc"))
        event.update(native_task="code",turn="tx",dispatch="dc")
        return event

    def source(self, item=0, session="s", **changes):
        e = dict(self.event,session=session,**changes)
        directory = self.wp.codex_sessions_dir / "2026/01/01"
        directory.mkdir(parents=True,exist_ok=True)
        path = directory / ("rollout-test-" + session + ".jsonl")
        if not path.exists():
            path.write_text(self.meta(session))
        st = path.stat()
        binding = dict(queue_item=self.items[item]["id"], task="native",dispatch="d",turn="turn",engine="codex",session=session,orca="worker",phase=e["phase"],version=e["version"],
                       offset=0,inode=st.st_ino,device=st.st_dev)
        self.items[item].setdefault("scheduled_tasks",[]).append(dict(task="native",phase=e["phase"],version=e["version"]))
        self.items[item].setdefault("execution_sessions",[]).append(binding)
        queue._write_items_atomic(self.wp,self.items)
        with path.open("a") as f:
            f.write(json.dumps(self.codex_line(e))+"\n")
        return path

    @staticmethod
    def meta(session):
        return json.dumps(dict(type="session_meta",payload=dict(id=session)))+"\n"

    @staticmethod
    def codex_line(e):
        total = e["new_input"]+e["cache_read"]+e["cache_write"] if e["cache_write"] is not None else None
        return dict(timestamp=e["ts"],payload=dict(type="response.completed",turn_id=e.get("turn","turn"),request_id=e["request"],response=dict(
            id=e["response"],model=e["model"],usage=dict(input_tokens=total,
            input_tokens_details=dict(cached_tokens=e["cache_read"],cache_write_tokens=e["cache_write"]),
            output_tokens=e["output"],output_tokens_details=dict(reasoning_tokens=e["reasoning"])))))

    def store(self, task="t", **changes):
        event = dict(self.event, **changes)
        return delivery.store_usage(self.wp, task, "tools", dict(task=task, repo="tools", events=[event]), self.now)

    def metrics(self):
        return [json.loads(l) for l in self.wp.metrics_file.read_text().splitlines()]

    def test_parallel_cross_session_aliases(self):
        for session in ("aa","bb"):
            self.source(session=session)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda s: self.store(session=s), ("aa", "bb")))
        row, = self.metrics()
        event, = row["usage_events"]
        self.assertEqual(sum(event[k] for k in delivery.TOKEN_FIELDS), 75)
        self.assertNotIn("r1", json.dumps(row))
        with self.assertRaises(ValueError):
            self.store("t2")

    def test_cross_task_time_window_and_malformed_input(self):
        for patch in (dict(ts=(self.now-timedelta(days=1)).isoformat()), dict(content="sensitive"),
                      dict(output=-1), dict(reasoning=21)):
            with self.assertRaises(ValueError):
                self.store(**patch)
        self.assertFalse(self.wp.metrics_file.exists())

    def test_missing_tokens_stay_unknown(self):
        self.source(cache_write=None)
        self.store(cache_write=None,new_input=None)
        self.assertIsNone(self.metrics()[0]["usage_events"][0]["cache_write"])

    def test_archive_replay(self):
        self.source()
        self.store()
        rsi.prune_metrics(self.wp, now=self.now, max_active_records=0)
        with self.assertRaises(ValueError):
            self.store()

    def test_quality_minimums(self):
        for values in ([True]*29, [True]*89+[None]*11):
            self.assertEqual(delivery.measure(values, len(values), "min", .8)["status"], "不足")
        self.assertEqual(delivery.measure([True]*30, 30, "min", .8)["status"], "达标")

    def test_legacy_and_cancelled(self):
        self.items[0].update(status="done", updated_at=self.start)
        self.items[1].update(status="cancelled", updated_at=self.start)
        queue._write_items_atomic(self.wp, self.items)
        result = delivery.summary(self.wp, [dict(ts=self.start)], self.now, 7)
        self.assertEqual((result["n"], result["cancelled"], result["unattributed"], result["legacy_untrusted"]), (2,1,2,1))
        self.assertEqual(result["cohorts"][0]["cost_status"], "不足")

    def test_followup_preserves_closure(self):
        closed = (self.now-timedelta(days=8)).isoformat()
        self.items[0].update(status="done", updated_at=closed, quality={"version":"v1"})
        queue._write_items_atomic(self.wp, self.items)
        delivery.observe(self.wp, "t", "tools", dict(version="v1", observed_at=self.now.isoformat(), seven_day_defect=False), self.now)
        self.assertEqual(queue.read_queue_snapshot(self.wp)[0]["updated_at"], closed)

    def test_provider_receipt_filters_metadata(self):
        # Use a private home, never the live provider directory.
        self.wp = WorkspacePaths.from_env(self.wp.workspace_root, home_dir=self.wp.workspace_root)
        directory = self.wp.claude_projects_dir / "isolated-fixture"
        directory.mkdir(parents=True)
        (directory/"session.jsonl").write_text(json.dumps(dict(type="assistant", sessionId="session",
            timestamp=self.now.isoformat(), requestId="req", message=dict(id="res", model="m", content="discard-me",
            usage=dict(input_tokens=3, cache_read_input_tokens=5, cache_creation_input_tokens=1, output_tokens=2))))+"\n")
        st=(directory/"session.jsonl").stat()
        self.items[0]["execution_sessions"]=[dict(engine="claude",session="session",phase="review",version="v1",
            offset=0,device=st.st_dev,inode=st.st_ino)]
        queue._write_items_atomic(self.wp,self.items)
        manifest = dict(task="t",repo="tools",engine="claude",session="session",requests=["req"],phase="review",version="v1")
        # A provider receipt alone does not establish an Orca scheduling turn.
        with self.assertRaises(ValueError):
            delivery.from_provider_log(self.wp, manifest)
        self.assertFalse(self.wp.metrics_file.exists())

    def test_cohort_baseline_and_missing_population(self):
        items, usage = [], []
        for version, size, days_ago in (("v0",100,8), ("v1",70,1)):
            for n in range(30):
                tid = f"{version}-{n}"
                q = dict(version=version,baseline="v0",model="m",risk="A",size="small",task_type="tool",
                         complete_usage=True, request_count=1, first_review="pass", review_rounds=1,
                         review_session="review",review_version="rev",review_evidence="ref",pull_requests={str(n+1):True})
                items.append(dict(id=tid,repo="tools",status="done",updated_at=(self.now-timedelta(days=days_ago)).isoformat(),quality=q))
                self.review_fixture(items[-1])
                event = dict(self.event,version=version,new_input=size,cache_read=0,cache_write=0,output=0,reasoning=0)
                usage.append(dict(task=tid,repo="tools",kind="usage",usage_events=[self.meter_fixture(items[-1],event)]))
        queue._write_items_atomic(self.wp, items)
        group = next(g for g in delivery.summary(self.wp, usage, self.now, 7)["cohorts"] if g["version"] == "v1")
        self.assertEqual(group["cost_status"], "达标")
        self.assertEqual(group["metrics"]["first_ci"]["n"], 30)
        self.assertEqual(group["baseline_cost"]["p90"], 100)
        for n in range(4):
            items.append(dict(id=f"c{n}",repo="tools",status="cancelled",updated_at=self.now.isoformat()))
        queue._write_items_atomic(self.wp, items)
        result = delivery.summary(self.wp, usage, self.now, 7)
        self.assertEqual(result["cohorts"][0]["cost_status"], "不足")
        self.assertEqual(result["cohorts"][0]["metrics"]["first_pass"]["status"], "不足")

    def test_real_cli_delivery_and_preflight(self):
        import os
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from agent_ops import cli as entry
        def cli(*args, payload=None, text=""):
            out=io.StringIO()
            with patch.object(WorkspacePaths,"from_env",return_value=self.wp), patch("sys.stdin",io.StringIO(
                    json.dumps(payload) if payload is not None else text)), redirect_stdout(out):
                self.assertEqual(entry.main(list(args)),0)
            return out.getvalue()
        session = "coordinator-native"
        env = patch.dict(os.environ,dict(CODEX_THREAD_ID=session,ORCA_AGENT_SESSION_ID="leader"))
        env.start()
        self.addCleanup(env.stop)
        directory=self.wp.codex_sessions_dir/"2026/01/01"
        directory.mkdir(parents=True)
        log=directory/("rollout-isolated-"+session+".jsonl")
        log.touch()
        self.wp.task_queue_file.unlink()
        spec = self.wp.workspace_root/"isolated.md"
        spec.write_text("isolated fixture")
        def start(name):
            ticket = json.loads(cli("queue", "add", "--title", name, "--repo", "tools", "--spec", str(spec),
                                    "--domain", "export", "--json"))["item"]["id"]
            return ticket, cli("queue", "start", ticket)
        tid, message = start("offline-first")
        self.assertNotIn("导出", message)
        ts = datetime.now(timezone.utc).isoformat()
        dispatch_spec = cli("queue","dispatch-spec",tid,"--phase","review","--version","v1",text="independent review")
        self.assertIn(f"queue attach {tid} --phase review --version v1",dispatch_spec)
        coding_log=directory/"rollout-isolated-coder.jsonl"
        coding_log.touch()
        self.native_task("coder","leader")
        cli("queue","link-task",tid,"--orca-task","task-coder","--phase","coding","--version","v1")
        self.dispatch("coder","code-worker")
        with patch.dict(os.environ,dict(CODEX_THREAD_ID="coder",ORCA_AGENT_SESSION_ID="code-worker")):
            cli("queue","attach",tid,"--phase","coding","--version","v1")
        review_log=directory/"rollout-isolated-reviewer.jsonl"
        review_log.touch()
        self.native_task("reviewer","leader")
        cli("queue","link-task",tid,"--orca-task","task-reviewer","--phase","review","--version","v1")
        self.dispatch("reviewer","review-worker")
        with patch.dict(os.environ,dict(CODEX_THREAD_ID="reviewer",ORCA_AGENT_SESSION_ID="review-worker")):
            cli("queue","attach",tid,"--phase","review","--version","v1")
            cli("queue","review-result",tid,"--revision","r2","--verdict","conditional")
        log.write_text(json.dumps(self.codex_line(dict(self.event, ts=ts,request="leader-req",response="leader-res")))+"\n")
        coding_log.write_text(self.meta("coder")+json.dumps(self.codex_line(dict(self.event, ts=ts, request="code-req", response="code-res")))+"\n")
        review_log.write_text(self.meta("reviewer")+json.dumps(self.codex_line(dict(self.event, ts=ts)))+"\n")
        self.assertIn('"requests_seen": 2',cli("rsi","record","--auto-sessions","--task",tid,"--repo","tools"))
        incident = dict(incident="i1",domain="export",risk="A",module="png",trigger="render",
                        expected="png-file",evidence="fixture",status="verified",scenario="png-export",root="r1",
                        miss="weak-assertion",version="r2",at=ts)
        quality = dict(version="v1",baseline="v0",model="m",risk="A",size="s",task_type="tooling",
                       complete_usage=True,request_count=2,defects=[incident],first_review="conditional")
        receipt = json.loads(cli("queue","done",tid,"--no-quota","--json","--quality-stdin",payload=quality))
        self.assertEqual(sum(receipt["item"]["token_totals"].values()), 150)
        next_id, message = start("offline-next")
        self.assertIn("同次导出失败", message)
        self.assertIn("同次导出失败", cli("brief","--checks-for",next_id))
        self.assertIn("交付核算", cli("audit","--no-quota","--no-ci","--no-write"))
        self.assertFalse(self.wp.audit_report_file.exists())
        rsi.prune_metrics(self.wp, max_active_records=0)
        group = delivery.summary(self.wp, [], datetime.now(timezone.utc), 7)["cohorts"][0]
        self.assertEqual(group["cost"]["median"], 150)

    def test_r1_unbound_wrong_task_first_is_rejected(self):
        self.source(item=1)
        with self.assertRaises(ValueError):
            self.store("t")
        self.assertFalse(self.wp.metrics_file.exists())
        self.store("t2")
        self.assertEqual(self.metrics()[0]["task"],"t2")

    def test_r1_normal_start_enrolment(self):
        from unittest.mock import patch
        self.items[0].update(status="queued", serial_group="first")
        self.items[1].update(serial_group="second")
        queue._write_items_atomic(self.wp, self.items)
        with patch.dict("os.environ", {"CODEX_THREAD_ID":"isolated-native","ORCA_AGENT_SESSION_ID":"isolated-orca"}):
            row = queue.start_task("t", self.wp)
        self.assertEqual(row["coordinator_session"],"isolated-orca")
        self.assertFalse(row.get("execution_sessions"))

    def test_r1_close_precision(self):
        end = self.now.replace(microsecond=900000)
        self.assertEqual(datetime.fromisoformat(queue.utc_now_iso(end)), end)

    def test_r1_archive_offset(self):
        a = self.now.replace(hour=2,minute=0,second=0,microsecond=0)-timedelta(days=1)
        b = a + timedelta(hours=7)
        local = timezone(timedelta(hours=8))
        events = [dict(ts=a.astimezone(local).isoformat()),dict(ts=b.isoformat())]
        self.wp.metrics_file.write_text(json.dumps(dict(kind="usage", ts=a.isoformat(),usage_events=events))+"\n")
        rsi.prune_metrics(self.wp, now=self.now, max_active_records=0)
        floor = json.loads(self.wp.weekly_archive_file.read_text())["usage_floor"]
        self.assertEqual(datetime.fromisoformat(floor), b)
        self.items[0]["started_at"]=(a-timedelta(hours=1)).isoformat()
        self.source(ts=b.isoformat())
        with self.assertRaisesRegex(ValueError,"归档"):
            self.store(ts=b.isoformat())
        self.assertEqual(self.metrics(),[])

    def test_r1_group_coverage(self):
        items, usage = [], []
        for ver,n,size,blind,days in (("v0",30,"small",True,8),("v1",30,"small",False,1),("v1",270,"big",True,1)):
            for j in range(n):
                tid = f"{ver}-{size}-{j}"
                q = dict(version=ver, baseline="v0",model="m",risk="A",size=size,task_type="tool",
                         review_rounds=1,pull_requests={str(j+1):True},complete_usage=True,request_count=1)
                if blind:
                    q.update(first_review="pass",review_session="s",review_version="v",review_evidence="e")
                items.append(dict(id=tid,repo="tools",status="done",updated_at=(self.now-timedelta(days=days)).isoformat(),quality=q))
                if blind:
                    self.review_fixture(items[-1])
                usage.append(dict(task=tid,repo="tools",kind="usage",usage_events=[self.meter_fixture(items[-1],dict(self.event,version=ver,new_input=200 if ver=="v0" else 10))]))
        queue._write_items_atomic(self.wp,items)
        result=delivery.summary(self.wp,usage,self.now,7)
        g=next(g for g in result["cohorts"] if g["version"]=="v1" and "small" in g["cohort"])
        self.assertEqual((g["cost_status"],g["metrics"]["first_ci"]["status"]),("不足","不足"))

    def test_r1_missing_not_zero(self):
        from agent_ops import brief
        self.wp.metrics_file.write_text(json.dumps(dict(task="ci-only",repo="tools",kind="code",ts=self.now.isoformat(),ci_first_pass=True))+"\n")
        report=rsi.analyze_snapshot(paths=self.wp,now=self.now,publish=False,health_snapshot=([],[]))
        self.assertIn("额度：未知",report)
        self.assertNotIn("合计 `0`",report)
        self.assertIn("盲审未知",brief.generate_brief(paths=self.wp,include_live_quota=False))

    def test_conflicting_native_sessions_quarantined_in_both_orders(self):
        for order in (("aa","bb"),("bb","aa")):
            with self.subTest(order=order):
                self.wp.metrics_file.unlink(missing_ok=True)
                self.items[0]["execution_sessions"]=[]
                self.source(session="aa",output=30)
                self.source(session="bb",output=40)
                for s in order:
                    with self.assertRaises(ValueError):
                        self.store(session=s,output=30 if s=="aa" else 40)
                row,=self.metrics()
                self.assertEqual(row["usage_events"],[])
                self.assertEqual(len(row["usage_conflicts"]),1)

    def test_subsecond_late_report(self):
        end=self.now.replace(microsecond=900000)
        self.now=end+timedelta(seconds=2)
        ts=end.replace(microsecond=500000).isoformat()
        self.items[0].update(status="done", updated_at=queue.utc_now_iso(end))
        self.source(ts=ts)
        self.store(ts=ts)
        self.assertEqual(len(self.metrics()[0]["usage_events"]),1)

    def test_real_binary_plain_done_collects_distinct_worker_requests(self):
        import os
        import subprocess
        import sys

        # Run the repository executable in separate interpreters, redirecting only its
        # provider discovery to the private fixture (the real user's home is untouched).
        script = ("import runpy,sys; from pathlib import Path; "
                  "private=Path(sys.argv.pop(1)); Path.home=classmethod(lambda cls:private); "
                  "exe=sys.argv.pop(1); sys.argv[0]=exe; runpy.run_path(exe,run_name='__main__')")
        def run(session, *args, stdin=""):
            env=dict(os.environ, AGENT_OPS_WORKSPACE=str(self.wp.workspace_root), ORCA_AGENT_SESSION_ID="orca-"+session,
                     CODEX_THREAD_ID=session)
            return subprocess.run([sys.executable,"-c",script,str(self.wp.home_dir),str(self.wp.package_root/"bin/agent-ops"),*args],
                                  env=env,input=stdin,capture_output=True,text=True,check=True).stdout
        self.wp.task_queue_file.unlink()
        spec=self.wp.workspace_root/"spec.md"
        spec.write_text("fixture")
        directory=self.wp.codex_sessions_dir/"2026/01/01"
        directory.mkdir(parents=True)
        for session in ("leader","writer","reviewer"):
            (directory/f"rollout-f-{session}.jsonl").touch()
        tid=json.loads(run("leader","queue","add","--title","isolated","--repo","tools","--spec",str(spec),"--json"))["item"]["id"]
        run("leader","queue","start",tid,"--version","v1")
        for session,phase in (("writer","coding"),("reviewer","review")):
            text=run("leader","queue","dispatch-spec",tid,"--phase",phase,"--version","v1",stdin="independent scope")
            self.assertIn(f"queue attach {tid} --phase {phase}",text)
            self.native_task(session,"orca-leader")
            run("leader","queue","link-task",tid,"--orca-task","task-"+session,"--phase",phase,"--version","v1")
            self.dispatch(session,"orca-"+session)
            run(session,"queue","attach",tid,"--phase",phase,"--version","v1")
            e=dict(self.event,request="req-"+session,response="res-"+session,ts=datetime.now(timezone.utc).isoformat())
            (directory/f"rollout-f-{session}.jsonl").write_text(self.meta(session)+json.dumps(self.codex_line(e))+"\n")
        item=json.loads(run("leader","queue","done",tid,"--no-quota","--json"))["item"]
        self.assertEqual(item["usage_collection"]["requests_seen"],2)
        self.assertNotIn("quality",item)
        self.assertEqual({e["phase"] for e in self.metrics()[0]["usage_events"]},{"coding","review"})

    def test_same_leader_overlapping_tasks_fences_earlier_range(self):
        from unittest.mock import patch
        path=self.source(item=0)
        self.items[1].update(status="queued",serial_group="other")
        queue._write_items_atomic(self.wp,self.items)
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"worker","CODEX_THREAD_ID":"s"}):
            second=queue.start_task("t2",self.wp)
        self.assertFalse(second.get("execution_sessions"))
        with path.open("a") as f:
            f.write(json.dumps(self.codex_line(dict(self.event,request="r2",response="s2",turn="another")))+"\n")
        result=execution.collect_task(self.wp,"t","tools")
        self.assertEqual(result["requests_seen"],1)
        self.assertIn("有请求回执",result["sources"])
        self.assertIn("缺调度 turn 绑定",result["sources"])

    def test_r2_usage_record(self):
        event=execution.decode(json.dumps(dict(type="token_usage_record",timestamp=self.now.isoformat(),
            payload=dict(response_id="rr",turn_id="tt",model="m",usage=dict(input_tokens=100,cached_input_tokens=30,
            cache_write_input_tokens=10,output_tokens=12,reasoning_output_tokens=3,total_tokens=112),
            thread_token_usage={"input_tokens":999999}))).encode(),"codex","s")
        self.assertIsNotNone(event)
        self.assertEqual((event["new_input"],event["turn"],event["response"]),(60,"tt","rr"))

    def test_r2_session_only_cannot_charge(self):
        self.source()
        self.items[0]["execution_sessions"][0].pop("dispatch")
        queue._write_items_atomic(self.wp,self.items)
        with self.assertRaises(ValueError):
            self.store()

    def test_r2_quarantine_alias_growth(self):
        item=self.items[0]
        for patch in ({},{"output":21},{"request":"new"},{"request":"new","response":"other"}):
            delivery.book_locked(self.wp,item,[dict(self.event,**patch)],self.now)
        self.assertEqual(self.metrics()[0]["usage_events"],[])

    def test_r2_fake_review(self):
        self.items[0].update(status="done",quality=dict(first_review="pass",review_session="s",review_version="v",review_evidence="other"))
        self.assertIsNone(delivery.quality_value(self.items[0],"first_pass",self.now))

    def test_r2_unknown_archive(self):
        self.wp.metrics_file.write_text(json.dumps(dict(ts=self.start,kind="code",repo="tools",ci_first_pass=True))+"\n")
        rsi.prune_metrics(self.wp,now=self.now,max_active_records=0)
        row=json.loads(self.wp.weekly_archive_file.read_text())
        self.assertEqual([row[x] for x in ("blind_defects","codex_quota_pct","agy_quota_pct")],[None]*3)

    def test_r2_native_three_turns_and_cross_format_replay(self):
        from unittest.mock import patch
        from agent_ops import admission
        for row in self.items:
            row["coordinator_session"]="leader"
        plans=(("one",0,"coding","v1"),("two",1,"coding","v2"),("three",0,"defect-fix",None))
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"leader"}):
            for name,n,phase,version in plans:
                self.native_task(name,"leader")
                admission.register(self.wp,self.items[n],self.items,"task-"+name,phase,version)
        self.items[0]["quality"]={"version":"closing-version"}
        queue._write_items_atomic(self.wp,self.items)
        folder=self.wp.codex_sessions_dir/"2026/01/01"
        folder.mkdir(parents=True)
        log=folder/"rollout-fixture-shared.jsonl"
        log.write_text(self.meta("shared"))
        for name,n,phase,version in plans:
            self.dispatch(name,"worker",native="shared",turn=name)
            with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"worker","CODEX_THREAD_ID":"shared"}):
                with self.assertRaisesRegex(ValueError,"调度"):
                    execution.attach(self.wp,self.items[1-n]["id"],phase,version)
                execution.attach(self.wp,self.items[n]["id"],phase,version)
            e=dict(self.event,turn=name,response=name,request="req-"+name)
            record=dict(type="token_usage_record",timestamp=e["ts"],payload=dict(response_id=name,turn_id=name,
                usage=dict(input_tokens=55,cached_input_tokens=30,cache_write_input_tokens=5,output_tokens=20,
                           reasoning_output_tokens=10,total_tokens=75),thread_token_usage={"input_tokens":9999999}))
            with log.open("a") as f:
                f.write(json.dumps(record)+"\n"+json.dumps(self.codex_line(e))+"\n")
        self.assertEqual(execution.collect_task(self.wp,"t","tools")["requests_seen"],2)
        self.assertEqual(execution.collect_task(self.wp,"t2","tools")["requests_seen"],1)
        rows={r["task"]:r["usage_events"] for r in self.metrics()}
        self.assertEqual({e["turn"]:e["version"] for e in rows["t"]},{"one":"v1","three":None})
        self.assertEqual([e["turn"] for e in rows["t2"]],["two"])
        for e in rows["t"]+rows["t2"]:
            self.assertEqual(sum(e[k] for k in delivery.TOKEN_FIELDS),75)
            self.assertEqual(e["model"],"m")

    def test_r2_foreign_review_receipt(self):
        i=self.items[0]
        i.update(status="done",quality=dict(first_review="pass",review_session="r",review_version="rev",review_evidence="dispatch"))
        self.review_fixture(i)
        self.assertTrue(delivery.quality_value(i,"first_pass",self.now))
        j=dict(i,id="other")
        self.assertIsNone(delivery.quality_value(j,"first_pass",self.now))
        i["quality"]["review_version"]="other-revision"
        self.assertIsNone(delivery.quality_value(i,"first_pass",self.now))

    def test_r2_mismatched_provider_session_cannot_charge_matching_turn(self):
        path=self.source()
        path.write_text(self.meta("different")+json.dumps(self.codex_line(self.event))+"\n")
        result=execution.collect_task(self.wp,"t","tools")
        self.assertIsNone(result["requests_seen"])
        self.assertIn("有调度绑定，计量来源会话未核实",result["sources"])

    def test_r2_cross_item_review_rejected_on_close(self):
        i=self.items[0]
        i.update(quality=dict(first_review="pass",review_session="r",review_version="rev",review_evidence="dispatch"))
        self.review_fixture(i)
        queue._write_items_atomic(self.wp,self.items)
        with self.assertRaisesRegex(ValueError,"首审"):
            queue.done_task("t2",paths=self.wp,quality=i["quality"])
        self.assertEqual(queue.read_queue_snapshot(self.wp)[1]["status"],"running")

    def test_r2_mixed_archive_preserves_known_zero_and_missing(self):
        records=[dict(kind="code",repo="tools",ci_first_pass=True,ts=self.start),dict(kind="code",repo="tools",
            ci_first_pass=True,ts=self.start,blind_high=0,blind_med=0,blind_low=0,codex_quota_delta_pct=0)]
        self.wp.metrics_file.write_text("".join(json.dumps(r)+"\n" for r in records))
        rsi.prune_metrics(self.wp,now=self.now,max_active_records=0)
        row=json.loads(self.wp.weekly_archive_file.read_text())
        self.assertIsNone(row["blind_defects"])
        self.assertEqual((row["blind_defects_known_total"],row["blind_defects_known_runs"]),(0,1))
        self.assertIsNone(row["agy_quota_pct_known_total"])

    def test_r3_mixed_turn_receipts(self):
        p=self.source()
        with p.open("a") as f:
            f.write(json.dumps(dict(type="token_usage_record",timestamp=self.start,payload=dict(turn_id="turn",usage={})))+"\n")
        info=execution.collect_task(self.wp,"t","tools")
        self.assertEqual(info["requests_seen"],1)
        self.assertIn("部分请求无可靠标识",info["sources"])

    def test_r3_partial_scheduler_turns(self):
        from agent_ops import admission
        from unittest.mock import patch
        i=self.items[0]
        i["coordinator_session"]="leader"
        self.native_task("task","leader")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"leader"}):
            admission.register(self.wp,i,self.items,"task-task","coding","v1")
        queue._write_items_atomic(self.wp,self.items)
        self.dispatch("task","worker",native="s",turn="turn")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"worker","CODEX_THREAD_ID":"s"}):
            execution.attach(self.wp,"t","coding","v1")
        with sqlite3.connect(self.wp.home_dir/".orca/agent-session-domain.db") as c:
            c.execute("insert into journal_submission_attempts select session_id,epoch,'other',codex_thread_id,dispatch_state,admission_body_json from journal_submission_attempts")
        folder=self.wp.codex_sessions_dir/"2026/01/01"
        folder.mkdir(parents=True)
        path=folder/"rollout-fixture-s.jsonl"
        path.write_text(self.meta("s")+json.dumps(self.codex_line(self.event))+"\n"+
                        json.dumps(self.codex_line(dict(self.event,turn="other",request="other",response="other")))+"\n")
        info=execution.collect_task(self.wp,"t","tools")
        self.assertIn("缺调度 turn 绑定",info["sources"])
        self.assertEqual(info["requests_seen"],1)
        self.assertFalse(info["coverage_complete"])
        self.assertEqual([e["turn"] for e in self.metrics()[0]["usage_events"]],["turn"])

    def test_r3_archived_conflict_invalidates_frozen(self):
        i=self.items[0]
        i.update(status="done",updated_at=self.start,token_totals={"output":10},usage_collection={"binding_schema":2,"sources":["有请求回执"]})
        queue._write_items_atomic(self.wp,self.items)
        row=dict(repo="tools",task="t",kind="usage",ts=self.start,usage_events=[],
                 usage_conflicts=[dict(ts=self.start,ids=["alias"])])
        self.wp.metrics_file.write_text(json.dumps(row)+"\n")
        self.assertEqual(delivery.summary(self.wp,[row],self.now,7)["cohorts"][0]["cost"]["n"],0)
        rsi.prune_metrics(self.wp,now=self.now,max_active_records=0)
        with self.assertRaisesRegex(ValueError,"归档"):
            delivery.book_locked(self.wp,i,[dict(self.event,ts=self.start)],self.now)
        s=delivery.summary(self.wp,[],self.now,7)
        self.assertEqual(s["cohorts"][0]["cost"]["n"],0)

    def test_r3_archived_ci_unknown_vs_fail(self):
        rows=[dict(kind="code",repo="tools",ts=self.start,blind_high=1,ci_first_pass=v) for v in (None,False)]
        self.wp.metrics_file.write_text("".join(json.dumps(r)+"\n" for r in rows))
        rsi.prune_metrics(self.wp,now=self.now,max_active_records=0)
        a=json.loads(self.wp.weekly_archive_file.read_text())
        self.assertEqual((a.get("ci_first_failed"),a.get("ci_first_unknown")),(1,1))

    def test_r3_malformed_archived_redacted(self):
        old=dict(kind="code",repo="tools",ts=(self.now-timedelta(days=30)).isoformat(),ci_first_pass=True)
        self.wp.metrics_file.write_text(json.dumps(old)+"\n{private-sentinel\n[]\n")
        report=rsi.analyze_snapshot(paths=self.wp,now=self.now,publish=False,archive=True,health_snapshot=([],[]))
        detail=json.loads(next(x.split("：",1)[1] for x in report.splitlines() if x.startswith("- 交付明细 JSON：")))
        self.assertEqual(detail["malformed_metrics"],2)
        self.assertNotIn("private-sentinel",report+self.wp.weekly_archive_file.read_text()+self.wp.metrics_file.read_text())

    def test_r3_scan_budget(self):
        import os,fcntl,time
        from unittest.mock import patch
        from contextlib import contextmanager
        path=self.source()
        i=self.items[0]
        binding=i["execution_sessions"][0]
        i["execution_sessions"] += [dict(binding,turn=f"x{n}") for n in range(7)]
        queue._write_items_atomic(self.wp,self.items)
        with path.open("a") as f:
            for n in range(4096):
                f.write('{"type":"fixture","pad":"'+'x'*220+'"}\n')
        count=0
        held=[]
        durations=[]
        lock=queue._queue_lock
        metrics=rsi.metrics_lock
        op=os.open
        def probe(p,*a,**kw):
            nonlocal count
            if p==path:
                count+=1
                for ctx in (lock,metrics):
                    # Verify real lock contention with a second descriptor.
                    name=self.wp.task_queue_lock_file if ctx is lock else self.wp.local_dir/"rsi.lock"
                    with name.open("a") as descriptor:
                        try: fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        except BlockingIOError: held.append(name.name)
            return op(p,*a,**kw)
        def timed(orig):
            @contextmanager
            def wrapper(wp):
                with orig(wp):
                    t=time.perf_counter()
                    try: yield
                    finally: durations.append((orig.__name__,round(1000*(time.perf_counter()-t),2)))
            return wrapper
        with patch.object(os,"open",side_effect=probe),patch.object(queue,"_queue_lock",timed(lock)),patch.object(rsi,"metrics_lock",timed(metrics)):
            execution.collect_task(self.wp,"t","tools")
        if os.getenv("AGENT_OPS_TEST_PROFILE"):
            print("isolated profile",count,len(held),durations,path.stat().st_size)
        self.assertEqual((count,held),(1,[]))

    def test_r3_binding_changed_during_scan_discards_stale_batch(self):
        import threading
        from unittest.mock import patch
        scanned,changed=threading.Event(),threading.Event()
        self.source()
        original=execution.scan_session
        def pause(*args):
            original(*args)
            scanned.set()
            self.assertTrue(changed.wait(3))
        with patch.object(execution,"scan_session",side_effect=pause), ThreadPoolExecutor(1) as pool:
            future=pool.submit(execution.collect_task,self.wp,"t","tools")
            self.assertTrue(scanned.wait(3))
            try:
                with queue._queue_lock(self.wp):
                    rows=queue.read_queue_snapshot(self.wp)
                    rows[0]["execution_sessions"]=[]
                    queue._write_items_atomic(self.wp,rows)
            finally:
                changed.set()
            info=future.result(timeout=3)
        self.assertIsNone(info["requests_seen"])
        self.assertFalse(self.wp.metrics_file.exists())

    def test_r3_unrelated_turn_missing_id_does_not_taint_bound_turn(self):
        p=self.source()
        with p.open("a") as f:
            f.write(json.dumps(dict(type="token_usage_record",payload={"turn_id":"not-ours","usage":{}}))+"\n")
        result=execution.collect_task(self.wp,"t","tools")
        self.assertEqual(result["requests_seen"],1)
        self.assertNotIn("部分请求无可靠标识",result["sources"])

    def test_r3_archived_malformed_repeat_read_is_stable(self):
        old=dict(kind="code",repo="tools",ts=(self.now-timedelta(days=30)).isoformat(),ci_first_pass=True)
        self.wp.metrics_file.write_bytes(json.dumps(old).encode()+b'\nprivate-\xff\n')
        for _ in range(2):
            report=rsi.analyze_snapshot(paths=self.wp,now=self.now,publish=False,archive=True,health_snapshot=([],[]))
            detail=json.loads(next(x.split("：",1)[1] for x in report.splitlines() if x.startswith("- 交付明细 JSON：")))
            self.assertEqual(detail["malformed_metrics"],1)
            self.assertNotIn("private-",report+self.wp.weekly_archive_file.read_text())

    def test_r3_changed_file_retries_without_double_charge(self):
        from unittest.mock import patch
        path=self.source()
        original=execution.scan_session
        calls=[]
        def grow(*args):
            original(*args)
            calls.append(1)
            if len(calls)==1:
                with path.open("a") as f:
                    f.write(json.dumps(self.codex_line(dict(self.event,request="r2",response="s2")))+"\n")
        with patch.object(execution,"scan_session",side_effect=grow):
            result=execution.collect_task(self.wp,"t","tools")
        self.assertEqual((len(calls),result["requests_seen"]),(2,2))
        self.assertEqual(len(self.metrics()[0]["usage_events"]),2)

    def test_r4_overlap_archive_and_replay(self):
        a,b=self.items
        t0=self.now-timedelta(hours=3)
        for i in self.items: i["started_at"]=t0.isoformat()
        def event(n,h):
            return dict(self.event,request="r"+n,response="s"+n,ts=(t0+timedelta(hours=h)).isoformat())
        delivery.book_locked(self.wp,a,[event("a",0),event("aa",2)],self.now)
        with self.wp.metrics_file.open("a") as f:
            for n in range(100):
                f.write(json.dumps(dict(task=str(n),kind="ops",ts=self.now.isoformat()))+"\n")
        rsi.prune_metrics(self.wp,now=self.now)
        self.assertEqual(delivery.book_locked(self.wp,b,[event("b",1)],self.now),1)
        with self.assertRaises(ValueError):
            delivery.book_locked(self.wp,a,[event("aa",2)],self.now)

    def test_r4_bad_active_done_and_brief(self):
        from agent_ops import brief
        self.source()
        self.wp.metrics_file.write_bytes(b"[]\nprivate-\xff\n")
        out=brief.generate_brief(paths=self.wp,include_live_quota=False)
        self.assertNotIn("private-",out)
        done,_,_=queue.done_task("t",paths=self.wp,check_quota=False)
        self.assertEqual(done["usage_collection"]["requests_seen"],1)
        report=rsi.analyze_snapshot(paths=self.wp,now=self.now,publish=False,health_snapshot=([],[]))
        self.assertIn("格式损坏 2",report)

    def test_r4_auto_only_json(self):
        import io
        from contextlib import redirect_stdout
        out=io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rsi.main(["record","--task","t","--repo","tools","--auto-sessions"],paths=self.wp),0)
        self.assertFalse(self.wp.metrics_file.exists())
        self.assertIn("requests_seen",json.loads(out.getvalue()))

    def test_r4_missing_turn(self):
        path=self.source()
        e=self.codex_line(self.event)
        del e["payload"]["turn_id"]
        with path.open("a") as f: f.write(json.dumps(e)+"\n")
        s=execution.collect_task(self.wp,"t","tools")
        self.assertEqual(s["requests_seen"],1)
        self.assertIn("计量缺 turn，无法归属",s["sources"])

    def test_r4_independent_claude_without_meter(self):
        from agent_ops import admission
        from unittest.mock import patch
        item=self.items[0]
        item["coordinator_session"]="leader"
        for name in ("writer","reviewer"): self.native_task(name,"leader")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"leader"}):
            for name,phase in (("writer","coding"),("reviewer","review")):
                admission.register(self.wp,item,self.items,"task-"+name,phase,"v1")
        queue._write_items_atomic(self.wp,self.items)
        self.dispatch("writer","writer")
        self.dispatch("reviewer","reviewer")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"writer","CODEX_THREAD_ID":"writer"}):
            execution.attach(self.wp,"t","coding","v1")
        folder=self.wp.codex_sessions_dir/"2026/01/01"
        folder.mkdir(parents=True)
        (folder/"rollout-fixture-writer.jsonl").write_text(self.meta("writer")+json.dumps(self.codex_line(self.event))+"\n")
        # A non-Codex reviewer has no accepted Codex turn record.
        with sqlite3.connect(self.wp.home_dir/".orca/agent-session-domain.db") as c:
            c.execute("delete from journal_submission_attempts where session_id='reviewer'")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"reviewer","ORCA_TERMINAL_HANDLE":"handle-reviewer","CLAUDE_SESSION_ID":"native-claude","CODEX_THREAD_ID":""}):
            self.assertEqual(queue.main(["review-result","t","--revision","v2","--verdict","pass"],paths=self.wp),0)
        import io
        with patch("sys.stdout",io.StringIO()),patch("sys.stdin",io.StringIO('{"first_review":"pass","review_rounds":1}')):
            self.assertEqual(queue.main(["done","t","--quality-stdin","--no-quota","--json"],paths=self.wp),0)
        done=queue.read_queue_snapshot(self.wp)[0]
        self.assertEqual(done["quality"]["first_review"],"pass")
        self.assertEqual(done["usage_collection"]["requests_seen"],1)
        self.assertFalse(done["usage_collection"]["coverage_complete"])

    def test_r4_unattached_writer_self_review(self):
        from agent_ops import admission
        from unittest.mock import patch
        item=self.items[0]; item["coordinator_session"]="leader"
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"leader"}):
            for name,phase in (("write","coding"),("review","review")):
                self.native_task(name,"leader")
                admission.register(self.wp,item,self.items,"task-"+name,phase,"v1")
        queue._write_items_atomic(self.wp,self.items)
        self.dispatch("write","same",native="s",turn="w")
        self.dispatch("review","same",native="s",turn="r")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"same","CODEX_THREAD_ID":"s"}):
            self.assertNotEqual(queue.main(["review-result","t","--revision","v1","--verdict","pass"],paths=self.wp),0)

    def test_r4_handoff(self):
        from unittest.mock import patch
        self.items[0].update(coordinator_session="old",serial_group="a")
        self.items[1].update(serial_group="b")
        queue._write_items_atomic(self.wp,self.items)
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"old"}):
            queue.block_task("t","fixture",paths=self.wp,handoff_to="new")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"impostor"}), self.assertRaises(queue.QueueConflictError):
            queue.start_task("t",self.wp)
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"new"}):
            row=queue.start_task("t",self.wp,phase="review")
        self.assertEqual((row["coordinator_session"],row["active_phase"]),("new","review"))

    def test_r4_cancelled_denominator(self):
        rows=[]
        for n in range(31):
            q=dict(version="v",baseline="base",model="m",risk="A",size="small",task_type="tool")
            rows.append(dict(id=str(n),repo="tools",status="done",updated_at=self.start,quality=q))
        rows[-1].pop("quality");rows[-1]["status"]="cancelled"
        queue._write_items_atomic(self.wp,rows)
        report=delivery.summary(self.wp,[],self.now,7)
        cohort=next(g for g in report["cohorts"] if g["version"]=="v")
        self.assertEqual(cohort["metrics"]["first_pass"]["population"],31)

    def test_r4_age_rollover_respects_other_task_and_prunes_aliases(self):
        t0=self.now-timedelta(days=14,minutes=30)
        early=t0+timedelta(hours=2)
        a,b=self.items
        for item in self.items: item["started_at"]=t0.isoformat()
        def e(name,ts): return dict(self.event,ts=ts.isoformat(),response=name,request="req-"+name)
        delivery.book_locked(self.wp,a,[e("first",t0),e("second",early)],early)
        rsi.prune_metrics(self.wp,now=self.now)
        self.assertEqual(delivery.book_locked(self.wp,b,[e("inflight",t0+timedelta(hours=1))],self.now),1)
        with self.assertRaisesRegex(ValueError,"归档"):
            delivery.book_locked(self.wp,a,[e("second",early)],self.now)
        later=self.now+timedelta(days=15)
        rsi.prune_metrics(self.wp,now=later)
        self.assertTrue(all(not r.get("usage_replay") for r in rsi.metric_rows(self.wp.weekly_archive_file)))
        with self.assertRaises(ValueError):
            delivery.book_locked(self.wp,a,[e("second",early)],later)

    def test_r4_cancel_bounds(self):
        m=delivery.measure([True]*30+[None],31,"min",.98)
        self.assertEqual((m["status"],m["population"]),("不足",31))

    def test_r4_auto_with_ci_keeps_fact(self):
        from contextlib import redirect_stdout
        import io
        out=io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rsi.main(["record","--task","t","--repo","tools","--auto-sessions","--ci-first-pass","false"],paths=self.wp),0)
        self.assertTrue(json.loads(out.getvalue())["recorded_metric"])
        self.assertIs(self.metrics()[0]["ci_first_pass"],False)

    def test_r4_cross_engine_binary_pipeline(self):
        import os,subprocess,sys
        script=("import runpy,sys;from pathlib import Path;"
                "private=Path(sys.argv.pop(1));Path.home=classmethod(lambda cls:private);"
                "exe=sys.argv.pop(1);sys.argv[0]=exe;runpy.run_path(exe,run_name='__main__')")
        def cli(actor,*args,stdin="",handle=None,ok=True):
            env=dict(os.environ,AGENT_OPS_WORKSPACE=str(self.wp.workspace_root),ORCA_AGENT_SESSION_ID=actor,
                     ORCA_TERMINAL_HANDLE=handle or "handle-"+actor,CODEX_THREAD_ID="writer" if actor=="writer" else "",
                     CLAUDE_CODE_SESSION_ID="",CLAUDE_SESSION_ID="")
            p=subprocess.run([sys.executable,"-c",script,str(self.wp.home_dir),str(self.wp.package_root/"bin/agent-ops"),*args],
                             env=env,text=True,input=stdin,capture_output=True)
            self.assertEqual(p.returncode==0,ok,p.stderr)
            return p.stdout
        self.wp.task_queue_file.unlink()
        spec=self.wp.workspace_root/"task.md"
        spec.write_text("isolated")
        tid=json.loads(cli("leader","queue","add","--title","fixture","--repo","tools","--spec",str(spec),"--json"))["item"]["id"]
        cli("leader","queue","start",tid)
        for native,phase in (("writer","coding"),("gemini","review")):
            self.native_task(native,"leader")
            cli("leader","queue","link-task",tid,"--orca-task","task-"+native,"--phase",phase,"--version","v1")
        self.dispatch("writer","writer")
        self.dispatch("gemini","gemini")
        with sqlite3.connect(self.wp.home_dir/".orca/agent-session-domain.db") as c:
            c.execute("delete from journal_submission_attempts where session_id='gemini'")
        cli("writer","queue","attach",tid,"--phase","coding")
        folder=self.wp.codex_sessions_dir/"2026/01/01"
        folder.mkdir(parents=True)
        e=dict(self.event,ts=datetime.now(timezone.utc).isoformat())
        (folder/"rollout-fixture-writer.jsonl").write_text(self.meta("writer")+json.dumps(self.codex_line(e))+"\n")
        args=["queue","review-result",tid,"--revision","r1","--verdict","pass"]
        cli("writer",*args,ok=False)
        cli("gemini",*args,handle="handle-foreign",ok=False)
        cli("gemini","queue","attach",tid,"--phase","review")
        cli("gemini",*args)
        done=["queue","done",tid,"--quality-stdin","--no-quota","--json"]
        cli("leader",*done,stdin='{"first_review":"pass","review_evidence":"unrelated"}',ok=False)
        item=json.loads(cli("leader",*done,stdin='{"first_review":"pass","review_rounds":1}'))["item"]
        self.assertEqual(item["first_review_receipt"]["authority"],"dispatch")
        self.assertFalse(item["usage_collection"]["coverage_complete"])
        self.assertNotIn("token_totals",item)
        self.assertEqual(item["usage_collection"]["requests_seen"],1)
        logged=json.loads(cli("leader","queue","list","--status","all","--json"))[0]
        self.assertEqual(logged["quality"]["review_evidence"],"dispatch-gemini")
        report=cli("leader","rsi","analyze")
        details=json.loads(next(l.split("：",1)[1] for l in report.splitlines() if l.startswith("- 交付明细 JSON：")))
        self.assertEqual(details["phases"]["coding"]["new_input"]["known"],20)

    def test_r4_existing_run_handoff_without_retroactive_registration(self):
        from agent_ops import admission
        from unittest.mock import patch
        self.items[0].update(coordinator_session="old",serial_group="first")
        self.items[1]["serial_group"]="second"
        self.native_task("before","old")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"old"}):
            admission.register(self.wp,self.items[0],self.items,"task-before","coding","v1")
        queue._write_items_atomic(self.wp,self.items)
        queue.block_task("t","fixture",paths=self.wp)
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"new"}),self.assertRaises(queue.QueueConflictError):
            queue.start_task("t",self.wp)
        with sqlite3.connect(self.wp.home_dir/".orca/orchestration.db") as c:
            c.execute("update runs set coordinator_orca_session_id='new'")
        with patch.dict("os.environ",{"ORCA_AGENT_SESSION_ID":"new"}):
            row=queue.start_task("t",self.wp,phase="review")
        self.assertEqual((row["coordinator_session"],row["active_phase"]),("new","review"))
        self.assertEqual(row["scheduled_tasks"],self.items[0]["scheduled_tasks"])
        self.assertNotIn("start_session",row)

    def test_r4_mixed_archive_replay_keeps_new_and_alias_bridge(self):
        a=self.items[0]
        delivery.book_locked(self.wp,a,[self.event],self.now)
        rsi.prune_metrics(self.wp,now=self.now,max_active_records=0)
        bridged=dict(self.event,request="other-request")
        fresh=dict(self.event,request="fresh",response="fresh-response")
        self.assertEqual(delivery.book_locked(self.wp,a,[bridged,fresh],self.now),1)
        replay=dict(bridged)
        del replay["response"]
        with self.assertRaisesRegex(ValueError,"归档"):
            delivery.book_locked(self.wp,a,[replay],self.now)
        self.assertEqual(len(self.metrics()[0]["usage_events"]),1)

    def test_r4_real_zero_and_unattributed_cancelled_not_double_counted(self):
        for n,item in enumerate(self.items):
            item.update(status="done",updated_at=self.start,quality=dict(version="v",baseline="b",model="m",
                        risk="A",size=str(n),task_type="code"))
        self.items.append(dict(id="c",repo="tools",status="cancelled",updated_at=self.start))
        self.items.append(dict(id="x",repo="other",status="cancelled",updated_at=self.start))
        queue._write_items_atomic(self.wp,self.items)
        s=delivery.summary(self.wp,[],self.now,7)
        self.assertEqual((s["n"],s["cancelled"]),(4,2))
        for group in [g for g in s["cohorts"] if g["version"]=="v"]:
            self.assertEqual((group["n"],group["possible_unassigned_cancellations"]),(2,1))

    def test_r5_mid_task_archive_100_cap_and_14d_age_rescan_with_and_without_followup(self):
        from unittest.mock import patch
        from agent_ops import admission

        for arch_kind in ("100_cap", "14d_age"):
            for has_followup in (False, True):
                with self.subTest(arch_kind=arch_kind, has_followup=has_followup):
                    tmp = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp.cleanup)
                    wp = WorkspacePaths.from_env(tmp.name, home_dir=tmp.name)
                    wp.local_dir.mkdir()
                    now = self.now
                    t0 = now - (timedelta(days=15) if arch_kind == "14d_age" else timedelta(hours=2))
                    t_mid = t0 + timedelta(minutes=10)
                    item = dict(id="t-arch", repo="tools", status="running",
                                started_at=(t0 - timedelta(minutes=5)).isoformat(), coordinator_session="leader")
                    items = [item]
                    root = wp.home_dir / ".orca"
                    root.mkdir(exist_ok=True)
                    with sqlite3.connect(root / "orchestration.db") as c:
                        c.executescript("""CREATE TABLE IF NOT EXISTS tasks(id TEXT,run_id TEXT);
                            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                            CREATE TABLE IF NOT EXISTS dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);""")
                        c.execute("INSERT INTO runs VALUES ('run','leader')")
                        c.execute("INSERT INTO tasks VALUES ('task-w','run')")
                    with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "leader"}):
                        admission.register(wp, item, items, "task-w", "coding", "v1")
                    with sqlite3.connect(root / "orchestration.db") as c:
                        c.execute("INSERT INTO dispatch_contexts VALUES ('dispatch-w','task-w','run','worker','dispatched',null,'handle-worker')")
                    with sqlite3.connect(root / "agent-session-domain.db") as c:
                        c.executescript("""CREATE TABLE IF NOT EXISTS journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                            CREATE TABLE IF NOT EXISTS journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                            CREATE TABLE IF NOT EXISTS journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,
                                dispatch_state TEXT,admission_body_json TEXT);""")
                        c.execute("INSERT INTO journal_chat_state VALUES ('worker',1,'turn')")
                        c.execute("INSERT INTO journal_items VALUES ('worker',1,'turn','turn')")
                        origin = {"from": {"orchestration": {"taskId": "task-w", "dispatchId": "dispatch-w", "runId": "run"}}}
                        c.execute("INSERT INTO journal_submission_attempts VALUES ('worker',1,'turn','s1','accepted',?)", (json.dumps(origin),))
                    queue._write_items_atomic(wp, items)
                    folder = wp.codex_sessions_dir / "2026/01/01"
                    folder.mkdir(parents=True)
                    log = folder / "rollout-fixture-s1.jsonl"
                    # Share exact timestamp t0 across two distinct requests to verify usage_replay same-second bucket separation
                    log.write_text(
                        self.meta("s1")
                        + json.dumps(self.codex_line(dict(self.event, request="r1", response="s1", ts=t0.isoformat()))) + "\n"
                        + json.dumps(self.codex_line(dict(self.event, request="r2", response="s2", ts=t0.isoformat()))) + "\n"
                    )
                    with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "worker", "CODEX_THREAD_ID": "s1"}):
                        execution.attach(wp, "t-arch", "coding", "v1")
                    with execution.prepared_task(wp, "t-arch", "tools") as (it_m, _, prep_m):
                        mid_info = execution.collect_locked(wp, it_m, t_mid, prep_m)
                    self.assertEqual((mid_info["requests_seen"], mid_info["coverage_complete"]), (2, True))

                    if arch_kind == "100_cap":
                        with wp.metrics_file.open("a") as f:
                            for n in range(100):
                                f.write(json.dumps(dict(task=f"ops-{n}", kind="ops", ts=now.isoformat())) + "\n")
                    rsi.prune_metrics(wp, now=now)
                    active_now = list(rsi.metric_rows(wp.metrics_file))
                    self.assertLessEqual(len(active_now), 100)
                    self.assertFalse(any(r.get("kind") == "usage" and r.get("task") == "t-arch" for r in active_now))

                    if has_followup:
                        with log.open("a") as f:
                            f.write(json.dumps(self.codex_line(dict(self.event, request="r3", response="s3", ts=(now - timedelta(minutes=5)).isoformat()))) + "\n")
                        # Wrong request_count=1 must NEVER seal a truncated 75-token total
                        probe_item = queue.read_queue_snapshot(wp)[0]
                        with execution.prepared_task(wp, "t-arch", "tools") as (it_p, _, prep_p):
                            c_info = execution.collect_locked(wp, it_p, now, prep_p)
                        self.assertEqual((c_info["requests_seen"], c_info["coverage_complete"]), (3, True))
                        probe_item["usage_collection"] = c_info
                        probe_item["quality"] = dict(version="v1", model="m", complete_usage=True, request_count=1)
                        delivery.freeze_cost(wp, probe_item)
                        self.assertNotIn("token_totals", probe_item)

                    expected_reqs = 3 if has_followup else 2
                    expected_total = 225 if has_followup else 150
                    done_item, _, _ = queue.done_task(
                        "t-arch",
                        paths=wp,
                        now=now,
                        check_quota=False,
                        quality=dict(version="v1", baseline="v0", model="m", risk="A", size="small", task_type="tool",
                                     complete_usage=True, request_count=expected_reqs),
                    )
                    self.assertEqual(done_item["usage_collection"]["requests_seen"], expected_reqs)
                    self.assertTrue(done_item["usage_collection"]["coverage_complete"])
                    self.assertEqual(sum(done_item["token_totals"].values()), expected_total)
                    active_end = list(rsi.metric_rows(wp.metrics_file))
                    self.assertLessEqual(len(active_end), 100)
                    for row in active_end:
                        dt = delivery.parse_iso_ts(row["ts"])
                        self.assertGreaterEqual(dt, now - timedelta(days=14))
                    summary = delivery.summary(wp, active_end, now, 7)
                    self.assertEqual(summary["cohorts"][0]["cost"]["median"], expected_total)

    def test_r5_cross_format_complementary_merge_and_cross_vendor_writer_separation(self):
        from unittest.mock import patch
        from agent_ops import admission

        # 1) Complementary cross-format lines where one lacks model & cached_tokens, the other lacks cache_write_tokens
        self.items[0]["coordinator_session"] = "leader"
        self.items[1]["coordinator_session"] = "leader"
        self.items[0]["serial_group"] = "g1"
        self.items[1]["serial_group"] = "g2"
        for name in ("codex-merge", "claude-writer", "codex-reviewer"):
            self.native_task(name, "leader")
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "leader"}):
            admission.register(self.wp, self.items[0], self.items, "task-codex-merge", "coding", "v1")
            admission.register(self.wp, self.items[1], self.items, "task-claude-writer", "coding", "v1")
            admission.register(self.wp, self.items[1], self.items, "task-codex-reviewer", "review", "v1")
        queue._write_items_atomic(self.wp, self.items)

        self.dispatch("codex-merge", "orca-cm", native="sm", turn="tm")
        self.dispatch("claude-writer", "orca-clw")
        self.dispatch("codex-reviewer", "orca-cr", native="sr", turn="tr")
        with sqlite3.connect(self.wp.home_dir / ".orca/agent-session-domain.db") as c:
            c.execute("DELETE FROM journal_submission_attempts WHERE session_id='orca-clw'")

        folder = self.wp.codex_sessions_dir / "2026/01/01"
        folder.mkdir(parents=True)
        rec_half = dict(
            type="token_usage_record",
            timestamp=self.now.isoformat(),
            payload=dict(
                response_id="resp-m",
                turn_id="tm",
                usage=dict(input_tokens=55, cached_input_tokens=None, cache_write_input_tokens=5,
                           output_tokens=20, reasoning_output_tokens=10, total_tokens=75),
            ),
        )
        comp_half = dict(
            timestamp=self.now.isoformat(),
            payload=dict(
                type="response.completed",
                turn_id="tm",
                request_id="req-m",
                response=dict(
                    id="resp-m",
                    model="m",
                    usage=dict(
                        input_tokens=55,
                        input_tokens_details=dict(cached_tokens=30, cache_write_tokens=None),
                        output_tokens=20,
                        output_tokens_details=dict(reasoning_tokens=10),
                    ),
                ),
            ),
        )
        (folder / "rollout-fixture-sm.jsonl").write_text(self.meta("sm") + json.dumps(rec_half) + "\n" + json.dumps(comp_half) + "\n")
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-cm", "CODEX_THREAD_ID": "sm"}):
            execution.attach(self.wp, "t", "coding", "v1")
        done1, _, _ = queue.done_task(
            "t",
            paths=self.wp,
            now=self.now,
            check_quota=False,
            quality=dict(version="v1", baseline="v0", model="m", risk="A", size="small", task_type="tool",
                         complete_usage=True, request_count=1),
        )
        self.assertTrue(done1["usage_collection"]["coverage_complete"])
        self.assertEqual(done1["token_totals"], dict(cache_read=30, cache_write=5, new_input=20, output=20))

        # 2) Non-Codex Claude writer attaches via dispatch authority; self-review blocked; Codex review + partial tokens preserved; complete cost never fabricated
        partial_rev = self.codex_line(dict(self.event, turn="tr", request="req-r", response="resp-r", cache_write=None, new_input=None))
        (folder / "rollout-fixture-sr.jsonl").write_text(self.meta("sr") + json.dumps(partial_rev) + "\n")
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-clw", "ORCA_TERMINAL_HANDLE": "handle-orca-clw",
                                       "CLAUDE_SESSION_ID": "claude-s1", "CODEX_THREAD_ID": ""}):
            execution.attach(self.wp, "t2", "coding", "v1")
            self.assertNotEqual(queue.main(["review-result", "t2", "--revision", "r1", "--verdict", "pass"], paths=self.wp), 0)
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-cr", "CODEX_THREAD_ID": "sr"}):
            self.assertEqual(queue.main(["review-result", "t2", "--revision", "r1", "--verdict", "pass"], paths=self.wp), 0)
        done2, _, _ = queue.done_task(
            "t2",
            paths=self.wp,
            now=self.now,
            check_quota=False,
            quality=dict(version="v1", baseline="v0", model="m", risk="A", size="small", task_type="tool",
                         first_review="pass", review_rounds=1, complete_usage=True, request_count=1),
        )
        self.assertEqual(done2["quality"]["first_review"], "pass")
        self.assertFalse(done2["usage_collection"]["coverage_complete"])
        self.assertNotIn("token_totals", done2)
        rep = delivery.summary(self.wp, list(rsi.metric_rows(self.wp.metrics_file)), self.now, 7)
        self.assertEqual(rep["phases"]["review"]["cache_read"], {"known": 30, "missing": 0})
        self.assertEqual(rep["phases"]["review"]["cache_write"], {"known": None, "missing": 1})
        g2 = next(g for g in rep["cohorts"] if g["version"] == "v1" and g["n"] >= 1)
        self.assertEqual(g2["reviews"].get("pass"), 1)

    def test_r5_statistical_guards_zero_decrease_baseline_overlap_recurrence_and_cancel_risk(self):
        # 1) human_correction 0/30 vs 0/30 (no unknowns) keeps strict decrease target ("未达标"),
        #    while 0/30 vs baseline [0, 3/33] (overlapping unknown interval) yields "不足".
        self.assertEqual(delivery.measure([False] * 30, 30, "lower", None, 0.0, 0.0)["status"], "未达标")
        self.assertEqual(delivery.measure([False] * 30, 30, "lower", None, 0.0, 3 / 33)["status"], "不足")
        self.assertEqual(delivery.measure([False] * 29 + [True], 30, "lower", None, 2 / 30, 2 / 30)["status"], "达标")

        # 2) seven_day_defect baseline interval [2/33, 5/33] overlapping current 3/30 (10%) -> "不足"
        items = []
        for n in range(30):
            q0 = dict(version="v0", baseline="v00", model="m", risk="B", size="small", task_type="tool",
                      first_review="pass", review_session="rs", review_version="rv", review_evidence="re",
                      review_rounds=1, observed_at=(self.now - timedelta(days=7)).isoformat(),
                      seven_day_defect=(n < 2), human_correction=False)
            it0 = dict(id=f"v0-{n}", repo="tools", auth_tier="A", status="done",
                       updated_at=(self.now - timedelta(days=16)).isoformat(), quality=q0)
            self.review_fixture(it0)
            items.append(it0)
        for c in range(3):
            # Cancelled task has auth_tier="A" and NO quality.risk: must still enter risk="B" cohort denominator!
            items.append(dict(id=f"v0-c{c}", repo="tools", auth_tier="A", status="cancelled",
                              updated_at=(self.now - timedelta(days=16)).isoformat()))
        for n in range(30):
            q1 = dict(version="v1", baseline="v0", model="m", risk="B", size="small", task_type="tool",
                      first_review="pass", review_session="rs", review_version="rv", review_evidence="re",
                      review_rounds=1, observed_at=self.now.isoformat(),
                      seven_day_defect=(n < 3), human_correction=False)
            it1 = dict(id=f"v1-{n}", repo="tools", auth_tier="A", status="done",
                       updated_at=(self.now - timedelta(days=8)).isoformat(), quality=q1)
            self.review_fixture(it1)
            items.append(it1)
        # Early day-1 observed_at on a matured task without repairs must stay unknown (None) in recurrence denominator
        early_obs = dict(id="v1-early", repo="tools", auth_tier="A", status="done",
                         updated_at=(self.now - timedelta(days=8)).isoformat(),
                         quality=dict(version="v1", baseline="v0", model="m", risk="B", size="small", task_type="tool",
                                      first_review="pass", review_session="rs", review_version="rv", review_evidence="re",
                                      review_rounds=1, observed_at=(self.now - timedelta(days=7, hours=12)).isoformat()))
        self.review_fixture(early_obs)
        items.append(early_obs)
        items.append(dict(id="cur-cancel-tierA", repo="tools", auth_tier="A", status="cancelled",
                          updated_at=(self.now - timedelta(days=1)).isoformat()))
        cur_done = dict(id="cur-done-riskB", repo="tools", auth_tier="A", status="done",
                        updated_at=(self.now - timedelta(days=1)).isoformat(),
                        quality=dict(version="v1", baseline="v0", model="m", risk="B", size="small", task_type="tool"))
        items.append(cur_done)
        queue._write_items_atomic(self.wp, items)

        rep = delivery.summary(self.wp, [], self.now, 7)
        g = next(c for c in rep["cohorts"] if c["version"] == "v1")
        self.assertEqual(g["metrics"]["seven_day_defect"]["status"], "不足")
        # 30 matured done tasks with 0 defect repairs + 1 early_obs (<7d observed_at) -> population=1 (unknown=1, n=0), NOT 30 fake passes
        self.assertEqual((g["metrics"]["recurrence"]["n"], g["metrics"]["recurrence"]["unknown"]), (0, 1))
        # Cancelled item with auth_tier="A" is NOT excluded from risk="B" cohort
        self.assertEqual(g["possible_unassigned_cancellations"], 1)
        self.assertEqual(rep["cancelled"], 1)

    def test_r5_tooling_change_writers_and_mixed_coding_no_self_review(self):
        from unittest.mock import patch
        from agent_ops import admission

        for writer_phase in ("tooling", "change"):
            with self.subTest(writer_phase=writer_phase):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                wp = WorkspacePaths.from_env(tmp.name, home_dir=tmp.name)
                wp.local_dir.mkdir()
                t_indep = dict(id="t-indep", repo="tools", serial_group="g1", status="running",
                               started_at=self.start, coordinator_session="leader")
                t_mixed = dict(id="t-mixed", repo="tools", serial_group="g2", status="running",
                               started_at=self.start, coordinator_session="leader")
                all_items = [t_indep, t_mixed]
                root = wp.home_dir / ".orca"
                root.mkdir(exist_ok=True)
                with sqlite3.connect(root / "orchestration.db") as c:
                    c.executescript("""CREATE TABLE IF NOT EXISTS tasks(id TEXT,run_id TEXT);
                        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                        CREATE TABLE IF NOT EXISTS dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);""")
                    c.execute("INSERT INTO runs VALUES ('run','leader')")
                    for name in ("w-solo", "r-solo", "w1", "w2", "r-mix"):
                        c.execute("INSERT INTO tasks VALUES (?,'run')", ("task-" + name,))
                with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "leader"}):
                    admission.register(wp, t_indep, all_items, "task-w-solo", writer_phase, "v1")
                    admission.register(wp, t_indep, all_items, "task-r-solo", "review", "v1")
                    admission.register(wp, t_mixed, all_items, "task-w1", "coding", "v1")
                    admission.register(wp, t_mixed, all_items, "task-w2", writer_phase, "v1")
                    admission.register(wp, t_mixed, all_items, "task-r-mix", "review", "v1")
                queue._write_items_atomic(wp, all_items)
                with sqlite3.connect(root / "agent-session-domain.db") as c:
                    c.executescript("""CREATE TABLE IF NOT EXISTS journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                        CREATE TABLE IF NOT EXISTS journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                        CREATE TABLE IF NOT EXISTS journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,
                            dispatch_state TEXT,admission_body_json TEXT);""")
                for worker, orca, thread, turn in (
                    ("w-solo", "orca-ws", "th-ws", "tu-ws"),
                    ("r-solo", "orca-rs", "th-rs", "tu-rs"),
                    ("w1", "orca-w1", "th-w1", "tu-w1"),
                    ("w2", "orca-w2", "th-w2", "tu-w2"),
                    ("r-mix", "orca-w2", "th-w2", "tu-rm"),
                ):
                    with sqlite3.connect(root / "orchestration.db") as c:
                        c.execute("INSERT INTO dispatch_contexts VALUES (?,?,'run',?,'dispatched',null,?)",
                                  ("dispatch-" + worker, "task-" + worker, orca, "handle-" + orca))
                    with sqlite3.connect(root / "agent-session-domain.db") as c:
                        c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES (?,1,?)", (orca, turn))
                        c.execute("INSERT INTO journal_items VALUES (?,1,?,?)", (orca, turn, turn))
                        origin = {"from": {"orchestration": {"taskId": "task-" + worker, "dispatchId": "dispatch-" + worker, "runId": "run"}}}
                        c.execute("INSERT INTO journal_submission_attempts VALUES (?,1,?,?,'accepted',?)",
                                  (orca, turn, thread, json.dumps(origin)))
                with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-rs", "CODEX_THREAD_ID": "th-rs"}):
                    self.assertEqual(queue.main(["review-result", "t-indep", "--revision", "r1", "--verdict", "pass"], paths=wp), 0)
                with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-w2", "CODEX_THREAD_ID": "th-w2"}):
                    self.assertNotEqual(queue.main(["review-result", "t-mixed", "--revision", "r1", "--verdict", "pass"], paths=wp), 0)

    def test_r5_legacy_recovery_identity_wrong_handoff_and_corrupt_archive_freeze_cost(self):
        from unittest.mock import patch
        from agent_ops import admission

        # 1) Legacy blocked item without coordinator_session: neither impostor nor empty env can hijack or link-task
        old_item = dict(id="old-1", repo="tools", serial_group="g1", status="blocked", started_at=self.start)
        # 2) Blocked item with coordinator_session="old" and NO scheduled_tasks: unrelated run owner cannot hijack
        no_sub = dict(id="nosub-1", repo="tools", serial_group="g2", status="blocked",
                      started_at=self.start, coordinator_session="old")
        # 3) Erroneous handoff_to="typo": impostor blocked, original coordinator "old" AND verified run transfer can recover
        wrong_ho1 = dict(id="who-1", repo="tools", serial_group="g3", status="blocked",
                         started_at=self.start, coordinator_session="old", handoff_to="typo")
        wrong_ho2 = dict(id="who-2", repo="tools", serial_group="g4", status="running",
                         started_at=self.start, coordinator_session="old")
        self.native_task("sub2", "old")
        all_items = [old_item, no_sub, wrong_ho1, wrong_ho2]
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "old"}):
            admission.register(self.wp, wrong_ho2, all_items, "task-sub2", "coding", "v1")
        queue._write_items_atomic(self.wp, all_items)
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "old"}):
            queue.block_task("who-2", "wait", paths=self.wp, handoff_to="dead-typo")

        with sqlite3.connect(self.wp.home_dir / ".orca/orchestration.db") as c:
            c.execute("INSERT INTO runs VALUES ('unrelated-run', 'impostor')")

        for env_val in ("impostor", ""):
            with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": env_val}), self.assertRaises(queue.QueueConflictError):
                queue.start_task("old-1", paths=self.wp)
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "impostor"}), self.assertRaises(queue.QueueConflictError):
            queue.start_task("nosub-1", paths=self.wp)
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "impostor"}), self.assertRaises(queue.QueueConflictError):
            queue.start_task("who-1", paths=self.wp)

        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "old"}):
            rec1 = queue.start_task("who-1", paths=self.wp)
        self.assertEqual((rec1["status"], rec1["coordinator_session"]), ("running", "old"))
        self.assertNotIn("handoff_to", rec1)

        with sqlite3.connect(self.wp.home_dir / ".orca/orchestration.db") as c:
            c.execute("UPDATE runs SET coordinator_orca_session_id='real-new' WHERE id='run'")
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "real-new"}):
            rec2 = queue.start_task("who-2", paths=self.wp)
        self.assertEqual((rec2["status"], rec2["coordinator_session"]), ("running", "real-new"))
        self.assertNotIn("handoff_to", rec2)

        # 4) freeze_cost refuses to seal when weekly archive has corrupt line or malformed_metrics > 0
        for bad_archive in ("{corrupt-json\n", json.dumps({"week": "2026-W49", "archived_at": self.now.isoformat(), "malformed_metrics": 1}) + "\n"):
            self.wp.weekly_archive_file.write_text(bad_archive)
            candidate = dict(
                id="cost-guard", repo="tools", status="running", started_at=self.start,
                usage_collection={"binding_schema": 2, "sources": ["有请求回执"]},
                quality=dict(version="v1", model="m", complete_usage=True, request_count=1),
                scheduled_tasks=[dict(task="t1", phase="coding", version="v1")],
                execution_sessions=[dict(queue_item="cost-guard", task="t1", dispatch="d1", turn="tu1",
                                         session="s1", phase="coding", version="v1")],
            )
            self.wp.metrics_file.write_text(json.dumps(dict(
                kind="usage", repo="tools", task="cost-guard", ts=self.now.isoformat(),
                usage_events=[dict(engine="codex", session="s1", model="m", version="v1", phase="coding",
                                   native_task="t1", dispatch="d1", turn="tu1", ids=["a" * 64], ts=self.now.isoformat(),
                                   cache_read=10, cache_write=5, new_input=20, output=15)],
            )) + "\n")
            delivery.freeze_cost(self.wp, candidate)
            self.assertNotIn("token_totals", candidate)

    def test_r6_legacy_d7a5436_blocked_without_started_at_and_coordinator_vs_subtask_coverage(self):
        import io
        import os
        from contextlib import redirect_stderr
        from unittest.mock import patch

        self.native_task("stranger-sub", "stranger")
        # Exact d7a5436 start+block schema: no started_at, no start_phase, no coordinator_session
        d7_blocked = dict(
            id="Q-20261201-001", note="d7 block", repo="tools", serial_group="g-d7",
            status="blocked", title="legacy d7a5436", updated_at=self.start,
        )
        mod_blocked = dict(d7_blocked, id="Q-20261201-002", serial_group="g-mod", started_at=self.start)
        run_no_owner = dict(d7_blocked, id="Q-20261201-003", serial_group="g-run", status="running")
        queue._write_items_atomic(self.wp, [d7_blocked, mod_blocked, run_no_owner])
        spec = self.wp.workspace_root / "r6-spec.md"
        spec.write_text("# R6\n")

        raw_before = self.wp.task_queue_file.read_bytes()
        for tid in ("Q-20261201-001", "Q-20261201-002"):
            for caller in ("stranger", ""):
                with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": caller}), self.assertRaises(queue.QueueConflictError):
                    queue.start_task(tid, paths=self.wp, now=self.now)
        with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "stranger"}), redirect_stderr(io.StringIO()):
            self.assertEqual(queue.main(["link-task", "Q-20261201-003", "--orca-task", "task-stranger-sub", "--phase", "coding"], paths=self.wp), 1)
        # Zero side effects on disk on every rejected legacy takeover/link attempt
        self.assertEqual(self.wp.task_queue_file.read_bytes(), raw_before)

        # Compare coordinator-only ('coordination') vs coordinator direct 'coding' / 'tooling' + 75-token subtask
        folder = self.wp.codex_sessions_dir / "2026/12/01"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "rollout-synth-coord-native.jsonl").write_text(
            self.meta("coord-native")
            + json.dumps(self.codex_line(dict(self.event, request="rc", response="sc", turn="tc", output=21))) + "\n"
        )
        for idx, start_ph in enumerate(("coordination", "coding", "tooling")):
            new_it, _ = queue.add_task(title=f"r6-c-{start_ph}", repo="tools", serial_group=f"gc-{idx}",
                                       spec_path=str(spec), paths=self.wp, now=self.now - timedelta(minutes=30))
            tid = new_it["id"]
            run_id = f"run-c-{idx}"
            with sqlite3.connect(self.wp.home_dir / ".orca/orchestration.db") as c:
                c.execute("INSERT INTO runs VALUES (?, 'leader-c')", (run_id,))
                c.execute("INSERT INTO tasks VALUES (?, ?)", (f"task-sub-{idx}", run_id))
            with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "leader-c", "CODEX_THREAD_ID": "coord-native"}):
                queue.start_task(tid, paths=self.wp, now=self.now - timedelta(minutes=25), phase=start_ph, version="v1")
                self.assertEqual(queue.main(["link-task", tid, "--orca-task", f"task-sub-{idx}", "--phase", "coding", "--version", "v1"], paths=self.wp), 0)
            orca_w, th_w, tu_w = f"orca-w-{idx}", f"th-w-{idx}", f"tu-w-{idx}"
            with sqlite3.connect(self.wp.home_dir / ".orca/orchestration.db") as c:
                c.execute("INSERT INTO dispatch_contexts VALUES (?, ?, ?, ?, 'dispatched', NULL, ?)",
                          (f"disp-{idx}", f"task-sub-{idx}", run_id, orca_w, f"h-{orca_w}"))
            with sqlite3.connect(self.wp.home_dir / ".orca/agent-session-domain.db") as c:
                c.executescript("""CREATE TABLE IF NOT EXISTS journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                    CREATE TABLE IF NOT EXISTS journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                    CREATE TABLE IF NOT EXISTS journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,
                        dispatch_state TEXT,admission_body_json TEXT);""")
                c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES (?, 1, ?)", (orca_w, tu_w))
                c.execute("INSERT INTO journal_items VALUES (?, 1, ?, ?)", (orca_w, tu_w, tu_w))
                origin = {"from": {"orchestration": {"taskId": f"task-sub-{idx}", "dispatchId": f"disp-{idx}", "runId": run_id}}}
                c.execute("INSERT INTO journal_submission_attempts VALUES (?, 1, ?, ?, 'accepted', ?)",
                          (orca_w, tu_w, th_w, json.dumps(origin)))
            (folder / f"rollout-synth-{th_w}.jsonl").write_text(
                self.meta(th_w)
                + json.dumps(self.codex_line(dict(self.event, request=f"rs-{idx}", response=f"ss-{idx}", turn=tu_w, output=20))) + "\n"
            )
            with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": orca_w, "CODEX_THREAD_ID": th_w}):
                execution.attach(self.wp, tid, "coding", "v1")
            done_it, _, _ = queue.done_task(
                tid, paths=self.wp, now=self.now, check_quota=False,
                quality=dict(version="v1", baseline="v0", model="m", risk="A", size="small", task_type="tool",
                             complete_usage=True, request_count=1),
            )
            self.assertEqual(done_it["usage_collection"]["requests_seen"], 1)
            if start_ph == "coordination":
                self.assertTrue(done_it["usage_collection"]["coverage_complete"])
                self.assertEqual(sum(done_it["token_totals"].values()), 75)
            else:
                self.assertFalse(done_it["usage_collection"]["coverage_complete"])
                self.assertIn("总控直接执行缺可归属计量", done_it["usage_collection"]["sources"])
                self.assertNotIn("token_totals", done_it)

    def test_r6_three_synthetic_requests_across_six_archive_and_recovery_paths_and_equal_total_conflict(self):
        import os
        from unittest.mock import patch

        def setup_case(wp, t0):
            spec = wp.workspace_root / "spec.md"
            spec.write_text("# S\n")
            orca_dir = wp.home_dir / ".orca"
            orca_dir.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(orca_dir / "orchestration.db") as c:
                c.executescript("""CREATE TABLE IF NOT EXISTS tasks(id TEXT,run_id TEXT);
                    CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                    CREATE TABLE IF NOT EXISTS dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);""")
                c.execute("INSERT OR REPLACE INTO runs VALUES ('run-r6','leader')")
            with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                c.executescript("""CREATE TABLE IF NOT EXISTS journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                    CREATE TABLE IF NOT EXISTS journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                    CREATE TABLE IF NOT EXISTS journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,
                        dispatch_state TEXT,admission_body_json TEXT);""")
            it, _ = queue.add_task(title="r6-3req", repo="tools", spec_path=str(spec), paths=wp, now=t0 - timedelta(minutes=10))
            tid = it["id"]
            with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "leader"}):
                queue.start_task(tid, paths=wp, now=t0 - timedelta(minutes=5), phase="coordination", version="v1")
            folder = wp.codex_sessions_dir / "2026/12/01"
            folder.mkdir(parents=True, exist_ok=True)
            for wname, ph in (("w1", "coding"), ("rv1", "review")):
                with sqlite3.connect(orca_dir / "orchestration.db") as c:
                    c.execute("INSERT INTO tasks VALUES (?, 'run-r6')", (f"task-{wname}",))
                with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "leader"}):
                    self.assertEqual(queue.main(["link-task", tid, "--orca-task", f"task-{wname}", "--phase", ph, "--version", "v1"], paths=wp), 0)
                with sqlite3.connect(orca_dir / "orchestration.db") as c:
                    c.execute("INSERT INTO dispatch_contexts VALUES (?, ?, 'run-r6', ?, 'dispatched', NULL, ?)",
                              (f"disp-{wname}", f"task-{wname}", f"orca-{wname}", f"h-{wname}"))
                with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                    c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES (?, 1, ?)", (f"orca-{wname}", f"tu-{wname}"))
                    c.execute("INSERT INTO journal_items VALUES (?, 1, ?, ?)", (f"orca-{wname}", f"tu-{wname}", f"tu-{wname}"))
                    origin = {"from": {"orchestration": {"taskId": f"task-{wname}", "dispatchId": f"disp-{wname}", "runId": "run-r6"}}}
                    c.execute("INSERT INTO journal_submission_attempts VALUES (?, 1, ?, ?, 'accepted', ?)",
                              (f"orca-{wname}", f"tu-{wname}", f"th-{wname}", json.dumps(origin)))
                with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": f"orca-{wname}", "CODEX_THREAD_ID": f"th-{wname}"}):
                    execution.attach(wp, tid, ph, "v1")
            (folder / "rollout-synth-th-w1.jsonl").write_text(
                self.meta("th-w1") + json.dumps(self.codex_line(dict(self.event, request="req-A", response="resp-A", turn="tu-w1", ts=t0.isoformat(), output=10, reasoning=2))) + "\n"
            )
            (folder / "rollout-synth-th-rv1.jsonl").write_text(
                self.meta("th-rv1") + json.dumps(self.codex_line(dict(self.event, request="req-R", response="resp-R", turn="tu-rv1", ts=(t0 + timedelta(minutes=1)).isoformat(), output=13, reasoning=2))) + "\n"
            )
            with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "orca-rv1", "CODEX_THREAD_ID": "th-rv1"}):
                self.assertEqual(queue.main(["review-result", tid, "--revision", "rev1", "--verdict", "fix"], paths=wp), 0)
            with execution.prepared_task(wp, tid, "tools") as (it_m, _, prep_m):
                mid = execution.collect_locked(wp, it_m, t0 + timedelta(minutes=5), prep_m)
            self.assertEqual((mid["requests_seen"], mid["coverage_complete"]), (2, True))
            # Now register & attach defect-fix worker w2 after first review returned 'fix'
            with sqlite3.connect(orca_dir / "orchestration.db") as c:
                c.execute("INSERT INTO tasks VALUES ('task-w2', 'run-r6')")
            with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "leader"}):
                self.assertEqual(queue.main(["link-task", tid, "--orca-task", "task-w2", "--phase", "defect-fix", "--version", "v1"], paths=wp), 0)
            with sqlite3.connect(orca_dir / "orchestration.db") as c:
                c.execute("INSERT INTO dispatch_contexts VALUES ('disp-w2', 'task-w2', 'run-r6', 'orca-w2', 'dispatched', NULL, 'h-w2')")
            with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES ('orca-w2', 1, 'tu-w2')")
                c.execute("INSERT INTO journal_items VALUES ('orca-w2', 1, 'tu-w2', 'tu-w2')")
                origin = {"from": {"orchestration": {"taskId": "task-w2", "dispatchId": "disp-w2", "runId": "run-r6"}}}
                c.execute("INSERT INTO journal_submission_attempts VALUES ('orca-w2', 1, 'tu-w2', 'th-w2', 'accepted', ?)", (json.dumps(origin),))
            with patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "orca-w2", "CODEX_THREAD_ID": "th-w2"}):
                execution.attach(wp, tid, "defect-fix", "v1")
            return tid, folder

        variants = (
            "unarchived_fresh",
            "pre_archived_14d",
            "direct_done_14d_archive",
            "pre_archived_100_cap",
            "direct_done_100_cap_archive",
            "interrupt_after_archive_write_recovery",
        )
        baseline_phases = None
        for variant in variants:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                wp.local_dir.mkdir(parents=True)
                t0 = self.now - (timedelta(days=14, hours=2) if "14d" in variant else timedelta(hours=2))
                tid, folder = setup_case(wp, t0)
                if variant == "pre_archived_14d":
                    rsi.prune_metrics(wp, now=self.now)
                elif variant in ("pre_archived_100_cap", "direct_done_100_cap_archive", "interrupt_after_archive_write_recovery"):
                    with wp.metrics_file.open("a") as f:
                        for idx in range(100):
                            f.write(json.dumps(dict(task=f"ops-{idx}", kind="ops", ts=(self.now - timedelta(minutes=30)).isoformat())) + "\n")
                    if variant == "pre_archived_100_cap":
                        rsi.prune_metrics(wp, now=self.now - timedelta(minutes=20))
                    elif variant == "interrupt_after_archive_write_recovery":
                        orig_write = rsi_metrics._write_text_atomic

                        def fail_metrics_write(path, content, *a, **kw):
                            if Path(path) == wp.metrics_file:
                                raise RuntimeError("simulated-crash")
                            return orig_write(path, content, *a, **kw)

                        with self.assertRaises(RuntimeError), patch.object(rsi_metrics, "_write_text_atomic", side_effect=fail_metrics_write):
                            rsi.prune_metrics(wp, now=self.now - timedelta(minutes=20))
                        rsi.prune_metrics(wp, now=self.now - timedelta(minutes=19))

                (folder / "rollout-synth-th-w2.jsonl").write_text(
                    self.meta("th-w2") + json.dumps(self.codex_line(dict(self.event, request="req-B", response="resp-B", turn="tu-w2", ts=(self.now - timedelta(minutes=5)).isoformat(), output=20, reasoning=2))) + "\n"
                )
                done_it, _, _ = queue.done_task(
                    tid, paths=wp, now=self.now, check_quota=False,
                    quality=dict(version="v1", baseline="v0", model="m", risk="A", size="small", task_type="tool",
                                 first_review="fix", review_rounds=2, development_rework=1, ci_reruns=1,
                                 complete_usage=True, request_count=3),
                )
                self.assertTrue(done_it["usage_collection"]["coverage_complete"])
                self.assertEqual(done_it["usage_collection"]["requests_seen"], 3)
                self.assertEqual(done_it["token_totals"], dict(cache_read=90, cache_write=15, new_input=60, output=43))
                # Repeated done rejected; repeated rescan idempotent
                with self.assertRaises(queue.QueueConflictError):
                    queue.done_task(tid, paths=wp, now=self.now, check_quota=False)
                with execution.prepared_task(wp, tid, "tools") as (it_r, _, prep_r):
                    rescan = execution.collect_locked(wp, it_r, self.now, prep_r)
                self.assertEqual((rescan["requests_seen"], rescan["coverage_complete"]), (3, True))
                rep = delivery.summary(wp, list(rsi.metric_rows(wp.metrics_file)), self.now, 7)
                self.assertEqual(rep["cohorts"][0]["cost"]["median"], 208)
                if baseline_phases is None:
                    baseline_phases = rep["phases"]
                else:
                    self.assertEqual(rep["phases"], baseline_phases)
                if wp.weekly_archive_file.exists():
                    arch_text = wp.weekly_archive_file.read_text()
                    for secret in ("th-w1", "th-rv1", "th-w2", "req-A", "resp-A", "tu-w1"):
                        self.assertNotIn(secret, arch_text)

        # R6-6: 10/20 -> 15/15 equal-total per-request conflict across archive + cross-task isolation
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
            wp.local_dir.mkdir(parents=True)
            t0 = self.now - timedelta(hours=2)
            tid, folder = setup_case(wp, t0)
            (folder / "rollout-synth-th-w2.jsonl").write_text(
                self.meta("th-w2") + json.dumps(self.codex_line(dict(self.event, request="req-B", response="resp-B", turn="tu-w2", ts=(t0 + timedelta(minutes=2)).isoformat(), output=20, reasoning=2))) + "\n"
            )
            with execution.prepared_task(wp, tid, "tools") as (it_3, _, prep_3):
                self.assertEqual(execution.collect_locked(wp, it_3, self.now, prep_3)["requests_seen"], 3)
            with wp.metrics_file.open("a") as f:
                for idx in range(100):
                    f.write(json.dumps(dict(task=f"ops-{idx}", kind="ops", ts=self.now.isoformat())) + "\n")
            rsi.prune_metrics(wp, now=self.now)
            # Cross-task isolation: another ticket cannot claim archived req-A without quarantining both tasks
            other_it, _ = queue.add_task(title="other-ticket", repo="tools", serial_group="g-other",
                                         spec_path=str(wp.workspace_root / "spec.md"), paths=wp, now=t0)
            other_Started = queue.start_task(other_it["id"], paths=wp, now=t0)
            self.assertEqual(delivery.book_locked(wp, other_Started, [dict(self.event, request="req-A", response="resp-A", ts=t0.isoformat(), output=10, reasoning=2)], self.now), 0)
            # Reset clean archive for same-task equal-total 10/20 -> 15/15 tamper test
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
            wp.local_dir.mkdir(parents=True)
            t0 = self.now - timedelta(hours=2)
            tid, folder = setup_case(wp, t0)
            (folder / "rollout-synth-th-w2.jsonl").write_text(
                self.meta("th-w2") + json.dumps(self.codex_line(dict(self.event, request="req-B", response="resp-B", turn="tu-w2", ts=(t0 + timedelta(minutes=2)).isoformat(), output=20, reasoning=2))) + "\n"
            )
            with execution.prepared_task(wp, tid, "tools") as (it_3, _, prep_3):
                self.assertEqual(execution.collect_locked(wp, it_3, self.now, prep_3)["requests_seen"], 3)
            with wp.metrics_file.open("a") as f:
                for idx in range(100):
                    f.write(json.dumps(dict(task=f"ops-{idx}", kind="ops", ts=self.now.isoformat())) + "\n")
            rsi.prune_metrics(wp, now=self.now)
            # Mutate A (10->15) and B (20->15) keeping task sum 43 constant
            (folder / "rollout-synth-th-w1.jsonl").write_text(
                self.meta("th-w1") + json.dumps(self.codex_line(dict(self.event, request="req-A", response="resp-A", turn="tu-w1", ts=t0.isoformat(), output=15, reasoning=2))) + "\n"
            )
            (folder / "rollout-synth-th-w2.jsonl").write_text(
                self.meta("th-w2") + json.dumps(self.codex_line(dict(self.event, request="req-B", response="resp-B", turn="tu-w2", ts=(t0 + timedelta(minutes=2)).isoformat(), output=15, reasoning=2))) + "\n"
            )
            with self.assertRaisesRegex(ValueError, "冲突"):
                delivery.store_usage(wp, tid, "tools", dict(task=tid, repo="tools", engine="codex", session="th-w1",
                                                            requests=["req-A"], phase="coding", version="v1"),
                                     now=self.now, provider=True)
            with execution.prepared_task(wp, tid, "tools") as (it_c, _, prep_c):
                conf_res = execution.collect_locked(wp, it_c, self.now, prep_c)
            self.assertFalse(conf_res["coverage_complete"])
            self.assertIsNone(conf_res["requests_seen"])
            self.assertIn("请求归属或用量冲突，已隔离", conf_res["sources"])

        # R6-7B: Interleaving prune_metrics during observe/freeze_cost seals 65 for count=1 and refuses count=2
        for supplied, expected in ((1, dict(cache_read=30, cache_write=5, new_input=20, output=10)), (2, None)):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                wp.local_dir.mkdir(parents=True)
                t0 = self.now - timedelta(hours=1)
                tid, folder = setup_case(wp, t0)
                # Remove review request so task has exactly 1 request of 65 tokens
                wp.metrics_file.unlink(missing_ok=True)
                items_s = queue.read_queue_snapshot(wp)
                items_s[0]["scheduled_tasks"] = [l for l in items_s[0]["scheduled_tasks"] if l["phase"] == "coding"]
                items_s[0]["execution_sessions"] = [b for b in items_s[0]["execution_sessions"] if b["phase"] == "coding"]
                items_s[0].pop("first_review_receipt", None)
                queue._write_items_atomic(wp, items_s)
                queue.done_task(tid, paths=wp, now=self.now - timedelta(minutes=5), check_quota=False,
                                quality=dict(version="v1", baseline="v0", model="m", risk="A", size="small", task_type="tool"))
                with wp.metrics_file.open("a") as f:
                    for idx in range(100):
                        f.write(json.dumps(dict(task=f"ops-{idx}", kind="ops", ts=self.now.isoformat())) + "\n")
                orig_act = rsi.active_metrics
                fired = []

                def inject_prune(p):
                    r = orig_act(p)
                    if not fired:
                        fired.append(1)
                        rsi._prune_metrics(p, now=self.now)
                    return r

                with patch.object(rsi, "active_metrics", side_effect=inject_prune):
                    delivery.observe(wp, tid, "tools", dict(version="v1", observed_at=self.now.isoformat(),
                                                            complete_usage=True, request_count=supplied), now=self.now)
                self.assertEqual(queue.read_queue_snapshot(wp)[0].get("token_totals"), expected)

    def test_r6_multi_model_phase_four_columns_rework_vs_ci_reruns_and_cli_audit_readback(self):
        import os
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            home = root / "home"
            (ws / ".local").mkdir(parents=True)
            (ws / "任务状态").mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# Isolated\n")
            (ws / "Agent集群协作规范.md").write_text("# Spec\n")
            spec = ws / "任务状态" / "s.md"
            spec.write_text("# Task\n")
            folder = home / ".codex" / "sessions" / "2026" / "12" / "01"
            folder.mkdir(parents=True)
            orca_dir = home / ".orca"
            orca_dir.mkdir(parents=True)
            with sqlite3.connect(orca_dir / "orchestration.db") as c:
                c.executescript("""CREATE TABLE tasks(id TEXT,run_id TEXT);
                    CREATE TABLE runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                    CREATE TABLE dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);
                    INSERT INTO runs VALUES ('run-cli', 'leader-cli');""")
            with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                c.executescript("""CREATE TABLE journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                    CREATE TABLE journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                    CREATE TABLE journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,dispatch_state TEXT,admission_body_json TEXT);""")

            def run_bin(orca_s, codex_s, *args, stdin="", ok=True):
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": str(home),
                    "AGENT_OPS_WORKSPACE": str(ws),
                    "PYTHONPATH": str(self.wp.package_root / "src"),
                    "ORCA_AGENT_SESSION_ID": orca_s,
                    "CODEX_THREAD_ID": codex_s,
                }
                p = subprocess.run([sys.executable, str(self.wp.package_root / "bin/agent-ops"), *args],
                                   env=env, input=stdin, text=True, capture_output=True, check=False)
                if ok:
                    self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
                else:
                    self.assertNotEqual(p.returncode, 0)
                return p

            tid = json.loads(run_bin("leader-cli", "", "queue", "add", "--title", "cli-rework-audit",
                                     "--repo", "tools", "--spec", str(spec), "--json").stdout)["item"]["id"]
            run_bin("leader-cli", "", "queue", "start", tid, "--version", "v1")

            ts_now = datetime.now(timezone.utc)
            plan = [
                ("wc", "coding", "m-code", 30, 5, 20, 10),
                ("rv1", "review", "m-rev", 30, 5, 20, 13),
                ("wf", "defect-fix", "m-code", 40, 5, 25, 20),
                ("wg", "change", "m-code", 10, 2, 8, 5),
                ("we", "environment", "m-fast", 15, None, 10, 4),
                ("rv2", "review", "m-rev", 20, 0, 10, 7),
            ]
            for idx, (name, ph, mod, cr, cw, ni, out_t) in enumerate(plan):
                with sqlite3.connect(orca_dir / "orchestration.db") as c:
                    c.execute("INSERT INTO tasks VALUES (?, 'run-cli')", (f"task-{name}",))
                run_bin("leader-cli", "", "queue", "link-task", tid, "--orca-task", f"task-{name}", "--phase", ph, "--version", "v1")
                with sqlite3.connect(orca_dir / "orchestration.db") as c:
                    c.execute("INSERT INTO dispatch_contexts VALUES (?, ?, 'run-cli', ?, 'dispatched', NULL, ?)",
                              (f"disp-{name}", f"task-{name}", f"orca-{name}", f"h-{name}"))
                with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                    c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES (?, 1, ?)", (f"orca-{name}", f"tu-{name}"))
                    c.execute("INSERT INTO journal_items VALUES (?, 1, ?, ?)", (f"orca-{name}", f"tu-{name}", f"tu-{name}"))
                    origin = {"from": {"orchestration": {"taskId": f"task-{name}", "dispatchId": f"disp-{name}", "runId": "run-cli"}}}
                    c.execute("INSERT INTO journal_submission_attempts VALUES (?, 1, ?, ?, 'accepted', ?)",
                              (f"orca-{name}", f"tu-{name}", f"th-{name}", json.dumps(origin)))
                run_bin(f"orca-{name}", f"th-{name}", "queue", "attach", tid, "--phase", ph, "--version", "v1")
                ev = dict(self.event, request=f"req-{name}", response=f"res-{name}", turn=f"tu-{name}",
                          model=mod, cache_read=cr, cache_write=cw, new_input=ni, output=out_t, reasoning=2,
                          ts=datetime.now(timezone.utc).isoformat())
                (folder / f"rollout-synth-th-{name}.jsonl").write_text(self.meta(f"th-{name}") + json.dumps(self.codex_line(ev)) + "\n")

            # First review records 'fix'; re-verification rv2 cannot overwrite first_review_receipt
            run_bin("orca-rv1", "th-rv1", "queue", "review-result", tid, "--revision", "r1", "--verdict", "fix")
            run_bin("orca-rv2", "th-rv2", "queue", "review-result", tid, "--revision", "r2", "--verdict", "pass", ok=False)

            q_in = json.dumps(dict(
                version="v1", baseline="v0", model="m-code", risk="A", size="small", task_type="coding",
                first_review="fix", review_rounds=2, development_rework=1, ci_reruns=3, scope_changes=1, post_deploy_fixes=0,
            ))
            done_out = json.loads(run_bin("leader-cli", "", "queue", "done", tid, "--no-quota", "--quality-stdin", "--json", stdin=q_in).stdout)["item"]
            self.assertEqual(done_out["quality"]["first_review"], "fix")
            self.assertFalse(done_out["usage_collection"]["coverage_complete"])
            self.assertNotIn("token_totals", done_out)

            rsi_before = run_bin("leader-cli", "", "rsi", "analyze").stdout
            det_before = json.loads(next(l.split("：", 1)[1] for l in rsi_before.splitlines() if l.startswith("- 交付明细 JSON：")))
            audit_before = run_bin("leader-cli", "", "audit", "--no-write", "--no-ci", "--no-quota").stdout

            # Trigger 100-cap archival via real CLI ops records + analyze
            wp_iso = WorkspacePaths.from_env(ws, home_dir=home)
            with wp_iso.metrics_file.open("a") as f:
                for idx in range(100):
                    f.write(json.dumps(dict(task=f"ops-{idx}", kind="ops", ts=ts_now.isoformat())) + "\n")
            rsi_after = run_bin("leader-cli", "", "rsi", "analyze").stdout
            det_after = json.loads(next(l.split("：", 1)[1] for l in rsi_after.splitlines() if l.startswith("- 交付明细 JSON：")))
            audit_after = run_bin("leader-cli", "", "audit", "--no-write", "--no-ci", "--no-quota").stdout

            self.assertEqual(det_before["phases"], det_after["phases"])
            self.assertEqual(det_before["models"], det_after["models"])
            self.assertEqual(det_before["model_phases"], det_after["model_phases"])
            self.assertEqual(det_after["phases"]["environment"]["cache_write"], {"known": None, "missing": 1})
            self.assertEqual(det_after["phases"]["environment"]["total"], {"known": None, "missing": 1})
            self.assertEqual(det_after["phases"]["defect-fix"]["total"], {"known": 90, "missing": 0})
            self.assertEqual(det_after["phases"]["change"]["total"], {"known": 25, "missing": 0})
            self.assertEqual(det_after["cohorts"][0]["reviews"], {"fix": 1})
            self.assertEqual(det_after["cohorts"][0]["counts"]["development_rework"]["median"], 1)
            self.assertEqual(det_after["cohorts"][0]["counts"]["ci_reruns"]["median"], 3)
            self.assertIn("- 阶段与模型用量：", audit_before)
            self.assertIn("- 阶段与模型用量：", audit_after)
            self.assertIn("真实开发整改中位数=1", audit_after)
            self.assertIn("CI重跑中位数=3", audit_after)

    def _init_r6_r2_ticket(self, wp, t0, title="r2-ticket", serial_group="", start_phase="coordination"):
        from unittest.mock import patch
        (wp.workspace_root / "任务状态").mkdir(parents=True, exist_ok=True)
        (wp.workspace_root / "AGENTS.md").write_text("# Isolated\n")
        (wp.workspace_root / "Agent集群协作规范.md").write_text("# Spec\n")
        spec = wp.workspace_root / "任务状态" / "s.md"
        spec.write_text("# Task\n")
        orca_dir = wp.home_dir / ".orca"
        orca_dir.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(orca_dir / "orchestration.db") as c:
            c.executescript(
                """CREATE TABLE IF NOT EXISTS tasks(id TEXT,run_id TEXT);
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                CREATE TABLE IF NOT EXISTS dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);
                INSERT OR REPLACE INTO runs VALUES ('run-r2', 'leader');"""
            )
        with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
            c.executescript(
                """CREATE TABLE IF NOT EXISTS journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                CREATE TABLE IF NOT EXISTS journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                CREATE TABLE IF NOT EXISTS journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,dispatch_state TEXT,admission_body_json TEXT);"""
            )
        it, _ = queue.add_task(title=title, repo="tools", serial_group=serial_group, spec_path=str(spec), paths=wp, now=t0 - timedelta(minutes=20))
        tid = it["id"]
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "leader"}):
            queue.start_task(tid, paths=wp, now=t0 - timedelta(minutes=15), phase=start_phase, version="v1")
        return tid

    def _bind_r6_r2_worker(self, wp, tid, name, phase, codex_thread, turn_id, version="v1", attach=True):
        from unittest.mock import patch
        orca_dir = wp.home_dir / ".orca"
        orca_worker = f"orca-{name}"
        with sqlite3.connect(orca_dir / "orchestration.db") as c:
            c.execute("INSERT INTO tasks VALUES (?, 'run-r2')", (f"task-{name}",))
        with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "leader"}):
            self.assertEqual(queue.main(["link-task", tid, "--orca-task", f"task-{name}", "--phase", phase, "--version", version], paths=wp), 0)
        with sqlite3.connect(orca_dir / "orchestration.db") as c:
            c.execute("INSERT INTO dispatch_contexts VALUES (?, ?, 'run-r2', ?, 'dispatched', NULL, ?)",
                      (f"disp-{name}", f"task-{name}", orca_worker, f"handle-{orca_worker}"))
        if not attach:
            return
        if codex_thread is not None:
            with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                c.execute("INSERT OR REPLACE INTO journal_chat_state VALUES (?, 1, ?)", (orca_worker, turn_id))
                c.execute("INSERT INTO journal_items VALUES (?, 1, ?, ?)", (orca_worker, turn_id, turn_id))
                origin = {"from": {"orchestration": {"taskId": f"task-{name}", "dispatchId": f"disp-{name}", "runId": "run-r2"}}}
                c.execute("INSERT INTO journal_submission_attempts VALUES (?, 1, ?, ?, 'accepted', ?)",
                          (orca_worker, turn_id, codex_thread, json.dumps(origin)))
            with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": orca_worker, "CODEX_THREAD_ID": codex_thread}):
                execution.attach(wp, tid, phase, version)
        else:
            with patch.dict("os.environ", {
                "ORCA_AGENT_SESSION_ID": orca_worker,
                "ORCA_TERMINAL_HANDLE": f"handle-{orca_worker}",
                "CLAUDE_SESSION_ID": f"claude-{name}",
                "CODEX_THREAD_ID": "",
            }):
                execution.attach(wp, tid, phase, version)

    def test_r6_r2_first_closure_without_prerecord_all_old_mixed_100cap_and_all_prerec_all_old(self):
        from unittest.mock import patch

        base_now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        for mode in (
            "no_prerec_all_old_14d",
            "no_prerec_mixed_old_new_14d",
            "no_prerec_100_cap",
            "all_prerec_all_old_14d_no_external_prune",
            "ambiguous_old_replay_archive",
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                wp.local_dir.mkdir(parents=True)
                is_old = mode != "no_prerec_100_cap"
                t0 = base_now - (timedelta(days=15) if is_old else timedelta(hours=2))
                tid = self._init_r6_r2_ticket(wp, t0, title=mode)
                self._bind_r6_r2_worker(wp, tid, "w1", "coding", "th-w1", "tu-w1")
                self._bind_r6_r2_worker(wp, tid, "rv1", "review", "th-rv1", "tu-rv1")
                self._bind_r6_r2_worker(wp, tid, "w2", "defect-fix", "th-w2", "tu-w2")
                folder = wp.codex_sessions_dir / "2026/11/28"
                folder.mkdir(parents=True)
                ts_a = t0.isoformat()
                ts_r = (t0 + timedelta(minutes=1)).isoformat()
                ts_b = (base_now - timedelta(minutes=5)).isoformat() if "mixed" in mode else (t0 + timedelta(minutes=2)).isoformat()
                for sess, req, resp, turn, mod, out_v, ts_v in (
                    ("th-w1", "req-A", "resp-A", "tu-w1", "m-code", 10, ts_a),
                    ("th-rv1", "req-R", "resp-R", "tu-rv1", "m-rev", 13, ts_r),
                    ("th-w2", "req-B", "resp-B", "tu-w2", "m-code", 20, ts_b),
                ):
                    ev = dict(self.event, request=req, response=resp, turn=turn, model=mod, output=out_v, reasoning=2, ts=ts_v)
                    (folder / f"rollout-synth-{sess}.jsonl").write_text(self.meta(sess) + json.dumps(self.codex_line(ev)) + "\n")
                with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-rv1", "CODEX_THREAD_ID": "th-rv1"}):
                    self.assertEqual(queue.main(["review-result", tid, "--revision", "r1", "--verdict", "fix"], paths=wp), 0)

                if mode == "all_prerec_all_old_14d_no_external_prune":
                    with execution.prepared_task(wp, tid, "tools") as (it_m, _, prep_m):
                        mid = execution.collect_locked(wp, it_m, t0 + timedelta(minutes=10), prep_m)
                    self.assertEqual((mid["requests_seen"], mid["coverage_complete"]), (3, True))
                elif mode == "no_prerec_100_cap":
                    with wp.metrics_file.open("a") as f:
                        for idx in range(100):
                            f.write(json.dumps(dict(task=f"ops-{idx}", kind="ops", ts=(base_now - timedelta(minutes=30)).isoformat())) + "\n")
                elif mode == "ambiguous_old_replay_archive":
                    wp.weekly_archive_file.write_text(json.dumps({
                        "week": "2026-W48", "archived_at": (t0 + timedelta(days=1)).isoformat(),
                        "runs": 0, "ops": 0, "conflicted_tasks": [],
                        "usage_floor_utc": True, "usage_floor": (t0 + timedelta(hours=1)).isoformat(),
                        "usage_replay": {},
                    }) + "\n")

                if is_old:
                    with self.assertRaisesRegex(ValueError, "保留窗口"):
                        delivery.store_usage(
                            wp, tid, "tools",
                            dict(task=tid, repo="tools", engine="codex", session="th-w1", requests=["req-A"], phase="coding", version="v1"),
                            now=base_now, provider=True,
                        )

                done_it, _, _ = queue.done_task(
                    tid, paths=wp, now=base_now, check_quota=False,
                    quality=dict(version="v1", baseline="v0", model="m-code", risk="A", size="small", task_type="tooling",
                                 first_review="fix", review_rounds=2, development_rework=1, ci_reruns=0,
                                 complete_usage=True, request_count=3),
                )
                act_rows = [r for r in rsi.metric_rows(wp.metrics_file) if r]
                self.assertLessEqual(len(act_rows), 100)
                self.assertEqual(sum(1 for r in act_rows if delivery.parse_iso_ts(r["ts"]) < base_now - timedelta(days=14)), 0)
                if mode == "ambiguous_old_replay_archive":
                    self.assertFalse(done_it["usage_collection"]["coverage_complete"])
                    self.assertIsNone(done_it["usage_collection"]["requests_seen"])
                    self.assertNotIn("token_totals", done_it)
                    self.assertIn("旧归档重放边界不可区分，覆盖未知", done_it["usage_collection"]["sources"])
                else:
                    self.assertTrue(done_it["usage_collection"]["coverage_complete"])
                    self.assertEqual(done_it["usage_collection"]["requests_seen"], 3)
                    self.assertEqual(done_it["token_totals"]["output"], 43)
                    self.assertEqual(sum(done_it["token_totals"].values()), 208)

    def test_bad_archive_receipts_are_reported_uncounted_and_block_collection_and_closure(self):
        base_now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        damage = {
            "intact": lambda info: None,
            "missing": lambda info: info.pop("receipts"),
            "short": lambda info: info["receipts"].pop(),
            "corrupt": lambda info: info["receipts"].__setitem__(0, {"ids": "not-a-list"}),
        }
        for variant, spoil in damage.items():
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                wp.local_dir.mkdir(parents=True)
                t0 = base_now - timedelta(hours=2)
                tid = self._init_r6_r2_ticket(wp, t0, title=variant)
                folder = wp.codex_sessions_dir / "2026/12/13"
                folder.mkdir(parents=True)
                for name, phase, output in (("w1", "coding", 10), ("w2", "defect-fix", 20)):
                    self._bind_r6_r2_worker(wp, tid, name, phase, f"th-{name}", f"tu-{name}")
                    event = dict(self.event, request=f"req-{name}", response=f"resp-{name}", turn=f"tu-{name}",
                                 model="m-code", output=output, reasoning=2, ts=t0.isoformat())
                    (folder / f"rollout-synth-th-{name}.jsonl").write_text(
                        self.meta(f"th-{name}") + json.dumps(self.codex_line(event)) + "\n")
                execution.collect_task(wp, tid, "tools")
                rsi.prune_metrics(wp, now=base_now, max_active_records=0)
                rows = [json.loads(ln) for ln in wp.weekly_archive_file.read_text().splitlines()]
                for row in rows:
                    for info in row["usage_tasks"].values():
                        spoil(info)
                rsi.write_archive(wp, rows)
                archive_before = wp.weekly_archive_file.read_bytes()
                metrics_before = wp.metrics_file.read_bytes()
                intact = variant == "intact"

                with execution.prepared_task(wp, tid, "tools") as (item, _, prepared):
                    again = execution.collect_locked(wp, item, base_now, prepared)
                self.assertEqual((again["requests_seen"], again["coverage_complete"]), (2, True) if intact else (None, False))
                if not intact:
                    self.assertEqual(again["sources"], ["有请求回执", "有请求回执", "存在归档、归属或时间冲突，本批未确认"])
                    with self.assertRaisesRegex(ValueError, "归档格式损坏"):
                        delivery.store_usage(
                            wp, tid, "tools",
                            dict(task=tid, repo="tools", engine="codex", session="th-w1", requests=["req-w1"],
                                 phase="coding", version="v1"),
                            now=base_now, provider=True)
                self.assertEqual(wp.metrics_file.read_bytes(), metrics_before)

                done, _, _ = queue.done_task(
                    tid, paths=wp, now=base_now, check_quota=False,
                    quality=dict(version="v1", baseline="v0", model="m-code", risk="A", size="small",
                                 task_type="coding", complete_usage=True, request_count=2))
                self.assertIs(done["usage_collection"]["coverage_complete"], intact)
                if intact:
                    self.assertEqual(sum(done["token_totals"].values()), 140)
                else:
                    self.assertNotIn("token_totals", done)
                self.assertEqual(wp.weekly_archive_file.read_bytes(), archive_before)

                report = delivery.summary(wp, None, base_now, 7)
                self.assertEqual(report["malformed_metrics"], 0 if intact else 1)
                self.assertIn(f"格式损坏 {0 if intact else 1}。", delivery.report_lines(report)[0])
                cells = {(m, p): (b["total"]["known"], b["total"]["missing"])
                         for m, phs in report["model_phases"].items() for p, b in phs.items()}
                self.assertEqual(cells, {("codex/m-code", "coding"): (65, 0), ("codex/m-code", "defect-fix"): (75, 0)}
                                 if intact else {("unknown", "coding"): (None, 1), ("unknown", "defect-fix"): (None, 1)})
                self.assertEqual(report["cohorts"][0]["cost"]["n"], 1 if intact else 0)

    def test_damaged_partial_state_is_a_conflict_until_pruning_drops_it_and_never_double_counts(self):
        base_now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        known = {("codex/m-code", "coding"): (65, 0)}

        def cells(report):
            return {(m, p): (b["total"]["known"], b["total"]["missing"])
                    for m, phs in report["model_phases"].items() for p, b in phs.items()}

        for partial in ("zz", 5):
            for pruned in (False, True):
                with self.subTest(partial=partial, pruned=pruned), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                    wp.local_dir.mkdir(parents=True)
                    t0 = base_now - timedelta(hours=2)
                    tid = self._init_r6_r2_ticket(wp, t0, title="partial")
                    self._bind_r6_r2_worker(wp, tid, "w1", "coding", "th-w1", "tu-w1")
                    folder = wp.codex_sessions_dir / "2026/12/13"
                    folder.mkdir(parents=True)
                    event = dict(self.event, request="req-w1", response="resp-w1", turn="tu-w1", model="m-code",
                                 output=10, reasoning=2, ts=t0.isoformat())
                    (folder / "rollout-synth-th-w1.jsonl").write_text(
                        self.meta("th-w1") + json.dumps(self.codex_line(event)) + "\n")
                    execution.collect_task(wp, tid, "tools")
                    rsi.prune_metrics(wp, now=base_now, max_active_records=0)
                    rows = [json.loads(ln) for ln in wp.weekly_archive_file.read_text().splitlines()]
                    next(iter(rows[0]["usage_tasks"].values()))["receipts"][0]["partial"] = partial
                    rsi.write_archive(wp, rows)
                    now = base_now
                    if pruned:
                        now = base_now + timedelta(days=20)
                        wp.metrics_file.write_text(json.dumps(dict(task="x", kind="ops", ts=base_now.isoformat())) + "\n")
                        rsi.prune_metrics(wp, now=now)
                    queue_items = queue.read_queue_snapshot(wp)
                    queue._write_items_atomic(wp, [dict(queue_items[0], status="done", updated_at=base_now.isoformat())])
                    report = delivery.summary(wp, None, now, 30)
                    self.assertEqual((cells(report), report["malformed_metrics"]), (known, 0))
                    queue._write_items_atomic(wp, queue_items)

                    metrics_before = wp.metrics_file.read_bytes()
                    with execution.prepared_task(wp, tid, "tools") as (item, _, prepared):
                        got = execution.collect_locked(wp, item, now, prepared)
                    self.assertEqual((got["requests_seen"], got["coverage_complete"]), (1, True) if pruned else (None, False))
                    self.assertEqual("请求归属或用量冲突，已隔离" in got["sources"], not pruned)
                    self.assertEqual(wp.metrics_file.read_bytes(), metrics_before)
                    after = [json.loads(ln) for ln in wp.weekly_archive_file.read_text().splitlines()]
                    for tasks in (after[0]["usage_tasks"], rows[0]["usage_tasks"]):
                        next(iter(tasks.values()))["receipts"][0].pop("partial", None)
                    self.assertEqual(after[0]["usage_tasks"], rows[0]["usage_tasks"])

    def test_r6_r2_same_request_missing_field_completion_vs_known_value_conflict_identical_across_archive(self):
        base_now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        for archived_between in (False, True):
            for via_book in (False, True):
                with self.subTest(archived_between=archived_between, via_book=via_book), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                    wp.local_dir.mkdir(parents=True)
                    t0 = base_now - timedelta(hours=1)
                    tid = self._init_r6_r2_ticket(wp, t0)
                    self._bind_r6_r2_worker(wp, tid, "w1", "coding", "th-w1", "tu-w1")
                    folder = wp.codex_sessions_dir / "2026/12/13"
                    folder.mkdir(parents=True)
                    it_snap = queue.read_queue_snapshot(wp)[0]
                    half1 = dict(
                        request="req-A", response="resp-A", engine="codex", session="th-w1",
                        model=None, version="v1", phase="coding", ts=t0.isoformat(),
                        turn="tu-w1", dispatch="disp-w1", native_task="task-w1",
                        cache_read=30, cache_write=None, new_input=None, output=10, reasoning=2, provider_total=65,
                    )
                    with rsi.metrics_lock(wp):
                        self.assertEqual(delivery.book_locked(wp, it_snap, [half1], t0 + timedelta(minutes=1)), 1)
                    if archived_between:
                        rsi.prune_metrics(wp, now=t0 + timedelta(minutes=2), max_active_records=0)
                        raw_arch = wp.weekly_archive_file.read_text()
                        self.assertNotIn("th-w1", raw_arch)
                        self.assertNotIn("req-A", raw_arch)

                    half2_ev = dict(self.event, request="req-A", response="resp-A", session="th-w1",
                                    turn="tu-w1", dispatch="disp-w1", native_task="task-w1",
                                    model="m-code", output=10, reasoning=2, ts=t0.isoformat())
                    (folder / "rollout-synth-th-w1.jsonl").write_text(self.meta("th-w1") + json.dumps(self.codex_line(half2_ev)) + "\n")
                    if via_book:
                        with rsi.metrics_lock(wp):
                            self.assertEqual(delivery.book_locked(wp, it_snap, [half2_ev], base_now - timedelta(minutes=5)), 1)
                        if archived_between:
                            with rsi.metrics_lock(wp), self.assertRaisesRegex(ValueError, "已归档"):
                                delivery.book_locked(wp, it_snap, [half2_ev], base_now - timedelta(minutes=4))
                    with execution.prepared_task(wp, tid, "tools") as (it_2, _, prep_2):
                        res_ok = execution.collect_locked(wp, it_2, base_now - timedelta(minutes=3), prep_2)
                    self.assertEqual((res_ok["requests_seen"], res_ok["coverage_complete"]), (1, True))

                    q_snap = queue.read_queue_snapshot(wp)
                    queue._write_items_atomic(wp, [dict(q_snap[0], status="done", updated_at=(base_now - timedelta(minutes=3)).isoformat())])
                    rep_ok = delivery.summary(wp, None, base_now - timedelta(minutes=3), 7)
                    queue._write_items_atomic(wp, q_snap)
                    self.assertEqual(rep_ok["model_phases"]["codex/m-code"]["coding"], {
                        "cache_read": {"known": 30, "missing": 0},
                        "cache_write": {"known": 5, "missing": 0},
                        "new_input": {"known": 20, "missing": 0},
                        "output": {"known": 10, "missing": 0},
                        "total": {"known": 65, "missing": 0},
                    })

                    # Known-value conflict (output 10 -> 19) must quarantine instead of overwriting 10
                    bad_ev = dict(half2_ev, output=19)
                    (folder / "rollout-synth-th-w1.jsonl").write_text(self.meta("th-w1") + json.dumps(self.codex_line(bad_ev)) + "\n")
                    with execution.prepared_task(wp, tid, "tools") as (it_3, _, prep_3):
                        res_bad = execution.collect_locked(wp, it_3, base_now, prep_3)
                    self.assertFalse(res_bad["coverage_complete"])
                    self.assertIsNone(res_bad["requests_seen"])
                    self.assertIn("请求归属或用量冲突，已隔离", res_bad["sources"])
                    self.assertEqual(delivery.summary(wp, None, base_now, 7)["usage_conflict_tasks"], 1)

    def test_r6_r2_unmetered_subtasks_and_unphased_old_archive_explicit_unknown_in_model_x_phase_cross_table(self):
        from unittest.mock import patch
        from agent_ops import audit

        base_now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
            wp.local_dir.mkdir(parents=True)
            t0 = base_now - timedelta(hours=2)

            tid1 = self._init_r6_r2_ticket(wp, t0, title="mixed-subtasks", serial_group="g1")
            self._bind_r6_r2_worker(wp, tid1, "clw", "coding", None, "tu-none")
            self._bind_r6_r2_worker(wp, tid1, "unatt", "environment", "th-unatt", "tu-unatt", attach=False)
            self._bind_r6_r2_worker(wp, tid1, "rv1", "review", "th-rv1", "tu-rv1")
            self._bind_r6_r2_worker(wp, tid1, "fx1", "defect-fix", "th-fx1", "tu-fx1")
            folder = wp.codex_sessions_dir / "2026/12/13"
            folder.mkdir(parents=True)
            (folder / "rollout-synth-th-rv1.jsonl").write_text(
                self.meta("th-rv1") + json.dumps(self.codex_line(dict(self.event, request="req-R1", response="resp-R1", turn="tu-rv1", model="m-rev", output=13, reasoning=2, ts=t0.isoformat()))) + "\n"
            )
            (folder / "rollout-synth-th-fx1.jsonl").write_text(
                self.meta("th-fx1") + json.dumps(self.codex_line(dict(self.event, request="req-F1", response="resp-F1", turn="tu-fx1", model="m-code", output=35, reasoning=2, ts=(t0 + timedelta(minutes=1)).isoformat()))) + "\n"
            )
            with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-rv1", "CODEX_THREAD_ID": "th-rv1"}):
                self.assertEqual(queue.main(["review-result", tid1, "--revision", "r1", "--verdict", "fix"], paths=wp), 0)
            queue.done_task(
                tid1, paths=wp, now=base_now - timedelta(minutes=20), check_quota=False,
                quality=dict(version="v1", baseline="v0", model="m-code", risk="A", size="small", task_type="coding",
                             first_review="fix", review_rounds=2, development_rework=1, ci_reruns=2),
            )

            tid2 = self._init_r6_r2_ticket(wp, t0, title="old-unphased", serial_group="g2")
            self._bind_r6_r2_worker(wp, tid2, "oldw", "coding", "th-oldw", "tu-oldw")
            (folder / "rollout-synth-th-oldw.jsonl").write_text(
                self.meta("th-oldw") + json.dumps(self.codex_line(dict(self.event, request="req-O1", response="resp-O1", turn="tu-oldw", model="m-legacy", output=10, reasoning=2, ts=t0.isoformat()))) + "\n"
            )
            queue.done_task(
                tid2, paths=wp, now=base_now - timedelta(minutes=10), check_quota=False,
                quality=dict(version="v1", baseline="v0", model="m-legacy", risk="A", size="small", task_type="coding",
                             complete_usage=True, request_count=1),
            )
            all_act = [json.loads(ln) for ln in wp.metrics_file.read_text().splitlines() if ln.strip()]
            wp.metrics_file.write_text("".join(json.dumps(r) + "\n" for r in all_act if r.get("task") == tid2))
            rsi.prune_metrics(wp, now=base_now, max_active_records=0)
            arch_rows = [json.loads(ln) for ln in wp.weekly_archive_file.read_text().splitlines() if ln.strip()]
            for r in arch_rows:
                for info in (r.get("usage_tasks") or {}).values():
                    info.pop("model_phases", None)
            rsi.write_archive(wp, arch_rows)
            wp.metrics_file.write_text("".join(json.dumps(r) + "\n" for r in all_act if r.get("task") == tid1))

            rep = delivery.summary(wp, None, base_now, 7)
            self.assertEqual(rep["model_phases"]["claude/unknown"]["coding"]["output"], {"known": None, "missing": 1})
            self.assertEqual(rep["model_phases"]["unknown"]["environment"]["output"], {"known": None, "missing": 1})
            self.assertEqual(rep["model_phases"]["codex/m-legacy"]["unknown"]["total"], {"known": 65, "missing": 0})
            self.assertEqual(rep["model_phases"]["codex/m-code"]["defect-fix"]["total"], {"known": 90, "missing": 0})
            self.assertEqual(rep["model_phases"]["codex/m-rev"]["review"]["total"], {"known": 68, "missing": 0})
            self.assertEqual(rep["usage_totals"]["total"], {"known": 223, "missing": 2})
            audit_md = audit.generate_audit_report(paths=wp, now=base_now, include_quota=False, include_ci=False, write_report=False)
            self.assertIn("模型×阶段 claude/unknown×coding: 四列[未知(缺1)/未知(缺1)/未知(缺1)/未知(缺1)] 合计=未知(缺1)", audit_md)
            self.assertIn("codex/m-legacy×unknown: 四列[30/5/20/10] 合计=65", audit_md)
            self.assertIn("unknown×environment: 四列[未知(缺1)/未知(缺1)/未知(缺1)/未知(缺1)] 合计=未知(缺1)", audit_md)
            self.assertIn("总汇总: 四列[90(缺2)/15(缺2)/60(缺2)/58(缺2)] 合计=223(缺2)", audit_md)
