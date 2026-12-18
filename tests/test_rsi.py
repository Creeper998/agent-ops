"""Unit tests for Bounded RSI telemetry, 14-day weekly rollup, and doc/code isolation."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops.paths import WorkspacePaths  # noqa: E402
from agent_ops import audit, rsi  # noqa: E402
from agent_ops.rsi import metrics as rsi_metrics  # noqa: E402


class RsiTelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ws = root / "workspace"
        self.pkg = root / "pkg"
        self.home = root / "home"
        (self.ws / ".local").mkdir(parents=True)
        (self.ws / "config").mkdir(parents=True)
        (self.home / ".codex" / "sessions").mkdir(parents=True)
        self.paths = WorkspacePaths(self.ws, self.pkg, self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cron_percent_rule(self) -> None:
        tag = "cron-unescaped-percent"
        self.assertEqual(rsi.TAG_ACTIONS[tag][0], "L1")
        self.assertEqual(rsi.TAG_SECTION_MAP[tag], ("## [ops-workflow]", "## [ops-workflow] 运维自动化与流程收口"))
        self.assertIn(tag, rsi.OPS_PRIORITY_TAGS)

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rsi.main(["record", "--kind", "ops", "--repo", "workspace",
                                       "--task", "cron 巡检", "--tags", tag], self.paths), 0)
            self.assertEqual(rsi.main(["analyze"], self.paths), 0)
            self.assertEqual(rsi.main(["apply-l1", "--apply"], self.paths), 0)
        proposals = json.loads(self.paths.proposals_json_file.read_text())["proposals"]
        self.assertEqual([(p["tag"], p["level"], p["hits"]) for p in proposals], [(tag, "L1", 1)])
        checklist = self.paths.checklist_file.read_text()
        section = checklist.split(rsi.OPS_SECTION[1], 1)[1].split("\n## ", 1)[0]
        self.assertIn(tag, section)
        self.assertIn("date -u -Iseconds", section)

    def test_claude_quota_blindspot_rule(self) -> None:
        tag = "claude-quota-blindspot"
        self.assertEqual(rsi.TAG_ACTIONS[tag][0], "L1")
        self.assertEqual(rsi.TAG_SECTION_MAP[tag], ("## [ops-workflow]", "## [ops-workflow] 运维自动化与流程收口"))
        self.assertIn(tag, rsi.OPS_PRIORITY_TAGS)

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                rsi.main(
                    ["record", "--kind", "ops", "--repo", "agent-ops", "--task", "Claude额度盲区治理", "--tags", tag],
                    self.paths,
                ),
                0,
            )
            self.assertEqual(rsi.main(["analyze"], self.paths), 0)
            self.assertEqual(rsi.main(["apply-l1", "--apply"], self.paths), 0)

        proposals = json.loads(self.paths.proposals_json_file.read_text())["proposals"]
        self.assertEqual([(p["tag"], p["level"], p["hits"]) for p in proposals], [(tag, "L1", 1)])
        checklist = self.paths.checklist_file.read_text()
        section = checklist.split(rsi.OPS_SECTION[1], 1)[1].split("\n## ", 1)[0]
        self.assertIn(tag, section)
        self.assertIn("record-claude", section)

    def test_pr_prepush_and_db_migrate_rules(self) -> None:
        tags = ("pr-stale-base-no-ci-verify", "db-migrate-gate")
        for tag in tags:
            self.assertEqual(rsi.TAG_ACTIONS[tag][0], "L1")
            self.assertEqual(rsi.TAG_SECTION_MAP[tag], rsi.RELEASE_SECTION)
            self.assertIn(tag, rsi.OPS_PRIORITY_TAGS)

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                rsi.main(
                    ["record", "--kind", "ops", "--repo", "demo-api",
                     "--task", "pr-1212-base-check", "--tags", ",".join(tags)],
                    self.paths,
                ),
                0,
            )
            self.assertEqual(rsi.main(["analyze"], self.paths), 0)
            self.assertEqual(rsi.main(["apply-l1", "--apply"], self.paths), 0)
        checklist = self.paths.checklist_file.read_text(encoding="utf-8")
        section = checklist.split(rsi.RELEASE_SECTION[1], 1)[1].split("\n## ", 1)[0]
        self.assertIn("pr-stale-base-no-ci-verify", section)
        self.assertIn("db-migrate-gate", section)
        self.assertIn("gh pr view --json mergeable,statusCheckRollup", section)
        self.assertIn("migrate up", section)

    def test_parse_codex_session_tokens_and_cache_hit(self) -> None:
        sess = self.home / ".codex" / "sessions" / "sample.jsonl"
        lines = [
            json.dumps({
                "timestamp": "2026-12-04T01:00:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 100, "reasoning_output_tokens": 20}},
                    "rate_limits": {"primary": {"used_percent": 10.0}},
                },
            }),
            json.dumps({
                "timestamp": "2026-12-04T01:15:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": {"input_tokens": 10000, "cached_input_tokens": 9800, "output_tokens": 500, "reasoning_output_tokens": 80}},
                    "rate_limits": {"primary": {"used_percent": 11.5}},
                },
            }),
        ]
        sess.write_text("\n".join(lines) + "\n", encoding="utf-8")
        stats = rsi.parse_codex_session("sample.jsonl", self.paths)
        self.assertEqual(stats["codex_input_tokens"], 10000)
        self.assertEqual(stats["codex_cached_tokens"], 9800)
        self.assertEqual(stats["codex_uncached_tokens"], 200)
        self.assertEqual(stats["codex_cache_hit_pct"], 98.0)
        self.assertEqual(stats["codex_quota_delta_pct"], 1.5)
        self.assertEqual(stats["coder_duration_min"], 15.0)

    def test_prune_metrics_rolls_older_than_14d_into_iso_weekly_archive(self) -> None:
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        rows = [
            {"ts": "2026-11-10T05:00:00Z", "task": "old-1", "repo": "demo-frontend", "ci_first_pass": True, "blind_high": 1, "codex_quota_delta_pct": 1.0, "agy_quota_delta_pct": 0.5},
            {"ts": "2026-11-12T05:00:00Z", "task": "old-2", "repo": "demo-frontend", "ci_first_pass": False, "blind_med": 2, "codex_quota_delta_pct": 1.5, "agy_quota_delta_pct": 0.5},
            {"ts": "2026-12-03T05:00:00Z", "task": "fresh-1", "repo": "demo-frontend", "ci_first_pass": True, "blind_low": 1, "codex_quota_delta_pct": 1.0, "agy_quota_delta_pct": 0.5},
        ]
        self.paths.metrics_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        kept, archived = rsi.prune_metrics(self.paths, now=now)
        self.assertEqual((kept, archived), (1, 2))
        archive_lines = [json.loads(ln) for ln in self.paths.weekly_archive_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(archive_lines), 1)
        self.assertEqual(archive_lines[0]["week"], "2026-W46")
        self.assertEqual(archive_lines[0]["runs"], 2)
        self.assertEqual(archive_lines[0]["ci_first_pass"], 1)
        self.assertIsNone(archive_lines[0]["blind_defects"])
        self.assertEqual(archive_lines[0]["blind_defects_known_runs"], 0)

    def test_ops_signals_and_recurrence_are_isolated(self):
        now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        parser = rsi.build_parser()
        def record(*extra):
            args = parser.parse_args(["record", "--task", "ops gap", "--repo", "workspace", "--kind", "ops",
                                      "--ts", "2026-12-04T09:00:00Z", *extra])
            return rsi.record_metric(args, self.paths)

        self.assertIsNone(record("--tags", " , ", "--note", " ", "--force"))
        self.assertIsNotNone(record("--note", "核查记录"))
        entry = record("--tags", "custom,custom,stale-worktree-leak,cron-or-doc-drift,rule-boundary-friction",
                       "--blind-high", "500", "--ci-first-pass", "false", "--duration-min", "1000",
                       "--codex-quota-delta-pct", "99")
        rows = [dict(entry, kind="code", repo="frontend", tags=["custom"], blind_high=1,
                     ci_first_pass=True, duration_min=4, codex_quota_delta_pct=1, codex_input_tokens=100,
                     codex_cached_tokens=90),
                dict(entry, tags=["old"], ts="2026-11-25T00:00:00Z"),
                dict(entry, tags=["future"], ts="2026-12-05T00:00:00Z"),
                dict(entry, ts="2026-12-04T08:00:00Z", tags=[], codex_input_tokens=50000)]
        with self.paths.metrics_file.open("a") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
        self.assertFalse(rsi.evaluate_record_reflex(entry, self.paths, now))
        report = rsi.analyze_metrics(paths=self.paths, now=now)
        props = json.loads(self.paths.proposals_json_file.read_text())["proposals"]
        self.assertEqual({p["tag"] for p in props}, {"stale-worktree-leak", "cron-or-doc-drift", "rule-boundary-friction"})
        for snippet in ["流程与运维记录：3 条", "`1` 轮工程交付", "通过率：`1/1`", "高 `1` / 中 `未知`",
                        "耗时：`4.0`", "`~1.0%`", "`90.0%`", "总输入 `100`"]:
            self.assertIn(snippet, report)
        record("--tags", "custom")
        self.assertIn("[L1-NOW]", rsi.evaluate_record_reflex(entry, self.paths, now)[0])
        rsi.analyze_metrics(paths=self.paths, now=now)
        custom = [p for p in json.loads(self.paths.proposals_json_file.read_text())["proposals"] if p["tag"] == "custom"]
        self.assertEqual([p["hits"] for p in custom], [2])

    def test_normalized_tags_at_record_analysis_and_reflex(self):
        now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        args = rsi.build_parser().parse_args(["record", "--kind", "ops", "--repo", "workspace",
            "--task", "巡检", "--tags", " Rule-Boundary-Friction, AB.C,ab.c,中 ",
            "--ts", "2026-12-04T09:00:00"])
        entry = rsi.record_metric(args, self.paths)
        self.assertEqual(entry["tags"], ["rule-boundary-friction", "ab.c", "中"])
        for kind in ("code", "code", "ops"):
            legacy = dict(entry, kind=kind, repo="frontend", ci_first_pass=False,
                          tags=["Rule-Boundary-Friction\n", "AB.C", "ab.c"])
            with self.paths.metrics_file.open("a") as stream:
                stream.write(json.dumps(legacy) + "\n")
        self.assertIn("ab.c", rsi.evaluate_record_reflex(entry, self.paths, now)[0])
        report = rsi.analyze_metrics(paths=self.paths, now=now)
        props = json.loads(self.paths.proposals_json_file.read_text())["proposals"]
        self.assertEqual([(p["tag"], p["level"], p["hits"]) for p in props],
                         [("rule-boundary-friction", "L2", 4), ("ab.c", "L1", 4)])
        self.assertEqual(report.count("**[L2] `rule-boundary-friction`"), 1)

    def test_mixed_case_l2_and_arbitrary_tags_in_json_and_markdown(self):
        tags = ["X", "中", "a.b", "a.bc", "CrOn-Or-Doc-Drift", "Rule-Boundary-Friction"]
        for source in ["markdown", "json"]:
            with self.subTest(source=source):
                self.paths.checklist_file.unlink(missing_ok=True)
                if source == "markdown":
                    self.paths.proposals_file.write_text("".join(
                        f"- **[L1] `{tag}`**：规则 {i}。\n" for i, tag in enumerate(tags)))
                else:
                    self.paths.proposals_file.unlink()
                    props = [dict(tag=tag, topic=f"第 {i} 条", body=f"规则 {i}。", level="L1")
                             for i, tag in enumerate(tags)]
                    self.paths.proposals_json_file.write_text(json.dumps({"proposals": props}))
                first = rsi.apply_l1_proposals(paths=self.paths, apply=True)
                self.assertEqual((len(first.applied), len(first.skipped_l2)), (5, 1))
                original = self.paths.checklist_file.read_text()
                self.assertIn("## [ops-workflow]", original)
                self.assertNotIn("rule-boundary-friction", original.lower())
                second = rsi.apply_l1_proposals(paths=self.paths, apply=True)
                self.assertEqual((len(second.applied), len(second.skipped_duplicate), len(second.skipped_l2)), (0, 5, 1))
                self.assertEqual(self.paths.checklist_file.read_text(), original)

    def test_unmatched_tag_falls_back_to_legacy_checklist_title_and_body(self):
        self.paths.checklist_file.write_text("- [ ] **原有标题**：短正文。\n")
        self.paths.proposals_json_file.write_text(json.dumps({"proposals": [
            {"tag": "X", "topic": "原有标题", "body": "短正文。", "level": "L1"}]}))
        result = rsi.apply_l1_proposals(paths=self.paths, apply=True)
        self.assertEqual(result.skipped_duplicate, ["原有标题"])
        self.assertEqual(result.applied, [])

    def test_naive_code_timestamp_is_utc_in_analyze_and_audit(self):
        now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        args = rsi.build_parser().parse_args(["record", "--task", "delivery", "--repo", "frontend",
                                              "--ci-first-pass", "true", "--ts", "2026-12-04T09:00:00"])
        rsi.record_metric(args, self.paths)
        for report in [rsi.analyze_metrics(paths=self.paths, now=now),
                       audit.generate_audit_report(paths=self.paths, now=now, include_ci=False,
                                                  include_quota=False, write_report=False)]:
            self.assertIn("通过率：`1/1`", report)

    def test_doc_tasks_do_not_pollute_engineering_ci_or_defect_tags(self) -> None:
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        rows = [
            {"ts": "2026-12-04T01:00:00Z", "task": "fe-fix", "repo": "demo-frontend", "kind": "code", "duration_min": 20.0, "ci_first_pass": False, "blind_high": 2, "codex_quota_delta_pct": 2.0, "agy_quota_delta_pct": 0.5, "tags": ["rgl-layout-edge"]},
            {"ts": "2026-12-04T02:00:00Z", "task": "prd-1", "repo": "project", "kind": "doc", "duration_min": 20.0, "ci_first_pass": True, "blind_high": 0, "codex_quota_delta_pct": 0.0, "agy_quota_delta_pct": 0.5, "tags": ["design"]},
            {"ts": "2026-12-04T03:00:00Z", "task": "prd-2", "repo": "project", "kind": "doc", "duration_min": 20.0, "ci_first_pass": True, "blind_high": 0, "codex_quota_delta_pct": 0.0, "agy_quota_delta_pct": 0.5, "tags": ["design"]},
            {"ts": "2026-12-04T04:00:00Z", "task": "prd-3", "repo": "workspace", "duration_min": 20.0, "ci_first_pass": True, "blind_high": 0, "codex_quota_delta_pct": 0.0, "agy_quota_delta_pct": 0.5, "tags": ["design"]},
        ]
        self.paths.metrics_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        report = rsi.analyze_metrics(days=7, min_repeat=2, paths=self.paths, now=now)
        self.assertIn("`1` 轮工程交付（总记录 `4` 条，含 `3` 条非工程记录）", report)
        self.assertIn("CI 首轮一次通过率：`0/1`（`0%`）", report)
        self.assertNotIn("`design`", report)

    def test_record_hard_gate_blocks_non_engineering_noise(self) -> None:
        parser = rsi.build_parser()
        # Non-code repo blocked without --force
        a1 = parser.parse_args(["record", "--task", "doc-edit", "--repo", "project", "--tags", "design"])
        self.assertIsNone(rsi.record_metric(a1, self.paths))
        # Code repo with zero engineering signals blocked without --force
        a2 = parser.parse_args(["record", "--task", "chat-only", "--repo", "demo-frontend"])
        self.assertIsNone(rsi.record_metric(a2, self.paths))
        self.assertFalse(self.paths.metrics_file.exists())
        # Real engineering delivery with ci-first-pass recorded cleanly
        a3 = parser.parse_args(["record", "--task", "real-fix", "--repo", "demo-frontend", "--ci-first-pass", "true"])
        rec = rsi.record_metric(a3, self.paths)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["task"], "real-fix")
        self.assertTrue(self.paths.metrics_file.exists())

    def test_hit_checklist_refreshes_date_and_increments_hits(self) -> None:
        self.paths.checklist_file.write_text(
            "# Checklist\n"
            "- [ ] `[last:2026-11-20 | hits:2]` **RGL 布局**：检查跨断点\n"
            "- [ ] `[last:2026-11-20 | hits:1]` **Popper 层级**：检查 z-index\n",
            encoding="utf-8",
        )
        matched = rsi.hit_checklist_items("rgl", paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(matched), 1)
        self.assertIn("[last:2026-12-04 | hits:3]", matched[0])
        updated_text = self.paths.checklist_file.read_text(encoding="utf-8")
        self.assertIn("[last:2026-12-04 | hits:3]", updated_text)
        self.assertIn("[last:2026-11-20 | hits:1]", updated_text)
        # No match leaves file untouched
        self.assertEqual(rsi.hit_checklist_items("nonexistent-xyz", paths=self.paths), [])

    def test_auto_sessions_and_instant_reflex_triggers(self) -> None:
        s1 = self.home / ".codex" / "sessions" / "a.jsonl"
        s2 = self.home / ".codex" / "sessions" / "b.jsonl"
        s1.write_text(
            "\n".join([
                json.dumps({"timestamp": "2026-12-04T13:00:00Z", "type": "session_meta", "payload": {"cwd": "/work/fe-gov-01"}}),
                json.dumps({"timestamp": "2026-12-04T13:01:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 50, "reasoning_output_tokens": 10}}, "rate_limits": {"primary": {"used_percent": 40.0}}}}),
                json.dumps({"timestamp": "2026-12-04T13:10:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5000, "cached_input_tokens": 4800, "output_tokens": 200, "reasoning_output_tokens": 40}}, "rate_limits": {"primary": {"used_percent": 42.5}}}}),
            ]) + "\n",
            encoding="utf-8",
        )
        s2.write_text(
            "\n".join([
                json.dumps({"timestamp": "2026-12-04T13:15:00Z", "type": "session_meta", "payload": {"cwd": "/work/other-task"}}),
                json.dumps({"timestamp": "2026-12-04T13:20:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 99999, "cached_input_tokens": 100, "output_tokens": 500, "reasoning_output_tokens": 10}}, "rate_limits": {"primary": {"used_percent": 50.0}}}}),
            ]) + "\n",
            encoding="utf-8",
        )
        agg = rsi.collect_recent_codex_sessions(since_min=120, cwd_filter="fe-gov-", paths=self.paths)
        self.assertEqual(agg["codex_sessions_matched"], 1)
        self.assertEqual(agg["codex_input_tokens"], 5000)
        self.assertEqual(agg["codex_quota_delta_pct"], 2.5)
        self.assertEqual(agg["codex_cache_hit_pct"], 96.0)

        # Clean low-cost entry -> 0 triggers
        clean_trigs = rsi.evaluate_record_reflex(
            {"blind_high": 0, "ci_first_pass": True, "codex_quota_delta_pct": 1.0, "duration_min": 12.0, "codex_input_tokens": 5000, "codex_cache_hit_pct": 96.0, "tags": []},
            paths=self.paths,
        )
        self.assertEqual(clean_trigs, [])

        # High-severity bug + >4% quota -> instant [L1-NOW] triggers
        hot_trigs = rsi.evaluate_record_reflex(
            {"blind_high": 1, "ci_first_pass": False, "codex_quota_delta_pct": 6.0, "duration_min": 49.5, "codex_input_tokens": 5000, "codex_cache_hit_pct": 80.0, "tags": ["api-retry-after-cap"]},
            paths=self.paths,
        )
        self.assertEqual(len(hot_trigs), 4)
        self.assertTrue(all(t.startswith("[L1-NOW]") for t in hot_trigs))

    def test_apply_l1_promotes_dedups_skips_l2_and_respects_budget(self) -> None:
        self.paths.checklist_file.write_text(
            "# 工程高频坑检查清单\n\n"
            "## [frontend-layout] 布局\n"
            "- [ ] `[last:2026-12-04 | hits:3]` **部分隐藏模块合并与优先级压紧（`rgl-layout-edge`）**：已落盘。\n\n"
            "## [release-ci] 推前与发布门禁\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **推送挂 schedule**：发完即挂。\n",
            encoding="utf-8",
        )
        self.paths.proposals_file.write_text(
            "# Proposals\n\n"
            "- **[L1] `rgl-layout-edge`（3 次）**：重复的 RGL 检查。（可自动沉淀进 L1 清单/脚本）\n"
            "- **[L1] `fetch-ast-bypass`（2 次）**：AST 静态门禁需同步覆盖 globalThis/window 访问。（可自动沉淀进 L1 清单/脚本）\n"
            "- **[L1] 单轮额度超阈值（>5%）**：任务 x 偏高。（可自动优化）\n"
            "- **[L2] `Agent-photo/` 积压 671 张**：建议清理旧截图。（需人工确认）\n",
            encoding="utf-8",
        )

        # Dry-run previews without modifying checklist
        dry = rsi.apply_l1_proposals(apply=False, paths=self.paths, date_str="2026-12-04")
        self.assertTrue(dry.dry_run)
        self.assertEqual(len(dry.applied), 1)
        self.assertEqual(len(dry.skipped_duplicate), 1)
        self.assertEqual(len(dry.skipped_non_checklist), 1)
        self.assertEqual(len(dry.skipped_l2), 1)
        self.assertNotIn("fetch-ast-bypass", self.paths.checklist_file.read_text(encoding="utf-8"))

        # Apply writes the net-new L1 item and never touches L2
        applied = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertFalse(applied.dry_run)
        self.assertEqual(len(applied.applied), 1)
        text = self.paths.checklist_file.read_text(encoding="utf-8")
        self.assertIn("fetch-ast-bypass", text)
        self.assertNotIn("Agent-photo", text)

        # Re-run is idempotent (dedups everything)
        rerun = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(rerun.applied), 0)
        self.assertEqual(len(rerun.skipped_duplicate), 2)

    def test_apply_l1_enforces_30_item_including_checked_and_6144_byte_boundary(self) -> None:
        # 1) 29 unchecked + 1 checked = 30 items -> 31st item rejected and file bytes untouched
        lines = ["# Checklist", "", "## [general-l1] 通用工程防坑"]
        for i in range(29):
            lines.append(f"- [ ] `[last:2026-12-04 | hits:1]` **已有项{i:02d}**：规则 {i:02d}。")
        lines.append("- [x] `[last:2026-12-04 | hits:1]` **已勾选项**：计入 30 条上限。")
        self.paths.checklist_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        before_30 = self.paths.checklist_file.read_bytes()
        self.paths.proposals_file.write_text(
            "- **[L1] `new-rule-overflow`（2 次）**：新增检查规则。\n",
            encoding="utf-8",
        )
        res = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res.applied), 0)
        self.assertEqual(len(res.skipped_budget), 1)
        self.assertEqual(res.item_count_after, 30)
        self.assertEqual(self.paths.checklist_file.read_bytes(), before_30)

        # 2) Independent UTF-8 byte boundary (6144 allowed vs 6145 rejected, with Chinese bytes)
        new_prop_line = "- [ ] `[last:2026-12-04 | hits:2]` **字节边界（`byte-cap-rule`）**：中文规则。"
        line_bytes = len((new_prop_line + "\n").encode("utf-8"))
        header = "# Checklist\n\n## [general-l1] 通用工程防坑\n"
        pad_prefix = "- [ ] `[last:2026-12-04 | hits:1]` **填充**："
        pad_len_exact = 6144 - len(header.encode("utf-8")) - len((pad_prefix + "\n").encode("utf-8")) - line_bytes
        exact_text = header + pad_prefix + ("a" * pad_len_exact) + "\n"
        self.paths.checklist_file.write_text(exact_text, encoding="utf-8")
        self.paths.proposals_file.write_text(
            "- **[L1] 字节边界（`byte-cap-rule`，2 次）**：中文规则。\n",
            encoding="utf-8",
        )
        # 6144 + 1 = 6145 -> MUST be rejected and bytes unchanged
        over_text = header + pad_prefix + ("a" * (pad_len_exact + 1)) + "\n"
        self.paths.checklist_file.write_text(over_text, encoding="utf-8")
        before_over = self.paths.checklist_file.read_bytes()
        res_over = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res_over.applied), 0)
        self.assertEqual(len(res_over.skipped_budget), 1)
        self.assertEqual(self.paths.checklist_file.read_bytes(), before_over)

        # Exactly 6144 -> MUST succeed
        self.paths.checklist_file.write_text(exact_text, encoding="utf-8")
        res_exact = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res_exact.applied), 1)
        self.assertEqual(res_exact.bytes_after, 6144)

    def test_apply_l1_blocks_l2_overrides_real_health_l2_and_injection(self) -> None:
        self.paths.checklist_file.write_text("# Checklist\n", encoding="utf-8")
        # Include real health.py L2 format, mislabeled L2 tag, approval text in body, standalone [L2] in body, and fake proposal outside section
        self.paths.proposals_file.write_text(
            "# Bounded RSI 质量与消耗自进化简报（近 7 天）\n\n"
            "- **[L1] `injected-outside`（9 次）**：不应被报告正文注入。\n\n"
            "## 自动提炼改进提案（质量 + 成本 + 体积三维度）\n\n"
            "- **[L1] `rule-boundary-friction`（3 次）**：误标为 L1 的红区标签。\n"
            "- **[L1] `custom-gate`（2 次）**：调整放权规则（需人工确认）。\n"
            "- **[L1] 伪装条目**：[L2] 等待人工审批的敏感变更。\n"
            "- **[L2] 规则文档残留 `1` 处已退役/过时条目**（AGENTS.md）：建议清理。（需人工确认）\n",
            encoding="utf-8",
        )
        res = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(res.applied, [])
        self.assertEqual(len(res.skipped_l2), 4)
        self.assertNotIn("injected-outside", self.paths.checklist_file.read_text(encoding="utf-8"))
        self.assertNotIn("rule-boundary-friction", self.paths.checklist_file.read_text(encoding="utf-8"))
        self.assertNotIn("伪装条目", self.paths.checklist_file.read_text(encoding="utf-8"))

    def test_apply_l1_exact_dedup_and_stale_window_reset_and_date_validation_and_mode(self) -> None:
        # 1) Exact tag dedup (foo != foobar), distinct tsc rules, short Chinese title dedup
        self.paths.checklist_file.write_text(
            "# Checklist\n\n## [release-ci] 推前与发布门禁\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **既有（`foobar-tag`）**：推前跑 tsc。\n",
            encoding="utf-8",
        )
        self.paths.checklist_file.chmod(0o644)
        self.paths.proposals_file.write_text(
            "- **[L1] `foo`（2 次）**：另一条规则。\n"
            "- **[L1] 另一项 tsc 检查**：构建前核对 tsc strict 配置。\n"
            "- **[L1] 短标题**：短规则正文。\n",
            encoding="utf-8",
        )
        res = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res.applied), 3)
        self.assertEqual(self.paths.checklist_file.stat().st_mode & 0o777, 0o644)

        # Re-run deduplicates short Chinese title too
        res2 = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res2.applied), 0)
        self.assertEqual(len(res2.skipped_duplicate), 3)

        # 2) Empty analysis window overwrites stale proposals
        now_w1 = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        rows = [
            {"ts": "2026-12-03T01:00:00Z", "task": "t1\n- **[L1] `fake`**：bad", "repo": "demo-frontend", "kind": "code", "ci_first_pass": False, "blind_high": 1, "tags": ["wallet-async-hydrate"]},
            {"ts": "2026-12-03T02:00:00Z", "task": "t2", "repo": "demo-frontend", "kind": "code", "ci_first_pass": False, "blind_high": 1, "tags": ["wallet-async-hydrate"]},
        ]
        self.paths.metrics_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        rsi.analyze_metrics(days=7, min_repeat=2, paths=self.paths, now=now_w1)
        self.assertTrue(self.paths.proposals_json_file.exists())

        # Week later: window has 0 records -> stale proposals cleared!
        now_w2 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        rsi.analyze_metrics(days=7, min_repeat=2, paths=self.paths, now=now_w2)
        res_empty = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-20")
        self.assertEqual(res_empty.applied, [])
        self.assertNotIn("wallet-async-hydrate", self.paths.checklist_file.read_text(encoding="utf-8"))

        # 3) Invalid date formats (including explicit empty string) rejected strictly
        for bad_date in ("", "2026-02-30", "2026-12-04\n- [ ] bad", "not-a-date"):
            with self.assertRaises(ValueError):
                rsi.apply_l1_proposals(apply=False, paths=self.paths, date_str=bad_date)
            with self.assertRaises(ValueError):
                rsi.hit_checklist_items("foo", paths=self.paths, date_str=bad_date)

    def test_dedup_preserves_semantic_parens_and_hit_enforces_6kib_and_shared_lock(self) -> None:
        # 1) 检查（登录前） vs 检查（登录后） with different bodies must NOT collide
        self.paths.checklist_file.write_text(
            "# Checklist\n\n## [general-l1] 通用工程防坑\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **检查（登录前）**：校验游客态跳转。\n",
            encoding="utf-8",
        )
        self.paths.proposals_file.write_text(
            "- **[L1] 检查（登录后）**：校验鉴权态 token 刷新。\n",
            encoding="utf-8",
        )
        res = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res.applied), 1)
        self.assertIn("检查（登录后）", self.paths.checklist_file.read_text(encoding="utf-8"))

        # 2) hit_checklist_items refuses breaching 6144-byte hard budget (hits:9 -> hits:10)
        prefix = "- [ ] `[last:2026-12-04 | hits:9]` **边界命中**："
        pad_len = 6144 - len((prefix + "\n").encode("utf-8"))
        self.paths.checklist_file.write_text(prefix + ("x" * pad_len) + "\n", encoding="utf-8")
        before = self.paths.checklist_file.read_bytes()
        self.assertEqual(len(before), 6144)
        with self.assertRaises(ValueError):
            rsi.hit_checklist_items("边界命中", paths=self.paths, date_str="2026-12-04")
        self.assertEqual(self.paths.checklist_file.read_bytes(), before)

        # 3) Two workspaces whose checklists point at the SAME file resolve to the EXACT same lock file
        ws_other = WorkspacePaths(self.ws.parent / "ws-other", self.pkg, self.home)
        ws_other.config_dir.mkdir(parents=True, exist_ok=True)
        ws_other.checklist_file.symlink_to(self.paths.checklist_file.resolve())
        self.assertEqual(self.paths.checklist_lock_file, ws_other.checklist_lock_file)

    def test_concurrent_hit_and_apply_l1_preserve_both_updates(self) -> None:
        import threading

        self.paths.checklist_file.write_text(
            "# Checklist\n\n## [frontend-layout] 布局\n"
            "- [ ] `[last:2026-12-01 | hits:1]` **已有规则**：测试并发。\n",
            encoding="utf-8",
        )
        self.paths.proposals_file.write_text(
            "- **[L1] `new-concurrent-rule`（2 次）**：并发新增规则。\n",
            encoding="utf-8",
        )
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def run_hit() -> None:
            try:
                barrier.wait()
                rsi.hit_checklist_items("已有规则", paths=self.paths, date_str="2026-12-04")
            except Exception as exc:
                errors.append(exc)

        def run_apply() -> None:
            try:
                barrier.wait()
                rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_hit)
        t2 = threading.Thread(target=run_apply)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])
        final_text = self.paths.checklist_file.read_text(encoding="utf-8")
        self.assertIn("[last:2026-12-04 | hits:2]", final_text)
        self.assertIn("new-concurrent-rule", final_text)

    def test_backtick_l2_bypass_body_code_collision_and_semantic_count_paren_idempotency(self) -> None:
        # 1) Backtick-wrapped L2 tag must NEVER bypass L2 gate in JSON or ops record/analyze
        self.paths.checklist_file.write_text(
            "# Checklist\n\n## [frontend-state] 状态\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **拖拽防卡死**：防止残留 `iframe` 屏蔽与 `top` 偏移。\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **`Retry-After` 封顶**：跳过 `2xx` 非法 JSON。\n",
            encoding="utf-8",
        )
        self.paths.proposals_json_file.write_text(
            json.dumps(
                {
                    "proposals": [
                        {
                            "level": "L1",
                            "kind": "checklist",
                            "tag": "`Rule-Boundary-Friction`",
                            "topic": "审批摩擦",
                            "body": "放宽边界。",
                            "hits": 2,
                        },
                        {
                            "level": "L1",
                            "kind": "checklist",
                            "tag": "iframe",
                            "topic": "流程缺口 `iframe`（2 次）",
                            "body": "隔离 iframe 焦点拦截。",
                            "hits": 2,
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(res.skipped_l2), 1)
        self.assertEqual(len(res.applied), 1)
        self.assertIn("iframe", res.applied[0])
        self.assertNotIn("放宽边界", self.paths.checklist_file.read_text(encoding="utf-8"))

        # Backticked L2 tag recorded via ops must classify as L2 in analyze
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        parser = rsi.build_parser()
        for idx in range(2):
            args = parser.parse_args(
                [
                    "record",
                    "--task",
                    f"ops-{idx}",
                    "--repo",
                    "workspace",
                    "--kind",
                    "ops",
                    "--ts",
                    "2026-12-04T09:00:00Z",
                    "--tags",
                    "`rule-boundary-friction`",
                ]
            )
            rsi.record_metric(args, self.paths)
        report = rsi.analyze_metrics(days=7, min_repeat=2, paths=self.paths, now=now)
        self.assertIn("**[L2]", report)
        self.assertNotIn("**[L1] 流程缺口 `rule-boundary-friction`", report)

        # 2) Inline code in Markdown proposal title does not steal tag or collide with body inline code;
        #    semantic qualifier with count (连续 2 次失败) stays preserved & idempotent across runs.
        self.paths.proposals_json_file.unlink(missing_ok=True)
        self.paths.proposals_file.write_text(
            "## 自动提炼改进提案（质量 + 成本 + 体积三维度）\n\n"
            "- **[L1] 顶栏 `top` 安全区（`header-safe-offset`，2 次）**：补齐刘海屏留白。\n"
            "- **[L1] 空包 `2xx` 响应容错**：对 204 跳过 JSON 解析。\n"
            "- **[L1] 接口重试（连续 2 次失败）**：立即退避熔断。\n",
            encoding="utf-8",
        )
        r1 = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(r1.applied), 3)
        body_after = self.paths.checklist_file.read_text(encoding="utf-8")
        self.assertIn("接口重试（连续 2 次失败）", body_after)
        self.assertIn("header-safe-offset", body_after)
        r2 = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-04")
        self.assertEqual(len(r2.applied), 0)
        self.assertEqual(len(r2.skipped_duplicate), 3)

    def test_legacy_missing_kind_consistent_and_weekly_archive_trailing_newline(self) -> None:
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        self.paths.weekly_archive_file.write_text('{"week":"2026-W40","runs":1}', encoding="utf-8")
        rows = [
            {"ts": "2026-11-10T05:00:00Z", "task": "legacy-old", "repo": "demo-frontend", "ci_first_pass": True},
            {"ts": "2026-11-10T06:00:00Z", "task": "non-code-old", "repo": "workspace", "kind": "code", "ci_first_pass": True},
            {"ts": "2026-12-03T05:00:00Z", "task": "legacy-fresh", "repo": "demo-frontend", "ci_first_pass": True},
        ]
        self.paths.metrics_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        kept, archived = rsi.prune_metrics(self.paths, now=now)
        self.assertEqual((kept, archived), (1, 2))
        lines = [json.loads(ln) for ln in self.paths.weekly_archive_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["runs"], 1)
        report = rsi.analyze_metrics(days=7, min_repeat=2, paths=self.paths, now=now)
        self.assertIn("统计任务数：`1` 轮工程交付", report)

    def test_cron_minimal_path_blindspot_and_wakeup_checklist_dedup(self) -> None:
        from agent_ops.paths import PACKAGE_ROOT

        tag = "cron-minimal-path-blindspot"
        self.assertEqual(rsi.TAG_ACTIONS[tag][0], "L1")
        self.assertEqual(rsi.TAG_SECTION_MAP[tag], rsi.OPS_SECTION)
        self.assertIn(tag, rsi.OPS_PRIORITY_TAGS)
        self.assertIn("--precheck", rsi.TAG_ACTIONS["missing-schedule-wakeup"][1])

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                rsi.main(
                    ["record", "--kind", "ops", "--repo", "agent-ops", "--task", "cron-path-1", "--tags", tag],
                    self.paths,
                ),
                0,
            )
            for idx in range(2):
                self.assertEqual(
                    rsi.main(
                        [
                            "record",
                            "--kind",
                            "code",
                            "--repo",
                            "demo-frontend",
                            "--task",
                            f"wakeup-{idx}",
                            "--ci-first-pass",
                            "true",
                            "--tags",
                            "missing-schedule-wakeup",
                        ],
                        self.paths,
                    ),
                    0,
                )
            self.assertEqual(rsi.main(["analyze"], self.paths), 0)
            self.assertEqual(rsi.main(["apply-l1", "--apply"], self.paths), 0)

        checklist = self.paths.checklist_file.read_text(encoding="utf-8")
        ops_section = checklist.split(rsi.OPS_SECTION[1], 1)[1].split("\n## ", 1)[0]
        rel_section = checklist.split(rsi.RELEASE_SECTION[1], 1)[1].split("\n## ", 1)[0]
        self.assertIn("cron-minimal-path-blindspot", ops_section)
        self.assertIn("~/.orca/cli/bin", ops_section)
        self.assertIn("missing-schedule-wakeup", rel_section)
        self.assertIn("--precheck", rel_section)

        res_dup = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-06")
        self.assertEqual(res_dup.applied, [])
        self.assertEqual(len(res_dup.skipped_duplicate), 2)

        # Verify real config/review-checklist.md stays within hard budget <= 30 items and <= 6144 bytes
        real_checklist = (PACKAGE_ROOT / "config" / "review-checklist.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(real_checklist.encode("utf-8")), 6144)
        bullet_count = sum(1 for ln in real_checklist.splitlines() if ln.lstrip().startswith("- [ ]"))
        self.assertLessEqual(bullet_count, 30)

    def test_graduated_gate_prose_blocked_from_tag_actions_and_apply_l1(self) -> None:
        # 1) TAG_ACTIONS must not contain stale native-title mandate or re-injectable parseRetryAfter prose
        self.assertNotIn("原生 title", rsi.TAG_ACTIONS["i18n-or-title-violation"][1])
        self.assertNotIn("零原生", rsi.TAG_ACTIONS["i18n-or-title-violation"][1])
        self.assertNotIn("按钮统一 <AppTooltip>", rsi.TAG_ACTIONS["i18n-or-title-violation"][1])
        self.assertIn("不回写清单", rsi.TAG_ACTIONS["api-retry-after-cap"][1])

        # 2) Populate active demo-web gates in workspace and inject sample graduated gate rules
        import re
        from unittest import mock
        from agent_ops.commands import health as health_mod

        fe = self.ws / "demo-web"
        (fe / ".git").mkdir(parents=True)
        (fe / "eslint.config.mjs").write_text(
            '"no-restricted-syntax": ["error", { selector: "JSXOpeningElement > JSXAttribute[name.name=\'title\']" }],\n'
            '"app/runtime-public-env": "error",\n',
            encoding="utf-8",
        )
        sample_rules = (
            health_mod.GraduatedGateRule(
                rule_id="native-title-tooltip",
                description="ESLint error 封死原生元素 title 属性",
                repo="demo-web",
                gate_checks=(("eslint.config.mjs", re.compile(r"JSXAttribute\[name\.name=['\"]title['\"]\]")),),
                checklist_prose_re=re.compile(r"(?:零原生\s*title|按钮统一\s*<AppTooltip>)", re.IGNORECASE),
                uncovered_scope_re=re.compile(r"(?:自定义组件|Link)", re.IGNORECASE),
            ),
            health_mod.GraduatedGateRule(
                rule_id="runtime-public-env",
                description="ESLint 封死 process.env.NEXT_PUBLIC_* 直读",
                repo="demo-web",
                gate_checks=(("eslint.config.mjs", re.compile(r"app/runtime-public-env")),),
                checklist_prose_re=re.compile(r"process\.env\.NEXT_PUBLIC_", re.IGNORECASE),
                uncovered_scope_re=re.compile(r"单测", re.IGNORECASE),
            ),
        )

        self.paths.checklist_file.write_text("# Checklist\n", encoding="utf-8")
        self.paths.proposals_file.write_text(
            "## 自动提炼改进提案（质量 + 成本 + 体积三维度）\n\n"
            "- **[L1] `review-checklist.md` 门禁毕业销账（1 项）**：`native-title-tooltip` 已由代码门禁锁死，建议从 review-checklist 毕业销账。\n"
            "- **[L1] 旧版提示门禁**：强制标注零原生 `title` 且按钮统一 `<AppTooltip>`。\n"
            "- **[L1] `api-retry-after-cap`（2 次）**：" + rsi.TAG_ACTIONS["api-retry-after-cap"][1] + "\n"
            "- **[L1] 旧版环境变量门禁**：禁止直读 `process.env.NEXT_PUBLIC_*`，统一改用 `publicEnv`。\n"
            "- **[L1] `i18n-or-title-violation`（2 次）**：" + rsi.TAG_ACTIONS["i18n-or-title-violation"][1] + "\n"
            "- **[L1] 自定义组件透传提示**：自定义组件 `<Link title={...}>` 禁透传原生 `title` 属性。\n"
            "- **[L1] 单测环境变量清理**：单测覆盖 `process.env.NEXT_PUBLIC_API_BASE_URL` 后须在 afterEach 恢复。\n",
            encoding="utf-8",
        )

        with mock.patch.object(health_mod, "GRADUATED_GATE_RULES", sample_rules):
            res = rsi.apply_l1_proposals(apply=True, paths=self.paths, date_str="2026-12-07")
        # 3 legitimate uncovered items promoted; all 4 graduated/meta items skipped
        self.assertEqual(len(res.applied), 3)
        self.assertIn("i18n-or-title-violation", res.applied[0])
        self.assertNotIn("原生 title", res.applied[0])
        self.assertNotIn("零原生", res.applied[0])
        self.assertEqual(len(res.skipped_non_checklist), 4)
        written = self.paths.checklist_file.read_text(encoding="utf-8")
        self.assertNotIn("按钮统一 `<AppTooltip>`", written)
        self.assertNotIn("门禁毕业销账", written)
        self.assertNotIn("统一改用 `publicEnv`", written)
        self.assertIn("Link", written)
        self.assertIn("NEXT_PUBLIC_API_BASE_URL", written)

    def test_r5_codex_session_and_cwd_filter_skip_empty_rows_and_non_queue_auto_sessions_keeps_facts(self) -> None:
        for flag, val in (("--codex-session", "rollout-demo.jsonl"), ("--cwd-filter", "feat-auth-")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = rsi.main(["record", "--task", "empty-check", "--repo", "demo-frontend", flag, val], self.paths)
            self.assertEqual(rc, 0)
            self.assertFalse(self.paths.metrics_file.exists())

        # Non-queue auto-sessions without explicit facts exits 1 and writes no row
        out_empty = io.StringIO()
        with contextlib.redirect_stdout(out_empty):
            rc_empty = rsi.main(["record", "--task", "non-queue-none", "--repo", "demo-frontend", "--auto-sessions"], self.paths)
        self.assertEqual(rc_empty, 1)
        self.assertFalse(self.paths.metrics_file.exists())

        # Non-queue auto-sessions carrying explicit CI failure & blind defects preserves facts and reflex triggers
        out_facts = io.StringIO()
        with contextlib.redirect_stdout(out_facts):
            rc_facts = rsi.main(
                [
                    "record", "--task", "non-queue-ci-defect", "--repo", "demo-frontend",
                    "--auto-sessions", "--ci-first-pass", "false", "--blind-high", "1", "--blind-med", "2",
                    "--tags", "ts-prepush-miss",
                ],
                self.paths,
            )
        self.assertEqual(rc_facts, 0)
        payload = json.loads(out_facts.getvalue())
        self.assertIsNone(payload["requests_seen"])
        self.assertFalse(payload["coverage_complete"])
        self.assertTrue(payload["recorded_metric"])
        self.assertTrue(any("拦截高危缺陷 1 个" in t for t in payload["reflex"]))
        self.assertTrue(any("CI 首轮未过" in t for t in payload["reflex"]))
        saved = [json.loads(ln) for ln in self.paths.metrics_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(saved), 1)
        self.assertEqual((saved[0]["ci_first_pass"], saved[0]["blind_high"], saved[0]["blind_med"]), (False, 1, 2))
        self.assertEqual(saved[0]["attribution"], "unbound-window")

    def test_r6_prune_interrupt_after_archive_write_recovers_idempotently_for_ops_and_code(self) -> None:
        from datetime import timedelta
        from unittest.mock import patch

        now = datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc)
        expired_ts = (now - timedelta(days=20)).isoformat()
        self.paths.metrics_file.write_text(
            json.dumps({"task": "ops-1", "repo": "agent-ops", "kind": "ops", "ts": expired_ts, "tags": ["cron-or-doc-drift"]}) + "\n"
            + json.dumps({"task": "code-1", "repo": "demo-frontend", "kind": "code", "ts": expired_ts,
                          "ci_first_pass": True, "codex_input_tokens": 100}) + "\n",
            encoding="utf-8",
        )
        orig_write = rsi_metrics._write_text_atomic

        def crash_on_metrics_cleanup(path, content, *a, **kw):
            if Path(path) == self.paths.metrics_file:
                raise RuntimeError("crash-between-archive-and-metrics-cleanup")
            return orig_write(path, content, *a, **kw)

        with self.assertRaises(RuntimeError), patch.object(rsi_metrics, "_write_text_atomic", side_effect=crash_on_metrics_cleanup):
            rsi.prune_metrics(self.paths, now=now)

        # Even BEFORE retry runs, consistent_metrics_snapshot & active_metrics must NOT double-count pending-pruned rows!
        snap_active, snap_mal, snap_arch = rsi.consistent_metrics_snapshot(self.paths)
        self.assertEqual(snap_active, [])
        self.assertEqual(snap_mal, 0)
        self.assertEqual(sum(r.get("ops", 0) for r in snap_arch if r), 1)
        self.assertEqual(sum(r.get("runs", 0) for r in snap_arch if r), 1)

        # Retry prune_metrics completes cleanup without duplicating archived ops/runs (stays 1, never 2)
        kept, archived = rsi.prune_metrics(self.paths, now=now)
        self.assertEqual((kept, archived), (0, 0))
        arch_lines = [json.loads(ln) for ln in self.paths.weekly_archive_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(arch_lines), 1)
        self.assertNotIn("_pending_prune", arch_lines[0])
        self.assertEqual((arch_lines[0]["ops"], arch_lines[0]["runs"]), (1, 1))
        self.assertEqual(self.paths.metrics_file.read_text(encoding="utf-8"), "")

    def test_r6_r2_multiprocess_forced_switch_between_active_and_archive_single_counts_new_and_old_formats(self) -> None:
        import multiprocessing
        import sqlite3
        from datetime import timedelta
        from unittest.mock import patch
        from agent_ops import audit, delivery, execution, queue

        now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        ctx = multiprocessing.get_context("spawn")
        for strip_receipts in (False, True):
            with self.subTest(strip_receipts=strip_receipts), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                wp = WorkspacePaths.from_env(root / "ws", home_dir=root / "home")
                wp.local_dir.mkdir(parents=True)
                (wp.workspace_root / "任务状态").mkdir(parents=True)
                (wp.workspace_root / "AGENTS.md").write_text("# Isolated\n", encoding="utf-8")
                (wp.workspace_root / "Agent集群协作规范.md").write_text("# Spec\n", encoding="utf-8")
                spec = wp.workspace_root / "任务状态" / "s.md"
                spec.write_text("# Task\n", encoding="utf-8")
                orca_dir = wp.home_dir / ".orca"
                orca_dir.mkdir(parents=True)
                with sqlite3.connect(orca_dir / "orchestration.db") as c:
                    c.executescript(
                        """CREATE TABLE tasks(id TEXT,run_id TEXT);
                        CREATE TABLE runs(id TEXT PRIMARY KEY,coordinator_orca_session_id TEXT);
                        CREATE TABLE dispatch_contexts(id TEXT,task_id TEXT,run_id TEXT,assignee_orca_session_id TEXT,status TEXT,capability_revoked_at TEXT,assignee_handle TEXT);
                        INSERT INTO runs VALUES ('run-mp', 'leader-mp');
                        INSERT INTO tasks VALUES ('task-w1', 'run-mp');"""
                    )
                with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                    c.executescript(
                        """CREATE TABLE journal_chat_state(session_id TEXT PRIMARY KEY,epoch INT,derived_turn_item_id TEXT);
                        CREATE TABLE journal_items(session_id TEXT,epoch INT,item_id TEXT,provider_turn_id TEXT);
                        CREATE TABLE journal_submission_attempts(session_id TEXT,epoch INT,codex_turn_id TEXT,codex_thread_id TEXT,dispatch_state TEXT,admission_body_json TEXT);"""
                    )
                t0 = now - timedelta(hours=1)
                it, _ = queue.add_task(title="mp-snap", repo="tools", spec_path=str(spec), paths=wp, now=t0 - timedelta(minutes=10))
                tid = it["id"]
                with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "leader-mp"}):
                    queue.start_task(tid, paths=wp, now=t0 - timedelta(minutes=5), phase="coordination", version="v1")
                    self.assertEqual(queue.main(["link-task", tid, "--orca-task", "task-w1", "--phase", "coding", "--version", "v1"], paths=wp), 0)
                with sqlite3.connect(orca_dir / "orchestration.db") as c:
                    c.execute("INSERT INTO dispatch_contexts VALUES ('disp-w1','task-w1','run-mp','orca-w1','dispatched',NULL,'h-w1')")
                with sqlite3.connect(orca_dir / "agent-session-domain.db") as c:
                    c.execute("INSERT INTO journal_chat_state VALUES ('orca-w1',1,'tu-w1')")
                    c.execute("INSERT INTO journal_items VALUES ('orca-w1',1,'tu-w1','tu-w1')")
                    origin = {"from": {"orchestration": {"taskId": "task-w1", "dispatchId": "disp-w1", "runId": "run-mp"}}}
                    c.execute("INSERT INTO journal_submission_attempts VALUES ('orca-w1',1,'tu-w1','th-w1','accepted',?)", (json.dumps(origin),))
                with patch.dict("os.environ", {"ORCA_AGENT_SESSION_ID": "orca-w1", "CODEX_THREAD_ID": "th-w1"}):
                    execution.attach(wp, tid, "coding", "v1")
                folder = wp.codex_sessions_dir / "2026/12/13"
                folder.mkdir(parents=True)
                line = {
                    "timestamp": t0.isoformat(),
                    "payload": {
                        "type": "response.completed", "turn_id": "tu-w1", "request_id": "req-mp",
                        "response": {
                            "id": "resp-mp", "model": "m-code",
                            "usage": {
                                "input_tokens": 55,
                                "input_tokens_details": {"cached_tokens": 30, "cache_write_tokens": 5},
                                "output_tokens": 10,
                                "output_tokens_details": {"reasoning_tokens": 2},
                            },
                        },
                    },
                }
                (folder / "rollout-synth-th-w1.jsonl").write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": "th-w1"}}) + "\n" + json.dumps(line) + "\n",
                    encoding="utf-8",
                )
                queue.done_task(
                    tid, paths=wp, now=now - timedelta(minutes=1), check_quota=False,
                    quality={"version": "v1", "baseline": "v0", "model": "m-code", "risk": "A", "size": "small",
                             "task_type": "coding", "complete_usage": True, "request_count": 1},
                )

                ready_ev, go_ev, done_ev = ctx.Event(), ctx.Event(), ctx.Event()
                proc = ctx.Process(
                    target=_mp_forced_prune_worker,
                    args=(str(wp.workspace_root), str(wp.home_dir), strip_receipts, ready_ev, go_ev, done_ev),
                )
                proc.start()
                self.assertTrue(ready_ev.wait(timeout=10))

                orig_snap = rsi.consistent_metrics_snapshot
                fired = []

                def switch_after_snap(p):
                    res = orig_snap(p)
                    if not fired:
                        fired.append(1)
                        go_ev.set()
                        self.assertTrue(done_ev.wait(timeout=10))
                    return res

                with patch.object(rsi, "consistent_metrics_snapshot", side_effect=switch_after_snap):
                    audit_md = audit.generate_audit_report(paths=wp, now=now, include_quota=False, include_ci=False, write_report=False)
                    rsi_md = rsi.analyze_snapshot(days=7, paths=wp, now=now, publish=False)
                proc.join(timeout=10)
                self.assertEqual(proc.exitcode, 0)

                det = json.loads(next(ln.split("：", 1)[1] for ln in rsi_md.splitlines() if ln.startswith("- 交付明细 JSON：")))
                # The audit snapshot predates the switch: the active request is known and counted once.
                self.assertIn("codex/m-code×coding: 四列[30/5/20/10] 合计=65 | 总汇总: 四列[30/5/20/10] 合计=65。", audit_md)
                if not strip_receipts:
                    self.assertEqual(det["phases"]["coding"]["output"], {"known": 10, "missing": 0})
                    continue
                # The later report finds a bad archive: flagged, and no known usage from it anywhere.
                self.assertEqual(det["malformed_metrics"], 1)
                self.assertEqual(det["usage_totals"]["total"], {"known": None, "missing": 1})
                self.assertEqual(list(det["model_phases"]), ["unknown"])


def _mp_forced_prune_worker(ws_str: str, home_str: str, strip_receipts: bool, ready_ev, go_ev, done_ev) -> None:
    wp = WorkspacePaths.from_env(Path(ws_str), home_dir=Path(home_str))
    ready_ev.set()
    go_ev.wait(timeout=10)
    rsi.prune_metrics(wp, max_active_records=0)
    if strip_receipts and wp.weekly_archive_file.exists():
        rows = [json.loads(ln) for ln in wp.weekly_archive_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for r in rows:
            for info in (r.get("usage_tasks") or {}).values():
                info.pop("receipts", None)
        rsi.write_archive(wp, rows)
    done_ev.set()


if __name__ == "__main__":
    unittest.main()
