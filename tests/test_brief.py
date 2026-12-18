"""Unit tests for compact Leader boot briefing."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops import brief, queue  # noqa: E402
from agent_ops.paths import WorkspacePaths  # noqa: E402


class BriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ws = root / "ws"
        self.pkg = root / "pkg"
        self.home = root / "home"
        (self.ws / ".local").mkdir(parents=True)
        (self.ws / "config").mkdir(parents=True)
        (self.home / ".codex").mkdir(parents=True)
        self.paths = WorkspacePaths(self.ws, self.pkg, self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_generate_brief_lists_active_tasks_and_recent_runs_compactly(self) -> None:
        now = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)
        t1 = self.paths.task_state_dir / "frontend" / "active-feature.md"
        t1.parent.mkdir(parents=True)
        t1.write_text("# 新活动页改造\n\n## 待办\n- 等维护者确认配色后上线\n", encoding="utf-8")

        archived = self.paths.task_state_dir / "归档" / "done.md"
        archived.parent.mkdir(parents=True)
        archived.write_text("# 已归档任务\n", encoding="utf-8")

        self.paths.metrics_file.write_text(
            json.dumps({
                "ts": "2026-12-04T04:59:00Z",
                "task": "bigscreen-4k",
                "repo": "demo-frontend",
                "kind": "code",
                "ci_first_pass": True,
                "blind_high": 2,
                "codex_quota_delta_pct": 1.0,
            }) + "\n",
            encoding="utf-8",
        )

        text = brief.generate_brief(self.paths, max_tasks=5, include_live_quota=False, now=now)
        self.assertIn("Leader 启动态势卡", text)
        self.assertIn("## 0. 待出队与在跑工单（Queue）", text)
        self.assertLess(text.index("## 0. 待出队与在跑工单（Queue）"), text.index("## 1. 三引擎额度与路由"))
        self.assertIn("frontend/active-feature.md", text)
        self.assertIn("等维护者确认配色后上线", text)
        self.assertNotIn("done.md", text)
        self.assertIn("bigscreen-4k", text)
        self.assertIn("硬预算体检：全项 OK", text)
        self.assertLess(len(text.splitlines()), 42)

    def test_generate_brief_renders_queue_top_section_with_overflow_cap(self) -> None:
        now = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)
        spec = self.paths.task_state_dir / "运维日常" / "q.md"
        spec.parent.mkdir(parents=True)
        spec.write_text("# Queue Spec\n", encoding="utf-8")

        q_run, _ = queue.add_task(
            title="运行中工单",
            repo="demo-frontend",
            spec_path=str(spec),
            priority="P0",
            auth_tier="A",
            paths=self.paths,
            now=now,
        )
        queue.start_task(q_run["id"], paths=self.paths, now=now)

        q_blk, _ = queue.add_task(
            title="阻塞工单",
            repo="demo-admin",
            spec_path=str(spec),
            priority="P1",
            auth_tier="B",
            paths=self.paths,
            now=now,
        )
        queue.block_task(q_blk["id"], reason="待后端修复", paths=self.paths, now=now)

        for i in range(6):
            queue.add_task(
                title=f"排队工单-{i + 1}",
                repo="agent-ops",
                spec_path=str(spec),
                priority="P2" if i == 5 else "P1",
                paths=self.paths,
                now=now,
            )

        text = brief.generate_brief(self.paths, max_tasks=5, include_live_quota=False, now=now)
        self.assertIn("[running]", text)
        self.assertIn("[blocked]", text)
        self.assertIn("排队工单-5", text)
        self.assertNotIn("排队工单-6", text)
        self.assertIn("其余 1 条 queued 工单省略", text)


if __name__ == "__main__":
    unittest.main()
