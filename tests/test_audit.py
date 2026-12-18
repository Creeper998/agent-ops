"""Unit tests for zero-token scheduled workspace audit summary."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops import audit  # noqa: E402
from agent_ops.paths import WorkspacePaths  # noqa: E402


class AuditReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ws = root / "ws"
        self.pkg = root / "pkg"
        self.home = root / "home"
        (self.ws / ".local").mkdir(parents=True)
        (self.ws / "config").mkdir(parents=True)
        self.paths = WorkspacePaths(self.ws, self.pkg, self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_generate_audit_report_writes_atomic_file_with_ci_failures_and_rsi(self) -> None:
        now = datetime(2026, 12, 4, 11, 0, tzinfo=timezone.utc)  # 19:00 Beijing
        self.paths.routing_config.write_text(
            json.dumps({
                "pilot_repos": [
                    {"name": "app-web", "github": "acme/app-web"},
                    {"name": "app-api", "github": "acme/app-api"},
                    {"name": "app-admin", "github": "acme/app-admin"},
                ]
            }),
            encoding="utf-8",
        )
        self.paths.metrics_file.write_text(
            json.dumps({
                "ts": "2026-12-04T05:00:00Z",
                "task": "fe-fix",
                "repo": "app-web",
                "kind": "code",
                "ci_first_pass": True,
                "blind_high": 1,
                "codex_quota_delta_pct": 1.0,
                "tags": ["rgl-layout-edge"],
            }) + "\n",
            encoding="utf-8",
        )

        def fake_gh(args: list[str], _timeout: float) -> tuple[int, str]:
            repo = args[args.index("-R") + 1]
            if repo.endswith("app-web"):
                return 0, json.dumps([
                    {
                        "databaseId": 101,
                        "workflowName": "quality",
                        "status": "completed",
                        "conclusion": "failure",
                        "createdAt": "2026-12-04T09:00:00Z",
                        "headSha": "abcdef123456",
                        "url": "https://github.com/acme/app-web/actions/runs/101",
                    }
                ])
            if repo.endswith("app-api"):
                return 1, "gh auth timeout"
            return 0, json.dumps([
                {
                    "databaseId": 202,
                    "workflowName": "ci",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-04T08:00:00Z",
                    "headSha": "1122334455",
                    "url": "https://example.com/202",
                }
            ])

        report = audit.generate_audit_report(
            paths=self.paths,
            now=now,
            include_quota=False,
            include_ci=True,
            write_report=True,
            gh_runner=fake_gh,
        )
        self.assertIn("2026-12-04 19:00 北京时间", report)
        self.assertIn("**异常**", report)
        self.assertIn("abcdef1", report)
        self.assertIn("查询失败（gh auth timeout）", report)
        self.assertIn("正常（最新 `1122334` success，近 24h 共 `1` 次", report)
        self.assertIn("`1` 轮工程交付", report)
        self.assertTrue(self.paths.audit_report_file.exists())
        self.assertEqual(self.paths.audit_report_file.read_text(encoding="utf-8"), report)

    def test_apply_l1_consumes_only_current_window_and_is_idempotent(self):
        now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        rows = [{"kind": "ops", "ts": "2026-12-04T06:00:00Z",
                 "tags": ["stale-worktree-leak", "rule-boundary-friction"]}]
        self.paths.metrics_file.write_text("".join(json.dumps(r) + "\n" for r in rows))
        kwargs = dict(paths=self.paths, now=now, include_quota=False, include_ci=False)
        audit.generate_audit_report(**kwargs)
        self.assertFalse(self.paths.checklist_file.exists())
        report = audit.generate_audit_report(**kwargs, apply_l1=True)
        self.assertIn("写入 1 条，去重 0 条，L2 跳过 1 条", report)
        checklist = self.paths.checklist_file.read_text()
        self.assertIn("## [ops-workflow] 运维自动化与流程收口", checklist)
        self.assertIn("stale-worktree-leak", checklist)
        self.assertNotIn("rule-boundary-friction", checklist)
        report = audit.generate_audit_report(**kwargs, apply_l1=True)
        self.assertIn("写入 0 条，去重 1 条，L2 跳过 1 条", report)
        self.paths.checklist_file.unlink()
        self.paths.metrics_file.unlink()
        report = audit.generate_audit_report(**kwargs, apply_l1=True)
        self.assertIn("写入 0 条，去重 0 条，L2 跳过 0 条", report)
        self.assertFalse(self.paths.checklist_file.exists())

    def test_empty_windows_publish_and_consume_current_health_proposals(self):
        now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        health = (["- 健康巡检（WARN）"], ["- **[L1] `复核`**：核对巡检配置。",
                                         "- **[L2] 规则审批**：人工确认。"])
        kwargs = dict(paths=self.paths, now=now, include_quota=False, include_ci=False)
        for raw in [None, "", "null\nnot-json\n{}", '{"ts":"2026-11-24T09:00:00Z","kind":"code"}\n']:
            with self.subTest(raw=raw):
                if raw is not None:
                    self.paths.metrics_file.write_text(raw)
                self.paths.checklist_file.unlink(missing_ok=True)
                with patch.object(audit.rsi, "audit_file_budgets", return_value=health):
                    analysis = audit.rsi.analyze_metrics(paths=self.paths, now=now)
                self.assertIn("健康巡检（WARN）", analysis)
                self.assertEqual(self.paths.proposals_file.read_text(), analysis)
                props = json.loads(self.paths.proposals_json_file.read_text())["proposals"]
                self.assertEqual([p["level"] for p in props], ["L1", "L2"])
                with patch.object(audit.health, "audit_file_budgets", return_value=health):
                    report = audit.generate_audit_report(**kwargs, apply_l1=True)
                self.assertEqual(report.count("**[L1] `复核`"), 1)
                self.assertIn("写入 1 条，去重 0 条，L2 跳过 1 条", report)
                self.assertIn("核对巡检配置", self.paths.checklist_file.read_text())

    def test_reports_actual_budget_rejections(self):
        now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        self.paths.checklist_file.write_text("".join(f"- [ ] 已有 {i}\n" for i in range(30)))
        self.paths.metrics_file.write_text('{"ts":"2026-12-04T09:00:00Z","kind":"ops","tags":["cron-or-doc-drift"]}\n')
        report = audit.generate_audit_report(paths=self.paths, now=now, include_ci=False, include_quota=False,
                                            apply_l1=True)
        self.assertIn("写入 0 条，去重 0 条，L2 跳过 0 条，预算拦截 1 条", report)
        self.assertNotIn("cron-or-doc-drift", self.paths.checklist_file.read_text())

    def test_read_only_cli_preserves_old_metrics_proposals_and_queue(self):
        import contextlib
        import io
        self.paths.metrics_file.write_text('{"kind":"ops","ts":"2000-01-01T00:00:00Z"}\n')
        self.paths.proposals_file.write_text("old")
        self.paths.task_queue_file.touch()
        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.paths.local_dir.iterdir()}
        original = snapshot()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(audit.main(["--no-ci", "--no-quota", "--no-write"], self.paths), 0)
        self.assertEqual(snapshot(), original)

    def test_no_write_mode_does_not_create_report_file(self) -> None:
        now = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)  # 08:30 Beijing
        report = audit.generate_audit_report(
            paths=self.paths,
            now=now,
            include_quota=False,
            include_ci=False,
            write_report=False,
        )
        self.assertIn("2026-12-04 08:30 北京时间", report)
        self.assertFalse(self.paths.audit_report_file.exists())

    def test_ci_audit_auto_discovers_origin_remote_and_handles_empty_workspace(self) -> None:
        now = datetime(2026, 12, 4, 11, 0, tzinfo=timezone.utc)
        called: list[str] = []

        def fake_gh(args: list[str], _timeout: float) -> tuple[int, str]:
            repo = args[args.index("-R") + 1]
            called.append(repo)
            return 0, "[]"

        # Empty workspace: zero gh calls, clear message
        empty_report = audit.generate_audit_report(
            paths=self.paths,
            now=now,
            include_quota=False,
            include_ci=True,
            write_report=False,
            gh_runner=fake_gh,
        )
        self.assertEqual(called, [])
        self.assertIn("未检测到配置或关联 GitHub 远端的仓库", empty_report)

        # Fresh init config (`pilot_repos: []`) + local git repo with GitHub origin -> auto-queried
        self.paths.routing_config.write_text(json.dumps({"pilot_repos": []}), encoding="utf-8")
        git_cfg = self.ws / "core-service" / ".git" / "config"
        git_cfg.parent.mkdir(parents=True)
        git_cfg.write_text('[remote "origin"]\n\turl = git@github.com:demo-org/core-service.git\n', encoding="utf-8")
        auto_report = audit.generate_audit_report(
            paths=self.paths,
            now=now,
            include_quota=False,
            include_ci=True,
            write_report=False,
            gh_runner=fake_gh,
        )
        self.assertEqual(called, ["demo-org/core-service"])
        self.assertIn("`demo-org/core-service`：`main` 暂无历史 CI 记录", auto_report)


if __name__ == "__main__":
    unittest.main()
