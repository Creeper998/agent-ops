"""Unit tests for cross-session task queue, serial-group mutex, concurrency, and idle Leader notify."""

from __future__ import annotations

import io
import json
import multiprocessing
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops import brief, queue  # noqa: E402
from agent_ops.paths import PACKAGE_ROOT, WorkspacePaths  # noqa: E402


def _mp_start_worker(ws_str: str, pkg_str: str, home_str: str, task_id: str, barrier, out_q) -> None:
    wp = WorkspacePaths(Path(ws_str), Path(pkg_str), Path(home_str))
    barrier.wait()
    try:
        queue.start_task(task_id, paths=wp)
        out_q.put(("ok", task_id))
    except queue.QueueConflictError as exc:
        out_q.put(("conflict", str(exc)))
    except Exception as exc:
        out_q.put(("err", f"{type(exc).__name__}: {exc}"))


def _mp_add_worker(ws_str: str, pkg_str: str, home_str: str, spec_str: str, idx: int, barrier, out_q) -> None:
    wp = WorkspacePaths(Path(ws_str), Path(pkg_str), Path(home_str))
    barrier.wait()
    try:
        item, _ = queue.add_task(
            title=f"concurrent-task-{idx}",
            repo="demo-frontend",
            spec_path=spec_str,
            paths=wp,
        )
        out_q.put(("ok", item["id"]))
    except Exception as exc:
        out_q.put(("err", f"{type(exc).__name__}: {exc}"))


class TaskQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ws = root / "ws"
        self.pkg = root / "pkg"
        self.home = root / "home"
        (self.ws / ".local").mkdir(parents=True)
        (self.ws / "config").mkdir(parents=True)
        self.paths = WorkspacePaths(self.ws, self.pkg, self.home)
        self.spec_a = self.ws / "任务状态" / "spec-a.md"
        self.spec_b = self.ws / "任务状态" / "spec-b.md"
        self.spec_a.parent.mkdir(parents=True)
        self.spec_a.write_text("# Spec A\n", encoding="utf-8")
        self.spec_b.write_text("# Spec B\n", encoding="utf-8")
        self.t0 = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_read_queue_snapshot_disappearing_file_and_legacy_alias(self):
        self.paths.task_queue_file.write_text("[]")
        with mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError):
            self.assertEqual(queue.read_queue_snapshot(self.paths), [])
        self.assertIs(queue._read_items_unlocked, queue.read_queue_snapshot)

    def test_add_validates_spec_and_generates_sequential_ids(self) -> None:
        with self.assertRaises(queue.QueueNotFoundError):
            queue.add_task(
                title="missing spec",
                repo="demo-frontend",
                spec_path="任务状态/does-not-exist.md",
                paths=self.paths,
                now=self.t0,
            )

        q1, _ = queue.add_task(
            title="修复列表闪烁",
            repo="demo-frontend",
            spec_path="任务状态/spec-a.md",
            domain="frontend-ui",
            priority="P1",
            auth_tier="A",
            source="bot:技术小助手",
            paths=self.paths,
            now=self.t0,
        )
        q2, _ = queue.add_task(
            title="紧急修复强平提示",
            repo="demo-frontend",
            spec_path=str(self.spec_b),
            priority="P0",
            auth_tier="B",
            paths=self.paths,
            now=datetime(2026, 12, 4, 16, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(q1["id"], "Q-20261204-001")
        self.assertEqual(q2["id"], "Q-20261204-002")
        self.assertEqual(q1["serial_group"], "demo-frontend")
        self.assertEqual(q1["spec_path"], str(self.spec_a.resolve()))
        self.assertEqual(q1["status"], "queued")

    def test_unicode_line_separators_roundtrip_and_corrupt_file_blocks_mutation(self) -> None:
        q1, _ = queue.add_task(
            title="第一行\u2028第二行\u2029第三行",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            paths=self.paths,
            now=self.t0,
        )
        queue.start_task(q1["id"], paths=self.paths, now=self.t0)
        loaded = queue.load_queue(self.paths)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["title"], "第一行\u2028第二行\u2029第三行")
        self.assertEqual(loaded[0]["status"], "running")

        # Corrupt line must raise QueueCorruptError and leave bytes untouched
        with self.paths.task_queue_file.open("a", encoding="utf-8") as fh:
            fh.write("{bad-json\n")
        before_bytes = self.paths.task_queue_file.read_bytes()
        with self.assertRaises(queue.QueueCorruptError):
            queue.add_task(title="new", repo="demo-frontend", spec_path=str(self.spec_b), paths=self.paths)
        with self.assertRaises(queue.QueueCorruptError):
            queue.start_task(q1["id"], paths=self.paths)
        self.assertEqual(self.paths.task_queue_file.read_bytes(), before_bytes)

    def test_priority_fifo_and_same_serial_group_mutex(self) -> None:
        fe_p2, _ = queue.add_task(
            title="fe low",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            priority="P2",
            paths=self.paths,
            now=datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc),
        )
        fe_p0, _ = queue.add_task(
            title="fe urgent",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            priority="P0",
            paths=self.paths,
            now=datetime(2026, 12, 4, 16, 1, tzinfo=timezone.utc),
        )
        admin_p1, _ = queue.add_task(
            title="admin normal",
            repo="demo-admin",
            spec_path=str(self.spec_b),
            priority="P1",
            paths=self.paths,
            now=datetime(2026, 12, 4, 16, 2, tzinfo=timezone.utc),
        )

        self.assertEqual(queue.next_task(paths=self.paths)["id"], fe_p0["id"])
        started = queue.start_task(fe_p0["id"], paths=self.paths)
        self.assertEqual(started["status"], "running")

        with self.assertRaises(queue.QueueConflictError):
            queue.start_task(fe_p2["id"], paths=self.paths)

        nxt = queue.next_task(paths=self.paths)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["id"], admin_p1["id"])
        self.assertIsNone(queue.next_task(repo="demo-frontend", paths=self.paths))

        done_item, upcoming, _ = queue.done_task(
            fe_p0["id"],
            note="PRE 实测通过",
            paths=self.paths,
            check_quota=False,
        )
        self.assertEqual(done_item["status"], "done")
        self.assertEqual(done_item["result"], "PRE 实测通过")
        self.assertIsNotNone(upcoming)
        self.assertEqual(upcoming["id"], admin_p1["id"])
        self.assertEqual(queue.next_task(repo="demo-frontend", paths=self.paths)["id"], fe_p2["id"])

    def test_fifo_preserves_order_across_seq_999_and_1000_same_second(self) -> None:
        base = {
            "repo": "demo-frontend",
            "serial_group": "demo-frontend",
            "domain": "",
            "priority": "P1",
            "auth_tier": "A",
            "spec_path": str(self.spec_a),
            "source": "",
            "status": "queued",
            "created_at": "2026-12-04T16:00:00Z",
            "updated_at": "2026-12-04T16:00:00Z",
            "note": "",
            "result": "",
        }
        rows = [
            {**base, "id": "Q-20261204-999", "title": "task-999"},
            {**base, "id": "Q-20261204-1000", "title": "task-1000"},
        ]
        self.paths.task_queue_file.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
        self.assertEqual(queue.next_task(paths=self.paths)["id"], "Q-20261204-999")
        listed = queue.list_tasks(paths=self.paths)
        self.assertEqual([it["id"] for it in listed], ["Q-20261204-999", "Q-20261204-1000"])

    def test_strict_state_transitions_reject_queued_or_blocked_to_done(self) -> None:
        t1, _ = queue.add_task(
            title="task 1",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            paths=self.paths,
            now=self.t0,
        )
        # queued -> done is forbidden
        with self.assertRaises(queue.QueueConflictError):
            queue.done_task(t1["id"], paths=self.paths, check_quota=False)
        self.assertEqual(queue.load_queue(self.paths)[0]["status"], "queued")

        # blocked -> done is forbidden
        queue.block_task(t1["id"], reason="等待后端", paths=self.paths)
        with self.assertRaises(queue.QueueConflictError):
            queue.done_task(t1["id"], paths=self.paths, check_quota=False)
        self.assertEqual(queue.load_queue(self.paths)[0]["status"], "blocked")

        # blocked -> running -> done succeeds
        queue.start_task(t1["id"], paths=self.paths)
        done_item, _, _ = queue.done_task(t1["id"], note="ok", paths=self.paths, check_quota=False)
        self.assertEqual(done_item["status"], "done")

        # done -> block/cancel/start all forbidden
        with self.assertRaises(queue.QueueConflictError):
            queue.block_task(t1["id"], reason="x", paths=self.paths)
        with self.assertRaises(queue.QueueConflictError):
            queue.cancel_task(t1["id"], reason="x", paths=self.paths)

    def test_done_quota_hints_cover_ready_tier_b_frozen_all_red_and_unavailable(self) -> None:
        tier_a = {"id": "Q-20261204-002", "auth_tier": "A"}
        tier_b = {"id": "Q-20261204-003", "auth_tier": "B"}

        h_ready_a = queue.format_done_quota_hint(tier_a, {"state": "ready", "label": "② 缺 Claude"})
        self.assertIn("可直接执行 agent-ops queue start Q-20261204-002", h_ready_a)

        h_ready_b = queue.format_done_quota_hint(tier_b, {"state": "ready", "label": "② 缺 Claude"})
        self.assertIn("B 档", h_ready_b)
        self.assertIn("Gate", h_ready_b)
        self.assertNotIn("可直接执行", h_ready_b)

        h_frozen = queue.format_done_quota_hint(tier_a, {"state": "coding_frozen", "label": "⑥ 仅剩 Codex"})
        self.assertIn("编码冻结", h_frozen)
        self.assertNotIn("可直接执行", h_frozen)

        h_red = queue.format_done_quota_hint(tier_a, {"state": "all_red", "label": "⑦ 全红"})
        self.assertIn("全红暂停", h_red)

        h_unavail = queue.format_done_quota_hint(tier_a, {"state": "unavailable", "label": "额度探测失败"})
        self.assertIn("agent-ops quota", h_unavail)

    def test_notify_strict_identity_fail_closed_and_concurrency_dedup(self) -> None:
        sent_calls: list[list[str]] = []

        def fake_orca_idle(args: list[str], _timeout: float) -> tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "AI Leader", "paused": False}]}})
            if args[:2] == ["orchestration", "worker-list"]:
                return 0, json.dumps({"ok": True, "result": {"workers": []}})
            if args[:2] == ["bot", "chats"]:
                return 0, json.dumps({"ok": True, "result": {"chats": [{"id": "c1", "closed": False, "busy": False}]}})
            if args[:2] == ["orchestration", "send"]:
                sent_calls.append(args)
                return 0, json.dumps({"ok": True})
            return 1, "unexpected"

        item1, n1 = queue.add_task(
            title="idle wake",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
        )
        self.assertTrue(n1["sent"])
        self.assertEqual(n1["target"], "bot:AI Leader")
        self.assertEqual(len(sent_calls), 1)
        # Minimal body: ID + queue next, no title/spec leakage
        body_arg = sent_calls[0][sent_calls[0].index("--body") + 1]
        self.assertIn(item1["id"], body_arg)
        self.assertIn("agent-ops queue next", body_arg)
        self.assertNotIn("spec-a.md", body_arg)

        # Second add --notify in same idle cycle is deduplicated
        _, n_dup = queue.add_task(
            title="second idle",
            repo="demo-admin",
            spec_path=str(self.spec_b),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
        )
        self.assertFalse(n_dup["sent"])
        self.assertIn("already_notified_in_idle_cycle", n_dup["reason"])
        self.assertEqual(len(sent_calls), 1)

        # Start & finish item1 clears idle cycle; interleave start during probe aborts stale send
        queue.start_task(item1["id"], paths=self.paths)
        queue.done_task(item1["id"], paths=self.paths, check_quota=False)

        item_race, n_race = queue.add_task(
            title="raced task",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
            pre_send_hook=lambda: queue.start_task("Q-20261204-002", paths=self.paths),
        )
        self.assertIsNotNone(item_race)
        self.assertFalse(n_race["sent"])
        self.assertIn("queue_busy", n_race["reason"])
        self.assertEqual(len(sent_calls), 1)
        queue.done_task("Q-20261204-002", paths=self.paths, check_quota=False)

        # Unrelated run first -> must NOT pick it; ended AI Leader run -> must NOT pick it
        def fake_unrelated_runs(args: list[str], _timeout: float) -> tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({"ok": True, "result": {"bots": []}})
            if args[:2] == ["orchestration", "run-list"]:
                return 0, json.dumps({
                    "ok": True,
                    "result": {
                        "runs": [
                            {"id": "run_other", "objective": "TASK-04 unrelated"},
                            {"id": "run_old_leader", "objective": "AI Leader", "state": "completed"},
                        ]
                    },
                })
            return 1, "err"

        _, n_unrel = queue.add_task(
            title="no valid leader",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_unrelated_runs,
        )
        self.assertFalse(n_unrel["sent"])
        self.assertEqual(n_unrel["reason"], "no_leader_target")

        # Ambiguous bots -> silent
        def fake_ambiguous_bots(args: list[str], _timeout: float) -> tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({
                    "ok": True,
                    "result": {"bots": [{"name": "AI Leader"}, {"name": "ai leader"}]},
                })
            return 1, "err"

        _, n_amb = queue.add_task(
            title="ambiguous",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_ambiguous_bots,
        )
        self.assertFalse(n_amb["sent"])
        self.assertEqual(n_amb["reason"], "ambiguous_leader_bot")

        # Malformed/failed worker probe -> fail closed, task still persisted without raising
        def fake_broken_probe(args: list[str], _timeout: float) -> tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "AI Leader", "paused": False}]}})
            if args[:2] == ["orchestration", "worker-list"]:
                return 0, "{not-json"
            return 1, "err"

        _, n_fail = queue.add_task(
            title="broken probe",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_broken_probe,
        )
        self.assertFalse(n_fail["sent"])
        self.assertEqual(n_fail["reason"], "worker_probe_unavailable")

    def test_multiprocess_concurrent_start_and_add_enforce_mutex(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        # 1. Concurrent add by 4 processes -> 4 unique IDs, all valid JSON lines
        add_barrier = ctx.Barrier(4)
        add_q = ctx.Queue()
        procs = [
            ctx.Process(
                target=_mp_add_worker,
                args=(str(self.ws), str(self.pkg), str(self.home), str(self.spec_a), i, add_barrier, add_q),
            )
            for i in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=15)
            self.assertEqual(p.exitcode, 0)

        results = [add_q.get(timeout=5) for _ in range(4)]
        self.assertTrue(all(r[0] == "ok" for r in results), results)
        ids = [r[1] for r in results]
        self.assertEqual(len(set(ids)), 4)
        loaded = queue.load_queue(self.paths)
        self.assertEqual(len(loaded), 4)

        # 2. Concurrent start on same serial_group -> exactly 1 succeeds, 1 conflict
        start_barrier = ctx.Barrier(2)
        start_q = ctx.Queue()
        p1 = ctx.Process(
            target=_mp_start_worker,
            args=(str(self.ws), str(self.pkg), str(self.home), ids[0], start_barrier, start_q),
        )
        p2 = ctx.Process(
            target=_mp_start_worker,
            args=(str(self.ws), str(self.pkg), str(self.home), ids[1], start_barrier, start_q),
        )
        p1.start()
        p2.start()
        p1.join(timeout=15)
        p2.join(timeout=15)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(p2.exitcode, 0)
        s_res = [start_q.get(timeout=5) for _ in range(2)]
        statuses = sorted(r[0] for r in s_res)
        self.assertEqual(statuses, ["conflict", "ok"], s_res)
        running_after = [it for it in queue.load_queue(self.paths) if it["status"] == "running"]
        self.assertEqual(len(running_after), 1)

    def test_cli_done_prints_next_runnable_task_and_quota_status(self) -> None:
        t1, _ = queue.add_task(
            title="任务一",
            repo="agent-ops",
            spec_path=str(self.spec_a),
            priority="P0",
            paths=self.paths,
            now=self.t0,
        )
        t2, _ = queue.add_task(
            title="任务二",
            repo="agent-ops",
            spec_path=str(self.spec_b),
            priority="P1",
            paths=self.paths,
            now=self.t0,
        )
        queue.start_task(t1["id"], paths=self.paths)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = queue.main(
                ["done", t1["id"], "--note", "验收通过"],
                paths=self.paths,
                quota_probe_fn=lambda _wp: {"state": "ready", "label": "② 缺 Claude [2-alive]", "coding_frozen": False, "all_red": False},
            )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn(t2["id"], out)
        self.assertIn("可用（非全红且未冻结", out)

        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(queue.main(["list", "--status", "bogus"], paths=self.paths), 1)
        self.assertIn("非法状态过滤", err.getvalue())

    def test_real_quota_routing_maps_all_red_and_coding_frozen_accurately(self) -> None:
        # Use real config/agent-routing.json and real quota.resolve_routing (only stub engine probes)
        real_cfg_paths = WorkspacePaths(self.ws, PACKAGE_ROOT, self.home)
        real_cfg_paths.routing_config.write_text(
            (PACKAGE_ROOT / "config" / "agent-routing.json").read_text(encoding="utf-8"), encoding="utf-8"
        )
        red = {"status": "RED", "remaining_percent": 0.0, "source": "stub"}
        yellow = {"status": "YELLOW", "remaining_percent": 12.0, "source": "stub"}
        green = {"status": "GREEN", "remaining_percent": 50.0, "source": "stub"}

        with (
            mock.patch("agent_ops.quota.load_local_cooldowns", return_value={}),
            mock.patch("agent_ops.quota.probe_antigravity", return_value=dict(red)),
            mock.patch("agent_ops.quota.probe_claude", return_value=dict(red)),
            mock.patch("agent_ops.quota.probe_codex", return_value=dict(red)),
        ):
            st_red = queue._probe_quota_status(real_cfg_paths)
        self.assertEqual(st_red["state"], "all_red")
        self.assertTrue(st_red["all_red"])

        with (
            mock.patch("agent_ops.quota.load_local_cooldowns", return_value={}),
            mock.patch("agent_ops.quota.probe_antigravity", return_value=dict(red)),
            mock.patch("agent_ops.quota.probe_claude", return_value=dict(red)),
            mock.patch("agent_ops.quota.probe_codex", return_value=dict(yellow)),
        ):
            st_frozen = queue._probe_quota_status(real_cfg_paths)
        self.assertEqual(st_frozen["state"], "coding_frozen")
        self.assertTrue(st_frozen["coding_frozen"])

        with (
            mock.patch("agent_ops.quota.load_local_cooldowns", return_value={}),
            mock.patch("agent_ops.quota.probe_antigravity", return_value=dict(green)),
            mock.patch("agent_ops.quota.probe_claude", return_value=dict(red)),
            mock.patch("agent_ops.quota.probe_codex", return_value=dict(green)),
        ):
            st_ok = queue._probe_quota_status(real_cfg_paths)
        self.assertEqual(st_ok["state"], "ready")
        self.assertFalse(st_ok["coding_frozen"])

    def test_invalid_utf8_queue_raises_corrupt_and_brief_stays_resilient(self) -> None:
        self.paths.task_queue_file.write_bytes(b"\xff\xfe\x00bad")
        with self.assertRaises(queue.QueueCorruptError):
            queue.load_queue(self.paths)
        text = brief.generate_brief(self.paths, include_live_quota=False)
        self.assertIn("队列文件损坏告警", text)
        self.assertIn("## 1. 三引擎额度与路由", text)

    def test_notify_pending_ttl_recovers_and_queued_cancel_preserves_sent_cycle(self) -> None:
        sent_calls: list[list[str]] = []

        def fake_orca_idle(args: list[str], _timeout: float) -> tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "AI Leader", "paused": False}]}})
            if args[:2] == ["orchestration", "worker-list"]:
                return 0, json.dumps({"ok": True, "result": {"workers": []}})
            if args[:2] == ["bot", "chats"]:
                return 0, json.dumps({"ok": True, "result": {"chats": [{"id": "c1", "closed": False}]}})
            if args[:2] == ["orchestration", "send"]:
                sent_calls.append(args)
                return 0, json.dumps({"ok": True})
            return 1, "err"

        # Stale crashed pending claim (> 30s old) must NOT permanently silence notifications
        self.paths.task_queue_notify_file.write_text(
            json.dumps({"token": "crashed", "state": "pending", "task_id": "Q-OLD", "claimed_epoch": self.t0.timestamp() - 120}),
            encoding="utf-8",
        )
        t1, n1 = queue.add_task(
            title="recover after crash",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
        )
        self.assertTrue(n1["sent"])
        self.assertEqual(len(sent_calls), 1)

        # Cancelling a queued (non-running) item must NOT clear the sent idle-cycle marker
        queue.cancel_task(t1["id"], reason="取消排队单", paths=self.paths)
        _, n2 = queue.add_task(
            title="still same idle cycle",
            repo="demo-frontend",
            spec_path=str(self.spec_b),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
        )
        self.assertFalse(n2["sent"])
        self.assertIn("already_notified_in_idle_cycle", n2["reason"])
        self.assertEqual(len(sent_calls), 1)

    def test_stop_point_validation_and_legacy_jsonl_compatibility(self) -> None:
        # Legacy record without stop_point must still load cleanly
        legacy = {
            "id": "Q-20261204-001",
            "title": "legacy task",
            "repo": "agent-ops",
            "serial_group": "agent-ops",
            "domain": "ops",
            "priority": "P1",
            "auth_tier": "A",
            "spec_path": str(self.spec_a),
            "source": "bot:技术小助手",
            "status": "queued",
            "created_at": "2026-12-04T16:00:00Z",
            "updated_at": "2026-12-04T16:00:00Z",
            "note": "",
            "result": "",
        }
        self.paths.task_queue_file.write_text(json.dumps(legacy, ensure_ascii=False) + "\n", encoding="utf-8")
        loaded = queue.load_queue(self.paths)
        self.assertEqual(len(loaded), 1)
        self.assertIsNone(loaded[0].get("stop_point"))

        # Valid stop_point via add_task and CLI (with and without --stop-point)
        t2, _ = queue.add_task(
            title="s1 task",
            repo="demo-frontend",
            spec_path=str(self.spec_b),
            stop_point="S1",
            paths=self.paths,
            now=self.t0,
        )
        self.assertEqual(t2["stop_point"], "S1")
        self.assertIn("| S1 |", queue.format_item_line(t2, self.paths))

        buf_cli = io.StringIO()
        with redirect_stdout(buf_cli):
            rc_cli = queue.main(
                ["add", "--title", "cli s2", "--repo", "agent-ops", "--spec", str(self.spec_a), "--stop-point", "S2", "--json"],
                paths=self.paths,
            )
        self.assertEqual(rc_cli, 0)
        cli_item = json.loads(buf_cli.getvalue())["item"]
        self.assertEqual(cli_item["stop_point"], "S2")

        buf_no_sp = io.StringIO()
        with redirect_stdout(buf_no_sp):
            rc_no_sp = queue.main(
                ["add", "--title", "cli default", "--repo", "agent-ops", "--spec", str(self.spec_b), "--json"],
                paths=self.paths,
            )
        self.assertEqual(rc_no_sp, 0)
        self.assertEqual(json.loads(buf_no_sp.getvalue())["item"]["stop_point"], "")

        # Invalid stop_point rejected on add_task
        with self.assertRaises(queue.QueueError):
            queue.add_task(
                title="bad sp",
                repo="demo-frontend",
                spec_path=str(self.spec_a),
                stop_point="S9",
                paths=self.paths,
                now=self.t0,
            )

        # Corrupt stop_point in JSONL raises QueueCorruptError
        bad = dict(legacy, id="Q-20261204-009", stop_point="S9")
        with self.paths.task_queue_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(bad, ensure_ascii=False) + "\n")
        with self.assertRaises(queue.QueueCorruptError):
            queue.load_queue(self.paths)

    def test_blocked_blocks_same_serial_group_without_blocking_other_repos(self) -> None:
        fe1, _ = queue.add_task(
            title="fe gate task",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            priority="P0",
            stop_point="S1",
            paths=self.paths,
            now=self.t0,
        )
        fe2, _ = queue.add_task(
            title="fe follow-up",
            repo="demo-frontend",
            spec_path=str(self.spec_a),
            priority="P0",
            paths=self.paths,
            now=self.t0,
        )
        admin1, _ = queue.add_task(
            title="admin independent task",
            repo="demo-admin",
            spec_path=str(self.spec_b),
            priority="P2",
            paths=self.paths,
            now=self.t0,
        )

        queue.start_task(fe1["id"], paths=self.paths)
        blocked_item, next_after_block = queue.block_task_with_next(
            fe1["id"], reason="等待确认 拍板", paths=self.paths
        )
        self.assertEqual(blocked_item["status"], "blocked")
        # Same-repo fe2 is skipped; other-repo admin1 is immediately runnable!
        self.assertIsNotNone(next_after_block)
        self.assertEqual(next_after_block["id"], admin1["id"])
        self.assertEqual(queue.next_task(paths=self.paths)["id"], admin1["id"])
        self.assertIsNone(queue.next_task(repo="demo-frontend", paths=self.paths))

        # Cannot start another queued task in the blocked serial_group
        with self.assertRaises(queue.QueueConflictError):
            queue.start_task(fe2["id"], paths=self.paths)

        # Can start independent repo while fe1 is blocked
        started_admin = queue.start_task(admin1["id"], paths=self.paths)
        self.assertEqual(started_admin["status"], "running")

        # Even if fe2 is also parked blocked, resuming fe1 itself must not deadlock
        queue.block_task(fe2["id"], reason="等依赖", paths=self.paths)
        resumed_fe1 = queue.start_task(fe1["id"], paths=self.paths)
        self.assertEqual(resumed_fe1["status"], "running")

    def test_cli_done_and_block_json_next_runnable_and_notify_source_tolerance(self) -> None:
        t1, _ = queue.add_task(
            title="主仓任务",
            repo="demo-backend",
            spec_path=str(self.spec_a),
            priority="P0",
            stop_point="S1",
            source="bot:技术小助手",
            paths=self.paths,
            now=self.t0,
        )
        t2, _ = queue.add_task(
            title="同仓排队任务",
            repo="demo-backend",
            spec_path=str(self.spec_a),
            priority="P0",
            source="bot:技术小助手",
            paths=self.paths,
            now=self.t0,
        )
        t3, _ = queue.add_task(
            title="异仓独立任务",
            repo="agent-ops",
            spec_path=str(self.spec_b),
            priority="P1",
            stop_point="S0",
            source="bot:技术小助手",
            paths=self.paths,
            now=self.t0,
        )
        queue.start_task(t1["id"], paths=self.paths)

        sent_calls: list[list[str]] = []

        def fake_orca_ok(args: list[str], _timeout: float) -> tuple[int, str]:
            sent_calls.append(args)
            return 0, "messageId=msg_ok"

        # 1. block --json --notify-source returns next_runnable=t3 (skipping same-repo t2) and sends receipt
        buf_blk = io.StringIO()
        with redirect_stdout(buf_blk):
            rc = queue.main(
                ["block", t1["id"], "--reason", "盲审停 Gate", "--notify-source", "--json"],
                paths=self.paths,
                orca_runner=fake_orca_ok,
            )
        self.assertEqual(rc, 0)
        blk_payload = json.loads(buf_blk.getvalue())
        self.assertEqual(blk_payload["item"]["status"], "blocked")
        self.assertEqual(blk_payload["next_runnable"]["id"], t3["id"])
        self.assertTrue(blk_payload["source_notify"]["sent"])
        self.assertEqual(blk_payload["source_notify"]["target"], "bot:技术小助手")
        self.assertEqual(len(sent_calls), 1)
        self.assertIn("--to", sent_calls[0])
        self.assertEqual(sent_calls[0][sent_calls[0].index("--to") + 1], "bot:技术小助手")

        # 2. Start t3 and finish with --notify-source when orca send FAILS -> must NOT rollback disk write or fail exit code!
        queue.start_task(t3["id"], paths=self.paths)

        def fake_orca_fail(_args: list[str], _timeout: float) -> tuple[int, str]:
            raise OSError("orca unreachable")

        buf_done = io.StringIO()
        with redirect_stdout(buf_done):
            rc = queue.main(
                ["done", t3["id"], "--note", "L1 验收通过", "--no-quota", "--notify-source", "--json"],
                paths=self.paths,
                orca_runner=fake_orca_fail,
            )
        self.assertEqual(rc, 0)
        done_payload = json.loads(buf_done.getvalue())
        self.assertEqual(done_payload["item"]["status"], "done")
        # t1 is still blocked, so t2 (same repo as t1) is still skipped -> next_runnable is None
        self.assertIsNone(done_payload["next_runnable"])
        self.assertFalse(done_payload["source_notify"]["sent"])
        self.assertIn("notify_error(OSError)", done_payload["source_notify"]["reason"])
        # Verify disk state persisted as done despite notification failure
        persisted_t3 = next(it for it in queue.load_queue(self.paths) if it["id"] == t3["id"])
        self.assertEqual(persisted_t3["status"], "done")
        self.assertEqual(persisted_t3["result"], "L1 验收通过")

        # 3. Non-bot source skips orca cleanly; self source (bot:AI Leader) skips cleanly
        self.assertEqual(
            queue.notify_task_source({"id": "Q-1", "source": "manual"}, event="done", orca_runner=fake_orca_fail)["reason"],
            "no_bot_source",
        )
        self.assertEqual(
            queue.notify_task_source({"id": "Q-1", "source": "bot:AI Leader"}, event="done", orca_runner=fake_orca_fail)["reason"],
            "self_source_skipped",
        )

        # 4. Whitespace after bot: prefix normalized, multi-line summary collapsed, rc != 0 sanitized, missing id never raises
        norm_calls: list[list[str]] = []

        def fake_orca_norm(args: list[str], _timeout: float) -> tuple[int, str]:
            norm_calls.append(args)
            return 0, "ok"

        res_norm = queue.notify_task_source(
            {"id": "Q-9", "repo": "agent-ops", "source": "bot: 技术小助手", "result": "第一行\n第二行  第三行"},
            event="done",
            orca_runner=fake_orca_norm,
        )
        self.assertTrue(res_norm["sent"])
        self.assertEqual(res_norm["target"], "bot:技术小助手")
        self.assertEqual(norm_calls[0][norm_calls[0].index("--to") + 1], "bot:技术小助手")
        self.assertEqual(norm_calls[0][norm_calls[0].index("--subject") + 1], "[Queue] Q-9 done")
        body_norm = norm_calls[0][norm_calls[0].index("--body") + 1]
        self.assertNotIn("\n", body_norm)
        self.assertIn("第一行 第二行 第三行", body_norm)

        res_rc = queue.notify_task_source(
            {"repo": "agent-ops", "source": "bot:技术小助手"},
            event="block",
            orca_runner=lambda _args, _t: (2, "err line1\nerr line2"),
        )
        self.assertFalse(res_rc["sent"])
        self.assertEqual(res_rc["reason"], "send_failed(err line1 err line2)")

        # 5. Non-JSON CLI: skip goes to stdout (not stderr warning), real send failure goes to stderr (exit 0)
        t_manual, _ = queue.add_task(title="manual", repo="agent-ops", spec_path=str(self.spec_a), paths=self.paths, now=self.t0)
        queue.start_task(t_manual["id"], paths=self.paths)
        out_skip, err_skip = io.StringIO(), io.StringIO()
        with redirect_stdout(out_skip), redirect_stderr(err_skip):
            rc_skip = queue.main(["done", t_manual["id"], "--no-quota", "--notify-source"], paths=self.paths, orca_runner=fake_orca_fail)
        self.assertEqual(rc_skip, 0)
        self.assertIn("派单方回执：跳过（no_bot_source）", out_skip.getvalue())
        self.assertEqual(err_skip.getvalue(), "")

        t_fail, _ = queue.add_task(title="fail notify", repo="agent-ops", spec_path=str(self.spec_b), source="bot:技术小助手", paths=self.paths, now=self.t0)
        queue.start_task(t_fail["id"], paths=self.paths)
        out_f, err_f = io.StringIO(), io.StringIO()
        with redirect_stdout(out_f), redirect_stderr(err_f):
            rc_f = queue.main(
                ["block", t_fail["id"], "--reason", "等审", "--notify-source"],
                paths=self.paths,
                orca_runner=lambda _a, _t: (1, "timeout"),
            )
        self.assertEqual(rc_f, 0)
        self.assertIn("派单方回执告警：发送失败（send_failed(timeout)）", err_f.getvalue())

    def test_blocked_group_add_notify_does_not_poison_idle_cycle_for_other_repos(self) -> None:
        sent_calls: list[list[str]] = []

        def fake_orca_idle(args: list[str], _timeout: float) -> tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "AI Leader", "paused": False}]}})
            if args[:2] == ["orchestration", "worker-list"]:
                return 0, json.dumps({"ok": True, "result": {"workers": []}})
            if args[:2] == ["bot", "chats"]:
                return 0, json.dumps({"ok": True, "result": {"chats": [{"id": "c1", "closed": False}]}})
            if args[:2] == ["orchestration", "send"]:
                sent_calls.append(args)
                return 0, json.dumps({"ok": True})
            return 1, "err"

        # Repo A task is running then blocked (custom serial_group shared across two repos)
        a1, _ = queue.add_task(
            title="shared group blocked",
            repo="repo-a1",
            serial_group="shared-group",
            spec_path=str(self.spec_a),
            paths=self.paths,
            now=self.t0,
        )
        queue.start_task(a1["id"], paths=self.paths)
        queue.block_task(a1["id"], reason="停 Gate", paths=self.paths)

        # Adding another task to the same blocked serial_group with --notify must NOT wake or poison dedup
        _, n_blocked = queue.add_task(
            title="same group queued",
            repo="repo-a2",
            serial_group="shared-group",
            spec_path=str(self.spec_a),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
        )
        self.assertFalse(n_blocked["sent"])
        self.assertEqual(n_blocked["reason"], "no_runnable_task")
        self.assertEqual(len(sent_calls), 0)

        # Later adding an independent repo task with --notify MUST wake Leader immediately
        b1, n_indep = queue.add_task(
            title="independent repo task",
            repo="repo-b",
            spec_path=str(self.spec_b),
            notify=True,
            paths=self.paths,
            now=self.t0,
            orca_runner=fake_orca_idle,
        )
        self.assertTrue(n_indep["sent"])
        self.assertEqual(len(sent_calls), 1)
        self.assertIn(b1["id"], sent_calls[0][sent_calls[0].index("--body") + 1])


if __name__ == "__main__":
    unittest.main()
