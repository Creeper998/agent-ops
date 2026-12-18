"""Unit tests for workspace anti-bloat, 32 KiB truncation, and staleness guards."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_ops import health  # noqa: E402
from agent_ops.paths import WorkspacePaths  # noqa: E402

SAMPLE_RETIRED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("已废弃配置项 (deprecated-flag-v1)", re.compile(r"\bdeprecated-flag-v1\b", re.IGNORECASE)),
    ("已退役接口表述 (deprecated-api-v1)", re.compile(r"\bdeprecated-api-v1\b", re.IGNORECASE)),
    ("已停用轮询脚本 (old-ci-poller.py)", re.compile(r"old-ci-poller\.py", re.IGNORECASE)),
)

SAMPLE_GATE_RULES: tuple[health.GraduatedGateRule, ...] = (
    health.GraduatedGateRule(
        rule_id="native-title-tooltip",
        description="ESLint error 封死原生元素 title 属性",
        repo="demo-web",
        gate_checks=(
            (
                "eslint.config.mjs",
                re.compile(
                    r"""["']no-restricted-syntax["']\s*:\s*\[\s*["']error["'][\s\S]{0,240}JSXAttribute\[name\.name=['"]title['"]\]"""
                ),
            ),
        ),
        checklist_prose_re=re.compile(
            r"(?:零原生\s*title\b|禁止原生\s*title\b|按钮统一\s*<AppTooltip>)",
            re.IGNORECASE,
        ),
        uncovered_scope_re=re.compile(r"(?:自定义组件|\b(?:Hash)?Link\b|透传)", re.IGNORECASE),
        forbid_checks=(
            (
                "eslint.config.mjs",
                re.compile(r"""["']no-restricted-syntax["']\s*:\s*(?:\[\s*)?(?:["'](?:off|warn)["']|[01]\b)"""),
                "ESLint 规则存在 off/warn/0 覆盖",
            ),
        ),
    ),
    health.GraduatedGateRule(
        rule_id="runtime-public-env",
        description="ESLint app/runtime-public-env 封死 process.env.NEXT_PUBLIC_* 直读",
        repo="demo-web",
        gate_checks=(
            (
                "eslint.config.mjs",
                re.compile(r"""["']app/runtime-public-env["']\s*:\s*(?:\[\s*)?["']error["']"""),
            ),
        ),
        checklist_prose_re=re.compile(
            r"(?:(?:禁止|严禁)[^。；\n]{0,24}process\.env\.NEXT_PUBLIC_|publicEnv[^。；\n]{0,36}process\.env\.NEXT_PUBLIC_)",
            re.IGNORECASE,
        ),
        uncovered_scope_re=re.compile(r"(?:单测|\.test\.|vitest)", re.IGNORECASE),
        forbid_checks=(
            (
                "eslint.config.mjs",
                re.compile(r"""["']app/runtime-public-env["']\s*:\s*(?:\[\s*)?(?:["'](?:off|warn)["']|[01]\b)"""),
                "ESLint 规则存在 off/warn/0 覆盖",
            ),
        ),
    ),
    health.GraduatedGateRule(
        rule_id="api-retry-after-cooldown",
        description="Vitest 单测锁死 parseRetryAfter 空白串回退、60s 封顶与并发 2xx 清冷却",
        repo="demo-web",
        gate_checks=(
            (
                "src/services/api/errors/normalize-api-error.ts",
                re.compile(r"export\s+function\s+parseRetryAfter\b[\s\S]{0,240}\.trim\(\)"),
            ),
            (
                "src/services/api/transport/http-transport.test.ts",
                re.compile(
                    rf"""(?<!\.)\b(?:it|test)(?:\.each\([^)]*\))?\s*\(\s*['"`][^'"`\n]*['"`]\s*,{health._NO_NEXT_TEST_DECL}{{0,400}}?parseRetryAfter\("""
                ),
            ),
            (
                "src/services/api/transport/http-transport.test.ts",
                re.compile(
                    r"""(?<!\.)\b(?:it|test)(?:\.each\([^)]*\))?\s*\(\s*['"`][^'"`\n]*并发\s*GET\s*后到的成功响应立即解除同端点冷却[^'"`\n]*['"`]\s*,"""
                ),
            ),
        ),
        checklist_prose_re=re.compile(
            r"(?:\bparseRetryAfter\b[^。；\n]{0,36}(?:trim|空白串)|Retry-After\s*(?:封顶|上限封顶))",
            re.IGNORECASE,
        ),
        uncovered_scope_re=re.compile(r"(?:非\s*http-transport|其他客户端)", re.IGNORECASE),
    ),
)


class HealthBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.ws = root / "workspace"
        self.pkg = root / "pkg"
        self.home = root / "home"
        (self.ws / ".local").mkdir(parents=True)
        (self.ws / "config").mkdir(parents=True)
        (self.home / ".codex").mkdir(parents=True)
        self.paths = WorkspacePaths(self.ws, self.pkg, self.home)
        p1 = mock.patch.object(health, "RETIRED_RULE_PATTERNS", SAMPLE_RETIRED_PATTERNS)
        p2 = mock.patch.object(health, "GRADUATED_GATE_RULES", SAMPLE_GATE_RULES)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_detects_combined_agents_over_32kib(self) -> None:
        self.paths.root_agents_file.write_text("a" * 12000, encoding="utf-8")
        self.paths.codex_global_agents.write_text("b" * 1000, encoding="utf-8")
        sub_dir = self.ws / "services" / "billing-api"
        sub_dir.mkdir(parents=True)
        (sub_dir / "AGENTS.md").write_text("c" * 21000, encoding="utf-8")

        lines, proposals = health.audit_file_budgets(self.paths)
        self.assertTrue(any("OVER" in ln and "services/billing-api" in ln for ln in lines))
        self.assertTrue(any("32 KiB" in p for p in proposals))

        # When pilot_repos is explicitly configured, unconfigured subdirs and escaping symlinks are excluded
        managed = self.ws / "core-web"
        managed.mkdir()
        outside_agents = Path(self.tmp.name).resolve() / "outside-AGENTS.md"
        outside_agents.write_text("z" * 30000, encoding="utf-8")
        (managed / "AGENTS.md").symlink_to(outside_agents)
        self.paths.routing_config.write_text('{"pilot_repos": [{"name": "core-web", "path": "core-web"}]}', encoding="utf-8")
        scoped_lines, _ = health.audit_file_budgets(self.paths)
        self.assertTrue(any("全部 <= 32 KiB（OK）" in ln for ln in scoped_lines))

    def test_detects_stale_checklist_item_after_14_days(self) -> None:
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        self.paths.checklist_file.write_text(
            "# Checklist\n"
            "- [ ] `[last:2026-11-15 | hits:1]` old item\n"
            "- [ ] `[last:2026-12-03 | hits:2]` fresh item\n",
            encoding="utf-8",
        )
        lines, proposals = health.audit_file_budgets(self.paths, now=now)
        self.assertTrue(any("超 14 天零复发 `1` 条" in ln for ln in lines))
        self.assertTrue(any("超过 14 天未复发" in p for p in proposals))

    def test_task_state_excludes_archive_and_reference(self) -> None:
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(days=20)).timestamp()
        for rel in ("归档/old-done.md", "参考/ref-doc.md", "frontend/active-fresh.md"):
            p = self.paths.task_state_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# doc\n", encoding="utf-8")
            if not rel.startswith("frontend"):
                os.utime(p, (old_ts, old_ts))

        lines, _ = health.audit_file_budgets(self.paths, now=now)
        self.assertTrue(any("共 `1` 篇，超 7 天未更新 `0` 篇" in ln and "OK" in ln for ln in lines))

    def test_detects_retired_rule_references(self) -> None:
        self.paths.root_agents_file.write_text(
            "请勿继续引用 deprecated-flag-v1、deprecated-api-v1 以及已停用的 old-ci-poller.py\n",
            encoding="utf-8",
        )
        hits = health.audit_stale_rule_refs(self.paths)
        self.assertEqual(len(hits), 3)
        lines, proposals = health.audit_file_budgets(self.paths)
        self.assertTrue(any("规则文档过时条目扫描：**WARN**" in ln for ln in lines))
        self.assertTrue(any("已退役/过时条目" in p for p in proposals))

    def _populate_active_frontend_gates(self) -> Path:
        fe = self.ws / "demo-web"
        (fe / ".git").mkdir(parents=True, exist_ok=True)
        (fe / "src/services/api/errors").mkdir(parents=True, exist_ok=True)
        (fe / "src/services/api/transport").mkdir(parents=True, exist_ok=True)

        (fe / "eslint.config.mjs").write_text(
            '"no-restricted-syntax": ["error", { selector: "JSXOpeningElement > JSXAttribute[name.name=\'title\']" }],\n'
            '"app/runtime-public-env": "error",\n',
            encoding="utf-8",
        )
        (fe / "src/services/api/errors/normalize-api-error.ts").write_text(
            "export function parseRetryAfter(value: string | null) { const trimmed = value?.trim(); return trimmed; }\n",
            encoding="utf-8",
        )
        (fe / "src/services/api/transport/http-transport.test.ts").write_text(
            'it.each([["999", 60_000]])("cap", () => {});\n'
            'it("trim", () => { expect(parseRetryAfter("  ")).toBeUndefined(); });\n'
            'it("并发 GET 后到的成功响应立即解除同端点冷却", () => {});\n',
            encoding="utf-8",
        )
        return fe

    def test_gate_graduation_detects_residual_prose_and_passes_when_cleaned(self) -> None:
        now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        self._populate_active_frontend_gates()
        self.paths.checklist_file.write_text(
            "# Checklist\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **零原生 `title`**：按钮统一 `<AppTooltip>`。\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **`Retry-After` 封顶**：`parseRetryAfter` 先 trim()。\n",
            encoding="utf-8",
        )
        lines, proposals = health.audit_file_budgets(self.paths, now=now)
        self.assertTrue(any("Gate-Graduation" in ln and "WARN" in ln and "`2` 项已由代码门禁锁死" in ln for ln in lines))
        self.assertTrue(
            any("[L1]" in p and "已由代码门禁锁死，建议从 review-checklist 毕业销账" in p for p in proposals)
        )

        # Clean graduated prose while keeping irreducible semantic items
        self.paths.checklist_file.write_text(
            "# Checklist\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **响应校验**：统一用 Zod `safeParse` 转结构化业务错。\n",
            encoding="utf-8",
        )
        clean_lines, clean_proposals = health.audit_file_budgets(self.paths, now=now)
        self.assertTrue(any("已核验 `3` 项现役门禁，清单零重复交税（OK）" in ln for ln in clean_lines))
        self.assertEqual(clean_proposals, [])

    def test_gate_graduation_warns_on_missing_file_and_regex_mismatch(self) -> None:
        now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        fe = self._populate_active_frontend_gates()
        (fe / "src/services/api/transport/http-transport.test.ts").unlink()
        (fe / "eslint.config.mjs").write_text('"app/runtime-public-env": "warn",\n', encoding="utf-8")
        self.paths.checklist_file.write_text(
            "# Checklist\n"
            "- [ ] `[last:2026-12-04 | hits:1]` **`Retry-After` 封顶**：`parseRetryAfter` 先 trim()。\n",
            encoding="utf-8",
        )
        lines, proposals = health.audit_file_budgets(self.paths, now=now)
        self.assertTrue(any("门禁退化" in ln and "门禁文件缺失" in ln and "门禁正则失配" in ln for ln in lines))
        self.assertTrue(any("[L2] 已毕业代码门禁退化告警" in p for p in proposals))
        self.assertFalse(any("建议从 review-checklist 毕业销账" in p for p in proposals))

    def test_gate_graduation_symlink_safety(self) -> None:
        fe = self._populate_active_frontend_gates()
        outside = Path(self.tmp.name).resolve() / "outside-secret.txt"
        outside.write_text(
            '"no-restricted-syntax": ["error", { selector: "JSXAttribute[name.name=\'title\']" }],\n'
            '"app/runtime-public-env": "error",\n',
            encoding="utf-8",
        )
        real_cl = self.ws / "agent-ops" / "config" / "review-checklist.md"
        real_cl.parent.mkdir(parents=True)
        real_cl.write_text("- [ ] `[last:2026-12-04 | hits:1]` **零原生 `title`**：测试软链。\n", encoding="utf-8")
        ws_cfg = self.ws / "config"
        ws_cfg.mkdir(parents=True, exist_ok=True)
        (ws_cfg / "review-checklist.md").symlink_to(real_cl)
        ws_only_paths = WorkspacePaths(self.ws, self.ws / "no-pkg", self.home)
        g_lines, g_props = health.audit_graduated_gate_prose(ws_only_paths, rules=SAMPLE_GATE_RULES)
        self.assertTrue(any("建议从 review-checklist 毕业销账" in ln for ln in g_lines))
        self.assertEqual(len(g_props), 1)

        eslint_fp = fe / "eslint.config.mjs"
        eslint_fp.unlink()
        eslint_fp.symlink_to(outside)
        esc_lines, esc_props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
        self.assertTrue(any("门禁文件非常规或越界软链" in ln for ln in esc_lines))
        self.assertTrue(any("[L2] 已毕业代码门禁退化告警" in p for p in esc_props))

        (ws_cfg / "review-checklist.md").unlink()
        outside_cl = Path(self.tmp.name).resolve() / "outside-checklist.md"
        outside_cl.write_text("- [ ] `[last:2026-12-04 | hits:1]` **零原生 `title`**：外部文件。\n", encoding="utf-8")
        (ws_cfg / "review-checklist.md").symlink_to(outside_cl)
        eslint_fp.unlink()
        eslint_fp.write_text(outside.read_text(encoding="utf-8"), encoding="utf-8")
        safe_lines, safe_props = health.audit_graduated_gate_prose(ws_only_paths, rules=SAMPLE_GATE_RULES)
        self.assertEqual(safe_props, [])
        self.assertTrue(any("清单零重复交税（OK）" in ln for ln in safe_lines))

    def test_gate_graduation_rejects_comments_eslint_off_override_and_skipped_tests(self) -> None:
        fe = self._populate_active_frontend_gates()

        (fe / "eslint.config.mjs").write_text(
            'const glob = "public/vendor/**";\n'
            '/* "no-restricted-syntax": ["error", { selector: "JSXAttribute[name.name=\'title\']" }], */\n'
            '// "app/runtime-public-env": "error",\n',
            encoding="utf-8",
        )
        c_lines, c_props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
        self.assertTrue(any("门禁退化" in ln for ln in c_lines))
        self.assertTrue(any("native-title-tooltip" in p and "runtime-public-env" in p for p in c_props))

        (fe / "eslint.config.mjs").write_text(
            '"no-restricted-syntax": ["error", { selector: "JSXAttribute[name.name=\'title\']" }],\n'
            '"app/runtime-public-env": "error",\n'
            '"app/runtime-public-env": "off",\n',
            encoding="utf-8",
        )
        off_lines, off_props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
        self.assertTrue(any("门禁退化" in ln and "off/warn/0" in ln for ln in off_lines))
        self.assertEqual(len(off_props), 1)

        (fe / "eslint.config.mjs").write_text(
            '"no-restricted-syntax": ["error", { selector: "JSXOpeningElement[name.name=/^[a-z]/] > JSXAttribute[name.name=\'title\']" }],\n'
            '"app/runtime-public-env": "error",\n',
            encoding="utf-8",
        )

        for bad_test in (
            'it("trim", () => { expect(parseRetryAfter("  ")).toBeUndefined(); });\n'
            'it.skip("并发 GET 后到的成功响应立即解除同端点冷却", () => {});\n',
            'describe.skip("GET 端点冷却", () => {\n'
            '  it("trim", () => { expect(parseRetryAfter("  ")).toBeUndefined(); });\n'
            '  it("并发 GET 后到的成功响应立即解除同端点冷却", () => {});\n'
            '});\n',
            'it("trim", () => { expect(parseRetryAfter("  ")).toBeUndefined(); });\n'
            'xit("并发 GET 后到的成功响应立即解除同端点冷却", () => {});\n',
        ):
            with self.subTest(bad_test=bad_test[:40]):
                (fe / "src/services/api/transport/http-transport.test.ts").write_text(bad_test, encoding="utf-8")
                s_lines, s_props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
                self.assertTrue(any("门禁退化" in ln and "api-retry-after-cooldown" in ln for ln in s_lines))
                self.assertEqual(len(s_props), 1)

    def test_gate_graduation_prose_scope_precision_and_real_checklist_clean(self) -> None:
        from agent_ops.paths import PACKAGE_ROOT

        self._populate_active_frontend_gates()
        real_cl = (PACKAGE_ROOT / "config" / "review-checklist.md").read_text(encoding="utf-8")
        self.paths.checklist_file.write_text(real_cl, encoding="utf-8")
        lines, props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
        self.assertEqual(props, [])
        self.assertTrue(any("已核验 `3` 项现役门禁，清单零重复交税（OK）" in ln for ln in lines))

        self.assertEqual(
            [r.rule_id for r in health.find_active_graduated_gate_hits("**`Retry-After` 封顶**：上限 60s", self.paths, rules=SAMPLE_GATE_RULES)],
            ["api-retry-after-cooldown"],
        )
        self.assertEqual(
            [r.rule_id for r in health.find_active_graduated_gate_hits("禁止直读 `process.env.NEXT_PUBLIC_*`，统一用 `publicEnv`", self.paths, rules=SAMPLE_GATE_RULES)],
            ["runtime-public-env"],
        )
        for uncovered in (
            "自定义组件/`Link` 禁透传原生 `title` 属性，统一走 `<AppTooltip>`",
            "非 `http-transport` 客户端须设 `Retry-After` 封顶",
            "单测修改 `process.env.NEXT_PUBLIC_API_BASE_URL` 后须在 afterEach 还原",
        ):
            with self.subTest(uncovered=uncovered):
                self.assertEqual(health.find_active_graduated_gate_hits(uncovered, self.paths, rules=SAMPLE_GATE_RULES), [])

    def test_gate_graduation_prefers_origin_main_over_dirty_feature_branch(self) -> None:
        fe = self._populate_active_frontend_gates()
        import shutil

        shutil.rmtree(fe / ".git")
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-b", "main", str(fe)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "add", "."], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "commit", "-m", "baseline"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, capture_output=True, env=env)

        subprocess.run(["git", "-C", str(fe), "checkout", "-b", "feat/old-branch"], check=True, capture_output=True, env=env)
        (fe / "eslint.config.mjs").write_text("export default [];\n", encoding="utf-8")

        lines, props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
        self.assertEqual(props, [])
        self.assertTrue(any("已核验 `3` 项现役门禁，清单零重复交税（OK）" in ln for ln in lines))

        subprocess.run(["git", "-C", str(fe), "checkout", "-f", "main"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "rm", "eslint.config.mjs"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "commit", "-m", "drop eslint"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(fe), "checkout", "-f", "feat/old-branch"], check=True, capture_output=True, env=env)
        self._populate_active_frontend_gates()
        del_lines, del_props = health.audit_graduated_gate_prose(self.paths, rules=SAMPLE_GATE_RULES)
        self.assertTrue(any("门禁退化" in ln and "门禁文件缺失" in ln for ln in del_lines))
        self.assertEqual(len(del_props), 1)


if __name__ == "__main__":
    unittest.main()
