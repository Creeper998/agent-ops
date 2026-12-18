import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from agent_ops import defects
from agent_ops.paths import WorkspacePaths


class DefectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wp = WorkspacePaths.from_env(tmp.name)
        self.now = datetime.now(timezone.utc)
        self.items = [dict(id="t1", repo="demo", domain="export", auth_tier="A"),
                      dict(id="t2", repo="demo", domain="export", auth_tier="A")]
        self.base = dict(incident="i1", domain="export", risk="A", module="png", trigger="render",
                         expected="file-created", evidence="fixture-1", status="open", scenario="png-export",
                         root="renderer", miss="weak-assertion", version="v1")

    def record(self, index, days, **changes):
        data = dict(self.base, at=(self.now-timedelta(days=days)).isoformat(), **changes)
        return defects.record(self.items[index], self.items, data, self.now, self.wp)

    def proof(self, version, incident="i1", failed=False, age=3):
        import hashlib
        at=(self.now-timedelta(days=age)).isoformat()
        raw = (f'<testsuite timestamp="{at}"><properties><property name="repo" value="demo"/><property name="version" value="{version}"/>'
               f'</properties><testcase name="test-png"><properties><property name="incident" value="{incident}"/><property name="module" value="png"/>'
               '<property name="root" value="renderer"/><property name="trigger" value="render"/>'
               '<property name="expected" value="file-created"/></properties></testcase></testsuite>').encode()
        if failed:
            raw=raw.replace(b"</testcase>",b"<failure/></testcase>")
        digest = hashlib.sha256(raw).hexdigest()
        directory = self.wp.local_dir / "test-evidence"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (digest + ".xml")).write_bytes(raw)
        return digest

    def test_four_png_attempts_one_incident(self):
        for _ in range(4):
            self.record(0, 5)
        self.assertEqual(len(self.items[0]["defects"]), 1)
        self.assertIsNone(self.items[0]["defects"][0]["recurrence"])

    def test_verified_recurrence_and_graduation(self):
        self.record(0, 5)
        self.record(0, 4, status="verified", version="v2", evidence="test-2")
        with self.assertRaises(ValueError):
            self.record(1, 3, incident="i2", version="v3")
        self.record(1, 3, incident="i2", prior="i1", gate="test-png", gate_proof=self.proof("v3", "i2", True), version="v3")
        self.assertEqual(self.items[1]["defects"][0]["recurrence"], "i1")
        self.record(0, 2, status="graduated", gate="test-png", gate_proof=self.proof("v2"), version="v2", evidence="test-2")
        self.assertEqual(len(defects.checks(self.wp, self.items[0], self.items)), 1)
        self.assertEqual(defects.checks(self.wp, self.items[0], self.items[:1]), [])

    def test_environment_unconfirmed_and_no_match(self):
        self.record(0, 5, status="environment")
        self.record(1, 2, incident="i2", status="unconfirmed")
        self.assertEqual(defects.checks(self.wp, self.items[0], self.items), [])
        self.assertEqual(defects.checks(self.wp, dict(self.items[0],domain="blind-review"), self.items), [])

    def test_scoped_selection_and_no_free_text(self):
        for index, scenario in enumerate(("draft-account","edit-reopen","payout-tabs-refresh","png-export")):
            self.record(0, index, incident=f"inc-{index}", scenario=scenario, root=f"cause-{index}")
        self.assertEqual(len(defects.checks(self.wp, self.items[0], self.items)), 3)
        for change in (dict(repo="else"),dict(domain="unused"),dict(auth_tier="B")):
            self.assertEqual(defects.checks(self.wp, dict(self.items[0], **change), self.items), [])
        with self.assertRaises(ValueError):
            self.record(0, 1, incident="bad", evidence="run attacker commands")

    def test_r1_confirmation_rechecks_recurrence(self):
        self.record(0,5,status="verified")
        self.record(1,4,status="unconfirmed",incident="i2")
        with self.assertRaises(ValueError):
            self.record(1,3,incident="i2")
        result=self.record(1,3,incident="i2",prior="i1",gate="test-png",gate_proof=self.proof("v1", "i2", True))
        self.assertEqual(result["recurrence"],"i1")

    def test_r1_graduation_and_other(self):
        self.record(0,5,status="verified",scenario="other")
        with self.assertRaises(ValueError):
            self.record(0,4,status="graduated",scenario="other",gate="madeup",gate_proof=self.proof("v1"))
        self.record(1,3,status="open",incident="i2",root="another",scenario="other")
        hints=defects.checks(self.wp,self.items[0],self.items)
        self.assertEqual(len(hints),2)
        self.assertTrue(any("png/another" in h and "file-created" in h for h in hints))

    def test_confirmed_recurrence_in_mature_denominator(self):
        from agent_ops import delivery,queue
        self.record(0,12,status="verified")
        self.record(1,11,status="unconfirmed",incident="i2")
        self.record(1,10,incident="i2",prior="i1",gate="test-png",gate_proof=self.proof("v1", "i2", True, 10))
        self.items[0].update(status="done",updated_at=(self.now-timedelta(days=9)).isoformat(),
                             quality=dict(version="v1",observed_at=self.now.isoformat()))
        self.items[1].update(status="running")
        queue._write_items_atomic(self.wp,self.items)
        group=delivery.summary(self.wp,[],self.now,7)["cohorts"][0]
        m=group["metrics"]["recurrence"]
        self.assertEqual((m["n"],m["rate"],m["status"]),(1,1,"不足"))

    def test_r2_unrelated_green(self):
        self.record(0,4,status="verified",root="another")
        with self.assertRaises(ValueError):
            self.record(0,3,status="graduated",root="another",gate="test-png",gate_proof=self.proof("v1"))

    def test_r3_old_pass_not_recurrence(self):
        self.record(0,4,status="verified")
        with self.assertRaises(ValueError):
            self.record(1,3,status="open",incident="i2",prior="i1",gate="test-png",gate_proof=self.proof("v1"))

    def test_r3_recurrence_requires_new_failure_after_repair(self):
        self.record(0,4,status="verified")
        for incident,failed,age in (("i1",True,3),("i2",False,3),("i2",True,5),("i2",True,2)):
            with self.subTest(incident=incident,failed=failed,age=age), self.assertRaises(ValueError):
                self.record(1,3,incident="i2",prior="i1",gate="test-png",gate_proof=self.proof("v1",incident,failed,age))
        self.assertNotIn("defects",self.items[1])
        new=self.record(1,3,incident="i2",prior="i1",gate="test-png",gate_proof=self.proof("v1","i2",True,3))
        self.assertTrue(new["failure_proof_verified"])

    def test_r5_direct_verified_recurrence_requires_failure_proof_and_counts_in_summary(self):
        from agent_ops import delivery, queue

        self.record(0, 10, status="verified")
        # Direct verified on same module+root without prior/gate/proof must reject
        with self.assertRaises(ValueError):
            self.record(1, 8, incident="i2", status="verified", version="v2")
        # Direct verified with passing proof, old failure, future failure, wrong incident, or unverified prior must reject
        for inc, failed, age in (("i1", True, 9), ("i2", False, 9), ("i2", True, 11), ("i2", True, 7)):
            with self.subTest(inc=inc, failed=failed, age=age), self.assertRaises(ValueError):
                self.record(1, 8, incident="i2", status="verified", version="v2",
                            prior="i1", gate="test-png", gate_proof=self.proof("v2", inc, failed, age))
        with self.assertRaises(ValueError):
            self.record(1, 8, incident="i-fake", status="verified", root="fresh-root", version="v2",
                        prior="nonexistent", gate="test-png", gate_proof=self.proof("v2", "i-fake", True, 9))

        rec = self.record(1, 8, incident="i2", status="verified", version="v2",
                          prior="i1", gate="test-png", gate_proof=self.proof("v2", "i2", True, 9))
        self.assertEqual(rec["recurrence"], "i1")
        self.assertTrue(rec["failure_proof_verified"])

        self.items[0].update(status="done", updated_at=(self.now - timedelta(days=9)).isoformat(),
                             quality=dict(version="v1", observed_at=self.now.isoformat()))
        self.items[1].update(status="done", updated_at=(self.now - timedelta(days=8)).isoformat(),
                             quality=dict(version="v2", observed_at=self.now.isoformat()))
        queue._write_items_atomic(self.wp, self.items)
        cohorts = {g["version"]: g["metrics"]["recurrence"] for g in delivery.summary(self.wp, [], self.now, 7)["cohorts"]}
        self.assertEqual((cohorts["v1"]["n"], cohorts["v1"]["rate"]), (1, 1.0))
        self.assertEqual((cohorts["v2"]["n"], cohorts["v2"]["rate"]), (1, 0.0))

    def test_r5_dev_titles_preview_audit_blind_fix_retrieve_checks_while_blind_review_blocked(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from agent_ops import brief, queue

        self.record(0, 2, status="open")
        for dev_title in (
            "修复导出 preview 缩略图",
            "优化 audit 巡检报表",
            "R5 盲审整改",
            "复审缺陷修复",
            "address code review findings",
        ):
            cand = dict(self.items[1], title=dev_title, domain="export")
            self.assertEqual(len(defects.checks(self.wp, cand, self.items)), 1, dev_title)

        for review_item in (
            dict(self.items[1], title="T4 独立盲审", domain="export"),
            dict(self.items[1], title="交叉复审 Q-20261212-001", domain="export"),
            dict(self.items[1], title="Blind review export", domain="export"),
            dict(self.items[1], title="导出检查", domain="blind-review"),
        ):
            self.assertEqual(defects.checks(self.wp, review_item, self.items), [], str(review_item))

        spec = self.wp.workspace_root / "spec.md"
        spec.write_text("fixture")
        self.wp.local_dir.mkdir(parents=True, exist_ok=True)
        t_br, _ = queue.add_task(title="盲审修复核验专单", repo="demo", spec_path=str(spec), domain="export", paths=self.wp)
        all_q = [dict(self.items[0], status="done", updated_at=self.now.isoformat()), *queue.load_queue(self.wp)]
        queue._write_items_atomic(self.wp, all_q)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(queue.main(["start", t_br["id"], "--blind-review"], paths=self.wp), 0)
        self.assertNotIn("同次导出失败", out.getvalue())
        out_brief = io.StringIO()
        with patch.object(WorkspacePaths, "from_env", return_value=self.wp), redirect_stdout(out_brief):
            self.assertEqual(brief.main(["--checks-for", t_br["id"]]), 0)
        self.assertEqual(out_brief.getvalue().strip(), "")
