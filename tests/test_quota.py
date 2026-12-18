"""Unit tests for multi-engine quota routing (deterministic simulation, zero network)."""

from __future__ import annotations

import io
import json
import os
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

from agent_ops import quota  # noqa: E402
from agent_ops.quota import claude as quota_claude, engines as quota_engines  # noqa: E402


TEMPLATE_CONFIG = str(SRC_DIR / "agent_ops" / "config" / "agent-routing.example.json")


class QuotaRoutingTests(unittest.TestCase):
    def _run_quota(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        full_argv = ["--config", TEMPLATE_CONFIG, *argv] if "--config" not in argv else argv
        with redirect_stdout(buf):
            rc = quota.main(full_argv)
        return rc, buf.getvalue()

    def test_two_alive_missing_claude_picks_cross_vendor_reviewer(self) -> None:
        rc, out = self._run_quota([
            "--simulate-state", "claude=RED,codex=75,antigravity=36",
            "--pick", "T2", "--format", "json",
        ])
        self.assertEqual(rc, 0)
        coder = json.loads(out)
        self.assertEqual(coder["agent"], "codex")

        rc2, out2 = self._run_quota([
            "--simulate-state", "claude=RED,codex=75,antigravity=36",
            "--pick", "T4", "--exclude", coder["agent"], "--format", "json",
        ])
        self.assertEqual(rc2, 0)
        reviewer = json.loads(out2)
        self.assertEqual(reviewer["agent"], "antigravity")
        self.assertNotEqual(reviewer["agent"], coder["agent"])

    def test_one_alive_yellow_freezes_coding(self) -> None:
        rc, out = self._run_quota([
            "--simulate-state", "claude=RED,codex=RED,antigravity=18",
            "--pick", "T2", "--format", "json",
        ])
        self.assertEqual(rc, 2)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["topology"], "1-alive")

    def test_all_red_fails_require_any_green(self) -> None:
        rc, out = self._run_quota([
            "--simulate-state", "claude=RED,codex=RED,antigravity=RED",
            "--require-any-green", "--json",
        ])
        self.assertEqual(rc, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["topology"], "0-alive")

    def test_three_alive_green_passes_coding_ready(self) -> None:
        rc, out = self._run_quota([
            "--simulate-state", "claude=GREEN,codex=80,antigravity=50",
            "--require-coding-ready", "--json",
        ])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["topology"], "3-alive")


class ClaudeProbeAndRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.projects_dir = self.root / "claude_projects"
        self.projects_dir.mkdir(parents=True)
        self.snap_path = self.root / "claude-rate-limits.json"
        self.cd_path = self.root / "agent-quota-cooldown.json"
        self.now_ts = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        # Host-independent by default: these tests never consult the real Orca account list.
        orca_patch = mock.patch("agent_ops.quota.engines._orca_rate_limits", return_value=None)
        orca_patch.start()
        self.addCleanup(orca_patch.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_jsonl(self, name: str, events: list[dict]) -> Path:
        fp = self.projects_dir / "proj" / f"{name}.jsonl"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return fp

    def test_snapshot_99_used_maps_to_1_percent_remaining_red(self) -> None:
        resets = self.now_ts + 3600 * 15
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 60,
                "five_hour_used_pct": 12.0,
                "five_hour_resets_at": self.now_ts + 7200,
                "seven_day_used_pct": 99.0,
                "seven_day_resets_at": resets,
            }),
            encoding="utf-8",
        )
        res = quota.probe_claude(
            self.now_ts,
            green_min=25.0,
            yellow_min=10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res["status"], "RED")
        self.assertEqual(res["remaining_percent"], 1.0)
        self.assertEqual(res["resets_at"], resets)
        self.assertIn("used->remaining", res["note"])
        self.assertIn("7d used 99.0% -> remaining 1.0%", res["note"])
        self.assertEqual(res["windows"]["seven_day"]["used_percent"], 99.0)
        self.assertEqual(res["windows"]["seven_day"]["remaining_percent"], 1.0)

    def test_snapshot_yellow_and_green_and_expired_reset_window(self) -> None:
        # 85% used -> 15% remaining -> YELLOW
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 30,
                "seven_day_used_pct": 85.0,
                "seven_day_resets_at": self.now_ts + 86400,
            }),
            encoding="utf-8",
        )
        res_y = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res_y["status"], "YELLOW")
        self.assertEqual(res_y["remaining_percent"], 15.0)

        # Past resets_at -> window reset passed -> 100.0% remaining -> GREEN
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 7200,
                "seven_day_used_pct": 99.0,
                "seven_day_resets_at": self.now_ts - 60,
            }),
            encoding="utf-8",
        )
        res_g = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res_g["status"], "GREEN")
        self.assertEqual(res_g["remaining_percent"], 100.0)
        self.assertTrue(res_g["windows"]["seven_day"]["window_reset_passed"])
        self.assertIsNone(res_g["resets_at"])

    def test_synthetic_assistant_message_does_not_clear_429_cooldown(self) -> None:
        rej_ts = datetime.fromtimestamp(self.now_ts - 300, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        syn_ts = datetime.fromtimestamp(self.now_ts - 100, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        reset_epoch = self.now_ts + 3600 * 10
        self._write_jsonl("sess1", [
            {
                "type": "system",
                "timestamp": rej_ts,
                "quotaLimits": {"status": "rejected", "resetsAt": reset_epoch, "rateLimitType": "seven_day"},
                "apiErrorParams": {"plan_limit_line": "You've hit your weekly limit"},
            },
            {
                "type": "assistant",
                "timestamp": syn_ts,
                "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "rate limited"}]},
            },
        ])
        # Even if a snapshot exists, active 429 cooldown must win and NOT be cleared by <synthetic>
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 600,
                "seven_day_used_pct": 20.0,
                "seven_day_resets_at": reset_epoch,
            }),
            encoding="utf-8",
        )
        res = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res["status"], "RED")
        self.assertEqual(res["remaining_percent"], 0.0)
        self.assertIn("cooldown", res["windows"])

    def test_real_assistant_message_after_rejection_clears_stale_429(self) -> None:
        rej_ts = datetime.fromtimestamp(self.now_ts - 300, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        ok_ts = datetime.fromtimestamp(self.now_ts - 60, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        reset_epoch = self.now_ts + 3600 * 10
        self._write_jsonl("sess2", [
            {
                "type": "system",
                "timestamp": rej_ts,
                "quotaLimits": {"status": "rejected", "resetsAt": reset_epoch, "rateLimitType": "seven_day"},
            },
            {
                "type": "assistant",
                "timestamp": ok_ts,
                "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "ok"}]},
            },
        ])
        res = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res["status"], "GREEN")
        self.assertIsNone(res["remaining_percent"])
        self.assertIn("无实时百分比快照", res["note"])
        self.assertIn("勿当满血连续派重 Opus", res["note"])

    def test_record_claude_cli_atomic_write_merge_validation_and_cooldown(self) -> None:
        reset_7d = "2026-12-07T03:00:00Z"
        reset_5h = "2026-12-06T17:00:00Z"

        # 1. Write 7d=99% used
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = quota.cmd_record_claude(
                ["--seven-day-used", "99", "--seven-day-resets-at", reset_7d, "--json"],
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["used_to_remaining"]["seven_day"]["used_percent"], 99.0)
        self.assertEqual(out["used_to_remaining"]["seven_day"]["remaining_percent"], 1.0)

        # 2. Update 5h=15% used -> must preserve unexpired 7d=99%
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = quota.cmd_record_claude(
                ["--five-hour-used", "15", "--five-hour-resets-at", reset_5h, "--json"],
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        self.assertEqual(rc2, 0)
        saved = json.loads(self.snap_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["seven_day_used_pct"], 99.0)
        self.assertEqual(saved["five_hour_used_pct"], 15.0)
        # Ensure zero credential fields exist
        for forbidden in ("token", "cookie", "authorization", "secret", "password"):
            self.assertNotIn(forbidden, json.dumps(saved).lower())

        # 3. Record cooldown and then clear cooldown
        with redirect_stdout(io.StringIO()):
            rc3 = quota.cmd_record_claude(
                ["--cooldown-until", reset_7d, "--cooldown-reason", "weekly limit", "--json"],
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        self.assertEqual(rc3, 0)
        cds = quota.load_local_cooldowns(self.now_ts, cooldown_path=self.cd_path)
        self.assertIn("claude", cds)
        self.assertEqual(cds["claude"]["reason"], "weekly limit")

        with redirect_stdout(io.StringIO()):
            rc4 = quota.cmd_record_claude(
                ["--clear-cooldown", "--json"],
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        self.assertEqual(rc4, 0)
        self.assertEqual(quota.load_local_cooldowns(self.now_ts, cooldown_path=self.cd_path), {})

        # 4. Reject invalid percentages (>100, <0, NaN)
        for bad in ("101", "-1", "nan"):
            with redirect_stderr(io.StringIO()):
                rc_bad = quota.cmd_record_claude(
                    ["--seven-day-used", bad],
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                )
            self.assertEqual(rc_bad, 2)

        # 5. Reject millisecond epoch timestamps & past cooldown & mutually exclusive flags
        for argv in (
            ["--observed-at", "1796558400000", "--seven-day-used", "50"],
            ["--cooldown-until", "1796558400000"],
            ["--cooldown-until", "2026-12-06T11:00:00Z"],
            ["--cooldown-until", reset_7d, "--clear-cooldown"],
            ["--seven-day-used", "inf"],
        ):
            with redirect_stderr(io.StringIO()):
                rc_err = quota.cmd_record_claude(
                    argv,
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                )
            self.assertEqual(rc_err, 2, argv)

    @staticmethod
    def _rate_limit_line(info: dict) -> str:
        return json.dumps({"type": "rate_limit_event", "rate_limit_info": info})

    def test_parse_claude_rate_limit_events_maps_utilization_fraction_to_used_pct(self) -> None:
        reset_7d = self.now_ts + 3 * 86400
        reset_5h = self.now_ts + 3600
        stream = "\n".join([
            '{"type":"system","subtype":"init","note":"mentions rate_limit_event but is not one"}',
            "not json at all rate_limit_event",
            self._rate_limit_line({
                "status": "allowed_warning",
                "rateLimitType": "seven_day",
                "utilization": 0.2,
                "resetsAt": reset_7d,
                "unifiedWindows": {"seven_day": {"utilization": 0.2, "resetsAt": reset_7d, "status": "allowed"}},
            }),
            # Later event overrides the earlier one and adds the 5h window; unknown windows are ignored.
            self._rate_limit_line({
                "status": "allowed_warning",
                "rateLimitType": "seven_day",
                "utilization": 0.49,
                "resetsAt": reset_7d,
                "unifiedWindows": {
                    "seven_day": {"utilization": 0.49, "resetsAt": reset_7d, "status": "allowed"},
                    "five_hour": {"utilization": 0.123, "resetsAt": reset_5h, "status": "allowed"},
                    "seven_day_other": {"utilization": 0.99, "resetsAt": reset_7d, "status": "allowed"},
                },
            }),
            '{"type":"result","subtype":"success"}',
        ])
        parsed = quota.parse_claude_rate_limit_events(stream)
        windows = parsed["windows"]
        self.assertEqual(parsed["events"], 2)
        self.assertFalse(parsed["completed"])  # result line lacks is_error=false
        self.assertIsNone(parsed["cooldown"])
        self.assertEqual(set(windows), {"seven_day", "five_hour"})
        self.assertEqual(windows["seven_day"], {"used_pct": 49.0, "resets_at": reset_7d, "rejected": False})
        self.assertEqual(windows["five_hour"], {"used_pct": 12.3, "resets_at": reset_5h, "rejected": False})

    def test_parse_claude_rate_limit_events_rejected_overflow_and_malformed_values(self) -> None:
        reset = self.now_ts + 7200
        # Top-level fallback when unifiedWindows is absent; rejected => 100% used even without utilization.
        rejected = quota.parse_claude_rate_limit_events(
            self._rate_limit_line({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset})
        )
        self.assertEqual(
            rejected["windows"], {"five_hour": {"used_pct": 100.0, "resets_at": reset, "rejected": True}}
        )
        self.assertIsNone(rejected["cooldown"])
        # Over-100% utilization is clamped; millisecond/invalid reset is dropped but the window is kept.
        clamped = quota.parse_claude_rate_limit_events(
            self._rate_limit_line({
                "unifiedWindows": {"seven_day": {"utilization": 1.7, "resetsAt": "soon", "status": "allowed"}},
            })
        )
        self.assertEqual(
            clamped["windows"], {"seven_day": {"used_pct": 100.0, "resets_at": None, "rejected": False}}
        )
        # Malformed utilization values never produce a window.
        for bad in (True, "0.5", None, float("nan"), -0.1):
            payload = {"type": "rate_limit_event",
                       "rate_limit_info": {"unifiedWindows": {"seven_day": {"utilization": bad, "status": "allowed"}}}}
            self.assertEqual(quota.parse_claude_rate_limit_events(json.dumps(payload))["windows"], {}, bad)
        empty = quota.parse_claude_rate_limit_events("")
        self.assertEqual(empty, {"windows": {}, "cooldown": None, "events": 0, "completed": False})
        malformed = quota.parse_claude_rate_limit_events('{"type":"rate_limit_event","rate_limit_info":"oops"}')
        self.assertEqual((malformed["windows"], malformed["events"]), ({}, 0))

    def test_parse_claude_top_level_rejection_overrides_allowed_subwindow_and_other_limits_cool_down(self) -> None:
        reset = self.now_ts + 5 * 3600
        # The request itself was rejected on the weekly limit while the sub-window still says allowed 80%.
        conflict = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "rejected",
            "rateLimitType": "seven_day",
            "resetsAt": reset,
            "unifiedWindows": {
                "seven_day": {"utilization": 0.8, "resetsAt": reset, "status": "allowed"},
                "five_hour": {"utilization": 0.1, "resetsAt": reset, "status": "allowed"},
            },
        }))
        self.assertEqual(conflict["windows"]["seven_day"], {"used_pct": 100.0, "resets_at": reset, "rejected": True})
        self.assertEqual(conflict["windows"]["five_hour"], {"used_pct": 10.0, "resets_at": reset, "rejected": False})
        self.assertIsNone(conflict["cooldown"])

        # Field-level merge: a rejection whose reset time only appears in the sub-window keeps it...
        sub_only_reset = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "rejected",
            "rateLimitType": "five_hour",
            "unifiedWindows": {"five_hour": {"utilization": 0.97, "resetsAt": reset, "status": "allowed"}},
        }))
        self.assertEqual(
            sub_only_reset["windows"]["five_hour"], {"used_pct": 100.0, "resets_at": reset, "rejected": True}
        )
        # ...and a sub-window lacking utilization / reset falls back to the top-level figures.
        top_fallback = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "allowed_warning",
            "rateLimitType": "seven_day",
            "utilization": 0.66,
            "resetsAt": reset,
            "unifiedWindows": {"seven_day": {"status": "allowed", "utilization": None}},
        }))
        self.assertEqual(
            top_fallback["windows"]["seven_day"], {"used_pct": 66.0, "resets_at": reset, "rejected": False}
        )
        # Malformed sub-window values never displace valid top-level ones (validated before merging).
        junk_sub = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "rejected", "rateLimitType": "seven_day", "utilization": 0.98, "resetsAt": reset,
            "unifiedWindows": {"seven_day": {"utilization": "high", "resetsAt": reset * 1000, "status": 7}},
        }))
        self.assertEqual(junk_sub["windows"]["seven_day"], {"used_pct": 100.0, "resets_at": reset, "rejected": True})
        junk_sub_allowed = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.31, "resetsAt": reset,
            "unifiedWindows": {"five_hour": {"utilization": -1, "resetsAt": "", "status": "allowed"}},
        }))
        self.assertEqual(
            junk_sub_allowed["windows"]["five_hour"], {"used_pct": 31.0, "resets_at": reset, "rejected": False}
        )
        # A rejection by another limit takes its reset time from the same-named sub-window when the
        # top level has none.
        other_sub_reset = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "rejected", "rateLimitType": "seven_day_opus",
            "unifiedWindows": {"seven_day_opus": {"utilization": 1.0, "resetsAt": reset, "status": "rejected"}},
        }))
        self.assertEqual(other_sub_reset["cooldown"], {"resets_at": reset, "type": "seven_day_opus"})
        self.assertEqual(other_sub_reset["windows"], {})

        # A later request that was let through supersedes earlier rejections, even when it carries
        # no figures for the windows that were rejected before.
        recovered = quota.parse_claude_rate_limit_events("\n".join([
            self._rate_limit_line({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset}),
            self._rate_limit_line({"status": "rejected", "rateLimitType": "seven_day", "resetsAt": reset}),
            self._rate_limit_line({
                "status": "allowed", "rateLimitType": "seven_day",
                "unifiedWindows": {"seven_day": {"utilization": 0.2, "resetsAt": reset, "status": "allowed"}},
            }),
        ]))
        self.assertEqual(recovered["windows"], {"seven_day": {"used_pct": 20.0, "resets_at": reset, "rejected": False}})
        # ...while a still-rejected follow-up keeps the non-rejected figures it does not contradict.
        still_rejected = quota.parse_claude_rate_limit_events("\n".join([
            self._rate_limit_line({"unifiedWindows": {"seven_day": {"utilization": 0.4, "resetsAt": reset, "status": "allowed"}}}),
            self._rate_limit_line({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset}),
        ]))
        self.assertEqual(still_rejected["windows"]["seven_day"]["used_pct"], 40.0)
        self.assertEqual(still_rejected["windows"]["five_hour"], {"used_pct": 100.0, "resets_at": reset, "rejected": True})

        # The sub-window's own figures win over the top-level ones when both are present.
        sub_wins = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "allowed", "rateLimitType": "seven_day", "utilization": 0.1, "resetsAt": reset + 1,
            "unifiedWindows": {"seven_day": {"utilization": 0.9, "resetsAt": reset, "status": "allowed"}},
        }))
        self.assertEqual(sub_wins["windows"]["seven_day"], {"used_pct": 90.0, "resets_at": reset, "rejected": False})

        # Rejected by a limit that is neither 5h nor 7d: windows stay as reported, a cooldown is raised.
        other = quota.parse_claude_rate_limit_events(self._rate_limit_line({
            "status": "rejected",
            "rateLimitType": "Seven-Day Opus!",
            "resetsAt": reset,
            "unifiedWindows": {"seven_day": {"utilization": 0.3, "resetsAt": reset, "status": "allowed"}},
        }))
        self.assertEqual(other["windows"]["seven_day"]["used_pct"], 30.0)
        self.assertEqual(other["cooldown"], {"resets_at": reset, "type": "sevendayopus"})

        # A later non-rejected event clears the cooldown raised by an earlier one; result marks completion.
        cleared = quota.parse_claude_rate_limit_events("\n".join([
            self._rate_limit_line({"status": "rejected", "rateLimitType": "overage", "resetsAt": reset}),
            self._rate_limit_line({"status": "allowed", "rateLimitType": "seven_day"}),
            json.dumps({"type": "result", "subtype": "success", "is_error": False}),
        ]))
        self.assertIsNone(cleared["cooldown"])
        self.assertEqual((cleared["windows"], cleared["events"], cleared["completed"]), ({}, 2, True))

    def test_refresh_claude_writes_snapshot_that_probe_reads_as_used_to_remaining(self) -> None:
        reset_7d = self.now_ts + 2 * 86400
        seen_timeouts: list[float] = []

        def fake_runner(timeout_s: float) -> tuple[int, str]:
            seen_timeouts.append(timeout_s)
            return 0, self._rate_limit_line({
                "status": "allowed_warning",
                "rateLimitType": "seven_day",
                "utilization": 0.91,
                "resetsAt": reset_7d,
                "unifiedWindows": {"seven_day": {"utilization": 0.91, "resetsAt": reset_7d, "status": "allowed"}},
            })

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = quota.cmd_refresh_claude(
                ["--timeout", "7", "--json"],
                runner=fake_runner,
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(seen_timeouts, [7.0])
        out = json.loads(buf.getvalue())
        self.assertEqual(out["used_to_remaining"]["seven_day"]["remaining_percent"], 9.0)
        saved = json.loads(self.snap_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["source"], "claude_headless_probe")
        self.assertEqual(saved["seven_day_used_pct"], 91.0)
        self.assertEqual(saved["seven_day_resets_at"], reset_7d)
        self.assertNotIn("five_hour_used_pct", saved)
        self.assertFalse(self.cd_path.exists())
        for forbidden in ("token", "cookie", "authorization", "secret", "password"):
            self.assertNotIn(forbidden, json.dumps(saved).lower())

        res = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res["status"], "RED")
        self.assertEqual(res["remaining_percent"], 9.0)
        self.assertIn("7d used 91.0% -> remaining 9.0%", res["note"])

    def test_refresh_claude_without_usable_event_fails_and_keeps_existing_snapshot(self) -> None:
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 60,
                "seven_day_used_pct": 30.0,
                "seven_day_resets_at": self.now_ts + 86400,
            }),
            encoding="utf-8",
        )
        before = self.snap_path.read_text(encoding="utf-8")
        for rc_in, stdout in ((127, ""), (124, "partial garbage"), (0, '{"type":"result","subtype":"success"}')):
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = quota.cmd_refresh_claude(
                    [],
                    runner=lambda _t, rc_in=rc_in, stdout=stdout: (rc_in, stdout),
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                )
            self.assertEqual(rc, 1)
            self.assertRegex(err.getvalue(), r"^Error: ")
            self.assertIn(f"exit={rc_in}", err.getvalue())
            self.assertEqual(self.snap_path.read_text(encoding="utf-8"), before)

        # A healthy turn that simply reports no percentage is not a failure: exit 0, no "Error:", snapshot kept.
        healthy = "\n".join([
            self._rate_limit_line({"status": "allowed", "rateLimitType": "five_hour"}),
            json.dumps({"type": "result", "subtype": "success", "is_error": False}),
        ])
        for extra, expect_json in (([], False), (["--json"], True)):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc_ok = quota.cmd_refresh_claude(
                    extra,
                    runner=lambda _t: (0, healthy),
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(err_buf.getvalue(), "")
            self.assertNotRegex(out_buf.getvalue(), r"(?m)^\s*Error:")
            if expect_json:
                self.assertEqual(json.loads(out_buf.getvalue())["updated"], False)
            self.assertEqual(self.snap_path.read_text(encoding="utf-8"), before)
        # Same output but a non-zero exit is still a failure.
        with redirect_stderr(io.StringIO()) as err_nz, redirect_stdout(io.StringIO()):
            self.assertEqual(
                quota.cmd_refresh_claude([], runner=lambda _t: (1, healthy), snapshot_path=self.snap_path,
                                         cooldown_path=self.cd_path, now_ts=self.now_ts),
                1,
            )
        self.assertRegex(err_nz.getvalue(), r"^Error: ")

        def boom(_t: float) -> tuple[int, str]:
            raise RuntimeError("probe exploded")

        with redirect_stderr(io.StringIO()) as err_boom:
            self.assertEqual(
                quota.cmd_refresh_claude([], runner=boom, snapshot_path=self.snap_path,
                                         cooldown_path=self.cd_path, now_ts=self.now_ts),
                1,
            )
        self.assertRegex(err_boom.getvalue(), r"^Error: .*RuntimeError")
        self.assertEqual(self.snap_path.read_text(encoding="utf-8"), before)

        for bad_timeout in ("0", "-5", "nan", "inf"):
            with redirect_stderr(io.StringIO()):
                rc_bad = quota.cmd_refresh_claude(
                    ["--timeout", bad_timeout],
                    runner=lambda _t: (0, ""),
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                )
            self.assertEqual(rc_bad, 2, bad_timeout)

    def test_refresh_claude_keeps_unexpired_window_missing_from_probe_and_main_dispatches(self) -> None:
        reset_5h = self.now_ts + 3600
        reset_7d = self.now_ts + 86400
        with redirect_stdout(io.StringIO()):
            quota.cmd_record_claude(
                ["--five-hour-used", "40", "--five-hour-resets-at", str(reset_5h)],
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        line = self._rate_limit_line({
            "unifiedWindows": {"seven_day": {"utilization": 0.5, "resetsAt": reset_7d, "status": "allowed"}},
        })
        with redirect_stdout(io.StringIO()):
            rc = quota.cmd_refresh_claude(
                [],
                runner=lambda _t: (0, line),
                snapshot_path=self.snap_path,
                cooldown_path=self.cd_path,
                now_ts=self.now_ts,
            )
        self.assertEqual(rc, 0)
        saved = json.loads(self.snap_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["five_hour_used_pct"], 40.0)
        self.assertEqual(saved["seven_day_used_pct"], 50.0)

        with mock.patch.object(quota, "cmd_refresh_claude", return_value=0) as patched:
            self.assertEqual(quota.main(["refresh-claude", "--json"]), 0)
        patched.assert_called_once_with(["--json"])

    def test_refresh_claude_rejections_write_red_state_or_fail_loudly(self) -> None:
        reset = self.now_ts + 6 * 3600
        other_limit = self._rate_limit_line({"status": "rejected", "rateLimitType": "seven_day_opus", "resetsAt": reset})
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = quota.cmd_refresh_claude(
                [], runner=lambda _t: (1, other_limit),
                snapshot_path=self.snap_path, cooldown_path=self.cd_path, now_ts=self.now_ts,
            )
        self.assertEqual(rc, 0)
        self.assertFalse(self.snap_path.exists())
        cds = quota.load_local_cooldowns(self.now_ts, cooldown_path=self.cd_path)
        self.assertEqual(cds["claude"]["resets_at"], reset)
        self.assertIn("seven_day_opus", cds["claude"]["reason"])
        probes = {"claude": quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                               claude_projects_dir=self.projects_dir)}
        quota.apply_local_cooldowns(probes, cds)
        self.assertEqual(probes["claude"]["status"], "RED")

        # Weekly rejection whose sub-window still claims "allowed 80%" must land as 0% remaining.
        weekly = self._rate_limit_line({
            "status": "rejected", "rateLimitType": "seven_day", "resetsAt": reset,
            "unifiedWindows": {"seven_day": {"utilization": 0.8, "resetsAt": reset, "status": "allowed"}},
        })
        self.cd_path.unlink()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                quota.cmd_refresh_claude([], runner=lambda _t: (1, weekly), snapshot_path=self.snap_path,
                                         cooldown_path=self.cd_path, now_ts=self.now_ts),
                0,
            )
        res = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                 claude_projects_dir=self.projects_dir)
        self.assertEqual((res["status"], res["remaining_percent"]), ("RED", 0.0))

        # Any rejection without a reset time still in the future must write NOTHING and fail loudly:
        # recorded with a missing or past reset it would read back as "reset passed, 100% remaining".
        self.snap_path.unlink()
        low_7d = {"seven_day": {"utilization": 0.2, "resetsAt": reset, "status": "allowed"}}
        unusable_cases = (
            ("other limit, no reset", {"status": "rejected", "rateLimitType": "overage"}),
            ("other limit, past reset, healthy 7d window alongside",
             {"status": "rejected", "rateLimitType": "overage", "resetsAt": self.now_ts - 5, "unifiedWindows": low_7d}),
            ("weekly rejected, reset exactly now",
             {"status": "rejected", "rateLimitType": "seven_day", "resetsAt": self.now_ts}),
            ("weekly rejected, reset in the past",
             {"status": "rejected", "rateLimitType": "seven_day", "resetsAt": self.now_ts - 3,
              "unifiedWindows": {"seven_day": {"utilization": 0.8, "resetsAt": self.now_ts - 3, "status": "allowed"}}}),
            ("weekly rejected, no reset at all", {"status": "rejected", "rateLimitType": "seven_day"}),
            ("5h rejected with past reset next to a healthy 7d window",
             {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": self.now_ts - 1, "unifiedWindows": low_7d}),
        )
        for label, info in unusable_cases:
            for extra in ([], ["--json"]):
                out_buf, err = io.StringIO(), io.StringIO()
                with redirect_stderr(err), redirect_stdout(out_buf):
                    rc_fail = quota.cmd_refresh_claude(
                        extra, runner=lambda _t, info=info: (1, self._rate_limit_line(info)),
                        snapshot_path=self.snap_path, cooldown_path=self.cd_path, now_ts=self.now_ts,
                    )
                self.assertEqual(rc_fail, 1, label)
                self.assertRegex(err.getvalue(), r"(?m)^Error: .*被限流", label)
                self.assertEqual(out_buf.getvalue(), "", label)
                self.assertFalse(self.snap_path.exists(), label)
                self.assertFalse(self.cd_path.exists(), label)
        res_after = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                       claude_projects_dir=self.projects_dir)
        self.assertIsNone(res_after["remaining_percent"])
        self.assertIn("无实时百分比快照", res_after["note"])

    def test_refresh_claude_skips_non_rejected_window_whose_reset_already_passed(self) -> None:
        future = self.now_ts + 86400
        healthy_tail = json.dumps({"type": "result", "subtype": "success", "is_error": False})
        # 5h figure describes a window that has already reset: skipped; the live 7d window is still written.
        mixed = self._rate_limit_line({"unifiedWindows": {
            "five_hour": {"utilization": 0.95, "resetsAt": self.now_ts - 30, "status": "allowed"},
            "seven_day": {"utilization": 0.4, "resetsAt": future, "status": "allowed"},
        }})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                quota.cmd_refresh_claude([], runner=lambda _t: (0, mixed), snapshot_path=self.snap_path,
                                         cooldown_path=self.cd_path, now_ts=self.now_ts),
                0,
            )
        saved = json.loads(self.snap_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["seven_day_used_pct"], 40.0)
        self.assertNotIn("five_hour_used_pct", saved)
        self.assertNotIn("five_hour_resets_at", saved)

        # Only an expired window reported: nothing to write; a completed turn is not an error.
        before = self.snap_path.read_text(encoding="utf-8")
        stale_only = self._rate_limit_line({"unifiedWindows": {
            "seven_day": {"utilization": 0.99, "resetsAt": self.now_ts, "status": "allowed"},
        }})
        out_buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err):
            rc = quota.cmd_refresh_claude([], runner=lambda _t: (0, stale_only + "\n" + healthy_tail),
                                          snapshot_path=self.snap_path, cooldown_path=self.cd_path,
                                          now_ts=self.now_ts)
        self.assertEqual((rc, err.getvalue()), (0, ""))
        self.assertIn("快照保持不变", out_buf.getvalue())
        self.assertEqual(self.snap_path.read_text(encoding="utf-8"), before)
        res = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                 claude_projects_dir=self.projects_dir)
        self.assertEqual(res["remaining_percent"], 60.0)

    def test_refresh_claude_samples_clock_after_the_probe_returns(self) -> None:
        # Reset time lies 1s ahead when the probe starts but is already past once it returns.
        clock = {"t": 1_800_000_000.0}
        reset = clock["t"] + 1

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                return datetime.fromtimestamp(clock["t"], tz=tz)

        def slow_runner(_t: float) -> tuple[int, str]:
            clock["t"] += 5
            return 1, self._rate_limit_line({"status": "rejected", "rateLimitType": "seven_day", "resetsAt": reset})

        err = io.StringIO()
        with mock.patch.object(quota_claude, "datetime", _FakeDatetime), redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = quota.cmd_refresh_claude([], runner=slow_runner, snapshot_path=self.snap_path,
                                          cooldown_path=self.cd_path)
        self.assertEqual(rc, 1)
        self.assertRegex(err.getvalue(), r"^Error: .*seven_day")
        self.assertFalse(self.snap_path.exists())

    def test_lone_five_hour_window_never_stands_in_for_unknown_weekly_window(self) -> None:
        # 5h reset already passed and no 7d window recorded: must NOT be read as 100% remaining.
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 4 * 3600,
                "five_hour_used_pct": 60.0,
                "five_hour_resets_at": self.now_ts - 600,
            }),
            encoding="utf-8",
        )
        res = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                 claude_projects_dir=self.projects_dir)
        self.assertEqual(res["status"], "GREEN")
        self.assertIsNone(res["remaining_percent"])
        self.assertEqual(res["windows"], {})
        self.assertNotIn("snapshot_observed_at", res)
        self.assertIn("无实时百分比快照", res["note"])

        # An unexpired lone 5h window is still reported, with the missing weekly window called out.
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 600,
                "five_hour_used_pct": 60.0,
                "five_hour_resets_at": self.now_ts + 3600,
            }),
            encoding="utf-8",
        )
        res2 = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                  claude_projects_dir=self.projects_dir)
        # At or below the unmetered score the real 5h figure is kept: the cap must never RAISE a score.
        self.assertEqual((res2["status"], res2["remaining_percent"]), ("GREEN", 40.0))
        self.assertEqual(res2["resets_at"], self.now_ts + 3600)
        self.assertIn("5h used 60.0% -> remaining 40.0%", res2["note"])
        self.assertIn("7d 窗口未知", res2["note"])
        self.assertEqual(quota.effective_score(res2), 40.0)

        # Above it, the 5h figure is only an upper bound: capped to the unmetered score, not ranked at 90.
        for used, expect_capped in ((10.0, True), (49.9, True), (50.0, False)):
            self.snap_path.write_text(
                json.dumps({
                    "observed_ts": self.now_ts - 600,
                    "five_hour_used_pct": used,
                    "five_hour_resets_at": self.now_ts + 3600,
                }),
                encoding="utf-8",
            )
            capped = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                        claude_projects_dir=self.projects_dir)
            self.assertEqual(capped["status"], "GREEN", used)
            self.assertEqual(capped["remaining_percent"] is None, expect_capped, used)
            self.assertEqual(capped["resets_at"] is None, expect_capped, used)
            self.assertEqual(quota.effective_score(capped), 50.0, used)
            self.assertIn(f"5h used {used:.1f}%", capped["note"])
            self.assertIn("7d 窗口未知", capped["note"])

        # A low lone 5h window still pulls the engine down to its real percentage.
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 600,
                "five_hour_used_pct": 85.0,
                "five_hour_resets_at": self.now_ts + 3600,
            }),
            encoding="utf-8",
        )
        res_low = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                     claude_projects_dir=self.projects_dir)
        self.assertEqual((res_low["status"], res_low["remaining_percent"]), ("YELLOW", 15.0))
        self.assertEqual(res_low["resets_at"], self.now_ts + 3600)
        self.assertIn("7d 窗口未知", res_low["note"])

        # With a live 7d window present, an expired 5h window keeps its existing meaning.
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": self.now_ts - 4 * 3600,
                "five_hour_used_pct": 60.0,
                "five_hour_resets_at": self.now_ts - 600,
                "seven_day_used_pct": 70.0,
                "seven_day_resets_at": self.now_ts + 86400,
            }),
            encoding="utf-8",
        )
        res3 = quota.probe_claude(self.now_ts, 25.0, 10.0, snapshot_path=self.snap_path,
                                  claude_projects_dir=self.projects_dir)
        self.assertEqual(res3["remaining_percent"], 30.0)
        self.assertNotIn("7d 窗口未知", res3["note"])

    def _fake_claude(self, body: str) -> Path:
        script = self.root / "fake-claude"
        script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    def _run_default_runner(self, script: Path | str, timeout_s: float) -> tuple[int, str]:
        with mock.patch.object(quota_claude, "resolve_cli_binary", return_value=str(script)), \
                mock.patch.object(quota.Path, "home", return_value=self.root), \
                mock.patch.dict(os.environ, {"CLAUDECODE": "1", "ORCA_PANE_KEY": "tab:1",
                                             "ORCA_AGENT_HOOK_TOKEN": "x", "AGENT_OPS_KEEP": "kept"}):
            return quota._default_claude_probe_runner(timeout_s)

    def test_default_probe_runner_isolates_env_decodes_bad_bytes_and_reports_exit_code(self) -> None:
        event = self._rate_limit_line({
            "unifiedWindows": {"seven_day": {"utilization": 0.42, "resetsAt": self.now_ts + 3600, "status": "allowed"}},
        })
        script = self._fake_claude(
            "printf 'cwd=%s\\n' \"$PWD\"\n"
            "printf 'args=%s\\n' \"$*\"\n"
            "printf 'leak=%s|%s|%s keep=%s\\n' \"${CLAUDECODE-}\" \"${ORCA_PANE_KEY-}\" \"${ORCA_AGENT_HOOK_TOKEN-}\" \"${AGENT_OPS_KEEP-}\"\n"
            "printf 'bad-bytes \\377\\376\\n'\n"
            f"printf '%s\\n' '{event}'\n"
            "echo 'noise on stderr' >&2\n"
            "exit 3"
        )
        rc, out = self._run_default_runner(script, 10.0)
        self.assertEqual(rc, 3)
        self.assertIn(f"cwd={self.root}/.cache/agent-ops/claude-probe", out)
        self.assertIn("--no-session-persistence", out)
        self.assertIn("--strict-mcp-config", out)
        self.assertIn("--output-format stream-json", out)
        self.assertIn("leak=|| keep=kept", out)
        self.assertIn("bad-bytes", out)
        self.assertNotIn("noise on stderr", out)
        # Output produced before an abnormal exit is still parsed.
        self.assertEqual(quota.parse_claude_rate_limit_events(out)["windows"]["seven_day"]["used_pct"], 42.0)

    def test_default_probe_runner_timeout_kills_descendants_and_missing_binary_is_127(self) -> None:
        marker = self.root / "child-survived"
        script = self._fake_claude(
            "echo partial-before-hang\n"
            f"(sleep 2; touch '{marker}') &\n"
            "sleep 30"
        )
        rc, out = self._run_default_runner(script, 0.5)
        self.assertEqual(rc, 124)
        self.assertIn("partial-before-hang", out)
        import time as _time
        _time.sleep(2.6)
        self.assertFalse(marker.exists(), "timed-out probe left a descendant process running")

        rc_missing, out_missing = self._run_default_runner(self.root / "no-such-claude", 5.0)
        self.assertEqual((rc_missing, out_missing), (127, ""))

    def test_post_reset_real_call_and_overage_cycle_invalidate_stale_100_snapshot(self) -> None:
        resets = self.now_ts - 600
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": resets - 3600,
                "seven_day_used_pct": 99.0,
                "seven_day_resets_at": resets,
            }),
            encoding="utf-8",
        )
        # Real assistant call occurred AFTER resets_at -> must NOT report 100.0%
        after_ts = datetime.fromtimestamp(resets + 120, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        self._write_jsonl("post_reset", [
            {
                "type": "assistant",
                "timestamp": after_ts,
                "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "hello"}]},
            }
        ])
        res = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res["status"], "GREEN")
        self.assertIsNone(res["remaining_percent"])
        self.assertIn("无实时百分比快照", res["note"])

        # Snapshot older than a full extra cycle past resets_at -> ignored even with no calls
        very_old_reset = self.now_ts - (8 * 86400)
        self.snap_path.write_text(
            json.dumps({
                "observed_ts": very_old_reset - 600,
                "seven_day_used_pct": 90.0,
                "seven_day_resets_at": very_old_reset,
            }),
            encoding="utf-8",
        )
        self.assertIsNone(quota.load_claude_rate_limits(self.now_ts, snapshot_path=self.snap_path))

    def test_per_window_observed_ts_prevents_resetless_immortality_and_replace_works(self) -> None:
        t0 = self.now_ts - 6 * 86400
        # Record 7d without resets_at at t0
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                quota.cmd_record_claude(
                    ["--seven-day-used", "80"],
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=t0,
                ),
                0,
            )
        # Update 5h at now_ts (6 days later): 7d is still within 7d so preserved WITH original t0 observed_ts
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                quota.cmd_record_claude(
                    ["--five-hour-used", "10"],
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                ),
                0,
            )
        saved = json.loads(self.snap_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(saved["seven_day_observed_ts"], t0, places=2)
        # 2 days later (t0 + 8d): 7d without resets_at MUST expire even though 5h was written at now_ts
        later = self.now_ts + 2 * 86400
        self.assertIsNone(quota.load_claude_rate_limits(later, snapshot_path=self.snap_path))

        # --replace drops old windows and normalizes -0.0
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                quota.cmd_record_claude(
                    ["--five-hour-used", "-0.0", "--replace", "--json"],
                    snapshot_path=self.snap_path,
                    cooldown_path=self.cd_path,
                    now_ts=self.now_ts,
                ),
                0,
            )
        replaced = json.loads(self.snap_path.read_text(encoding="utf-8"))
        self.assertNotIn("seven_day_used_pct", replaced)
        self.assertEqual(replaced["five_hour_used_pct"], 0.0)
        self.assertFalse(str(replaced["five_hour_used_pct"]).startswith("-"))

    def test_jsonl_truncated_line_and_allowed_quota_limits_on_assistant(self) -> None:
        rej_ts = datetime.fromtimestamp(self.now_ts - 300, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        ok_ts = datetime.fromtimestamp(self.now_ts - 60, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        reset_epoch = self.now_ts + 3600 * 8
        fp = self.projects_dir / "proj" / "mixed.jsonl"
        fp.parent.mkdir(parents=True, exist_ok=True)
        # Put a real rejection followed by a truncated partial line -> rejection must STILL be detected
        fp.write_text(
            json.dumps({
                "type": "system",
                "timestamp": rej_ts,
                "quotaLimits": {"status": "rejected", "resetsAt": reset_epoch, "rateLimitType": "seven_day"},
            })
            + "\n"
            + '{"type":"assistant","timestamp":"broken_truncated',
            encoding="utf-8",
        )
        res_red = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res_red["status"], "RED")

        # Now append a genuine assistant message carrying quotaLimits(status=allowed) -> must clear stale 429
        with open(fp, "a", encoding="utf-8") as fh:
            fh.write(
                "\n"
                + json.dumps({
                    "type": "assistant",
                    "timestamp": ok_ts,
                    "quotaLimits": {"status": "allowed"},
                    "message": {"model": "claude-opus-5-5"},
                })
                + "\n"
            )
        res_ok = quota.probe_claude(
            self.now_ts, 25.0, 10.0,
            snapshot_path=self.snap_path,
            claude_projects_dir=self.projects_dir,
        )
        self.assertEqual(res_ok["status"], "GREEN")

    def test_dynamic_agent_ops_workspace_env_isolation_and_corrupt_json(self) -> None:
        ws_dir = self.root / "dynamic_ws"
        with mock.patch.dict(os.environ, {"AGENT_OPS_WORKSPACE": str(ws_dir)}):
            with redirect_stdout(io.StringIO()):
                rc = quota.main(["record-claude", "--seven-day-used", "95", "--json"])
            self.assertEqual(rc, 0)
            target = ws_dir / ".local" / "claude-rate-limits.json"
            self.assertTrue(target.is_file())
            snap = quota.load_claude_rate_limits(datetime.now(timezone.utc).timestamp())
            self.assertIsNotNone(snap)
            self.assertEqual(snap["windows"]["seven_day"]["remaining_percent"], 5.0)

            # Corrupt snapshot with out-of-range ms observed_ts or broken JSON must not crash
            target.write_text('{"observed_ts": 1796558400000, "seven_day_used_pct": 50}', encoding="utf-8")
            snap2 = quota.load_claude_rate_limits(datetime.now(timezone.utc).timestamp())
            self.assertIsNotNone(snap2)
            target.write_text("{corrupt json", encoding="utf-8")
            self.assertIsNone(quota.load_claude_rate_limits(datetime.now(timezone.utc).timestamp()))


class ClaudeOfflineDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.projects = self.root / "claude_projects"
        self.projects.mkdir()
        self.snap = self.root / "claude-rate-limits.json"
        self.now = datetime(2026, 12, 17, 8, 0, 0, tzinfo=timezone.utc).timestamp()
        self.snap.write_text(json.dumps({
            "observed_ts": self.now - 3600,
            "seven_day_used_pct": 26.0,
            "seven_day_resets_at": self.now + 86400,
        }), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _probe(self, rate_limits: dict | None) -> dict:
        with mock.patch("agent_ops.quota.engines._orca_rate_limits", return_value=rate_limits):
            return quota.probe_claude(
                self.now, 25.0, 10.0, snapshot_path=self.snap, claude_projects_dir=self.projects
            )

    def test_error_status_marks_red_and_ignores_stale_snapshot(self) -> None:
        res = self._probe({"claude": {"status": "error", "error": "Sign in again to use this account."}})
        self.assertEqual(res["status"], "RED")
        self.assertEqual(res["remaining_percent"], 0.0)
        self.assertEqual(res["source"], "orca account list")
        self.assertIn("重新登录", res["note"])
        self.assertIn("忽略", res["note"])
        self.assertNotIn("74.0", res["note"])

    def test_missing_credentials_marks_red(self) -> None:
        res = self._probe({"claude": {"status": "ok", "failureKind": "missing-credentials"}})
        self.assertEqual(res["status"], "RED")
        self.assertEqual(res["remaining_percent"], 0.0)
        self.assertIn("重新登录", res["note"])

    def test_healthy_entry_keeps_local_snapshot(self) -> None:
        res = self._probe({"claude": {"status": "ok"}})
        self.assertEqual(res["status"], "GREEN")
        self.assertEqual(res["remaining_percent"], 74.0)

    def test_orca_unavailable_keeps_pure_local_probe(self) -> None:
        res = self._probe(None)
        self.assertEqual(res["status"], "GREEN")
        self.assertEqual(res["remaining_percent"], 74.0)
        self.assertIn("used->remaining", res["note"])


class CodexProbeSnapshotSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.sessions = self.home / ".codex" / "sessions" / "2026" / "12"
        self.sessions.mkdir(parents=True)
        self.now_ts = datetime(2026, 12, 7, 14, 0, 0, tzinfo=timezone.utc).timestamp()
        self.resets = self.now_ts + 3 * 86400

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _session(self, name: str, lines: list[str], mtime: float) -> Path:
        fp = self.sessions / name
        fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.utime(fp, (mtime, mtime))
        return fp

    def _token_count(self, ts: str | None, used: float) -> str:
        obj: dict = {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {"primary": {"used_percent": used, "resets_at": self.resets}, "plan_type": "pro"},
            },
        }
        if ts is not None:
            obj["timestamp"] = ts
        return json.dumps(obj)

    def _probe(self) -> dict:
        with mock.patch.object(quota.Path, "home", return_value=self.home):
            return quota.probe_codex(self.now_ts, 25.0, 10.0)

    def test_newest_snapshot_wins_over_recently_touched_old_session(self) -> None:
        # Old session (35% used on 12-04) touched most recently; real latest snapshot is 91% used on 12-05.
        self._session("old-touched.jsonl", [self._token_count("2026-12-04T09:21:28.096Z", 35.0)], self.now_ts - 60)
        self._session("latest-real.jsonl", [self._token_count("2026-12-05T11:28:26.821Z", 91.0)],
                      self.now_ts - 2 * 86400)
        res = self._probe()
        self.assertEqual(res["status"], "RED")
        self.assertEqual(res["remaining_percent"], 9.0)
        self.assertEqual(res["snapshot_at"], "2026-12-05T11:28:26.821Z")

    def test_last_line_per_file_malformed_lines_and_mtime_fallback(self) -> None:
        # Within one file the last rate_limits line is used; a broken trailing line is skipped, not fatal.
        self._session(
            "multi.jsonl",
            [
                self._token_count("2026-12-06T01:00:00Z", 10.0),
                self._token_count("2026-12-06T02:00:00Z", 80.0),
                '{"payload": {"rate_limits": {broken',
                json.dumps(["rate_limits", "not a dict"]),
            ],
            self.now_ts - 3600,
        )
        res = self._probe()
        self.assertEqual(res["status"], "YELLOW")
        self.assertEqual(res["remaining_percent"], 20.0)

        # An undated line never displaces a dated snapshot, whichever file was modified last.
        self._session("no-ts-newer.jsonl", [self._token_count(None, 50.0)], self.now_ts - 10)
        self._session("no-ts-older.jsonl", [self._token_count(None, 5.0)], self.now_ts - 5 * 86400)
        res2 = self._probe()
        self.assertEqual((res2["status"], res2["remaining_percent"]), ("YELLOW", 20.0))
        self.assertEqual(res2["snapshot_at"], "2026-12-06T02:00:00Z")

    def test_undated_lines_order_by_mtime_and_unusable_lines_never_become_candidates(self) -> None:
        # Only undated lines exist: the most recently modified file wins and snapshot_at stays empty.
        self._session("undated-old.jsonl", [self._token_count(None, 5.0)], self.now_ts - 86400)
        self._session("undated-new.jsonl", [self._token_count("not-a-timestamp", 95.0)], self.now_ts - 30)
        res = self._probe()
        self.assertEqual((res["status"], res["remaining_percent"]), ("RED", 5.0))
        self.assertIsNone(res["snapshot_at"])

        # Newest file ends with rate_limits lines that carry no numeric used_percent: skipped entirely,
        # so the probe falls back to that file's earlier usable line instead of degrading to "available".
        junk = [
            json.dumps({"timestamp": "2026-12-07T13:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": "n/a"}}}}),
            json.dumps({"timestamp": "2026-12-07T13:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": True}}}}),
            json.dumps({"timestamp": "2026-12-07T13:02:00Z", "payload": "rate_limits as text"}),
        ]
        self._session("junk-tail.jsonl", [self._token_count("2026-12-07T12:00:00Z", 88.0), *junk], self.now_ts - 1)
        res2 = self._probe()
        self.assertEqual((res2["status"], res2["remaining_percent"]), ("YELLOW", 12.0))
        self.assertEqual(res2["snapshot_at"], "2026-12-07T12:00:00Z")

    def test_limit_reached_flag_with_missing_reset_and_mixed_window_values_does_not_crash(self) -> None:
        line = json.dumps({
            "timestamp": "2026-12-07T13:30:00Z",
            "payload": {"rate_limits": {
                "primary": {"used_percent": 40.0},
                "secondary": {"used_percent": "broken", "resets_at": "soon"},
                "rate_limit_reached_type": "primary",
            }},
        })
        self._session("reached.jsonl", [line], self.now_ts - 1)
        res = self._probe()
        self.assertEqual(set(res["windows"]), {"primary"})
        self.assertIsNone(res["windows"]["primary"]["resets_at"])
        self.assertEqual((res["status"], res["remaining_percent"]), ("GREEN", 60.0))

    def test_no_sessions_or_no_rate_limits_stays_available(self) -> None:
        res_empty = self._probe()
        self.assertEqual(res_empty["status"], "GREEN")
        self.assertIn("未找到 Codex 历史会话", res_empty["note"])
        self._session("plain.jsonl", ['{"type":"session_meta","payload":{"cwd":"/x"}}'], self.now_ts - 5)
        res_plain = self._probe()
        self.assertEqual(res_plain["status"], "GREEN")
        self.assertIn("无 rate_limits 记录", res_plain["note"])


class TestAntigravityMultiAccount(unittest.TestCase):
    def setUp(self) -> None:
        self.now_ts = 1797224500.0

    def _orca_payload(self, accounts: list[dict]) -> str:
        return json.dumps({
            "ok": True,
            "result": {
                "rateLimits": {
                    "antigravityAccounts": accounts,
                },
            },
        })

    def test_picks_highest_gemini_account_and_ignores_3p_pool(self) -> None:
        payload = self._orca_payload([
            {
                "accountId": "acc-1",
                "email": "first@example.com",
                "active": True,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 60, "resetsAt": 1797727311000},
                        {"id": "gemini-5h", "group": "Gemini Models", "usedPercent": 35, "resetsAt": 1797230562000},
                        {"id": "3p-weekly", "group": "Claude and GPT models", "usedPercent": 0, "resetsAt": 1797484659000},
                    ],
                },
            },
            {
                "accountId": "acc-2",
                "email": "second@example.com",
                "active": False,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 45, "resetsAt": 1797649386000},
                        {"id": "gemini-5h", "group": "Gemini Models", "usedPercent": 10, "resetsAt": 1797233257000},
                        {"id": "3p-weekly", "group": "Claude and GPT models", "usedPercent": 100, "resetsAt": 1797484659000},
                    ],
                },
            },
        ])
        fake_proc = mock.Mock(returncode=0, stdout=payload, stderr="")
        with mock.patch("agent_ops.quota.subprocess.run", return_value=fake_proc):
            res = quota.probe_antigravity(self.now_ts, green_min=20.0, yellow_min=5.0)

        self.assertEqual(res["source"], "orca account list")
        self.assertEqual(res["status"], "GREEN")
        self.assertEqual(res["remaining_percent"], 55.0)
        self.assertEqual(res["recommended_account"], "second@example.com")
        self.assertEqual(res["recommended_account_id"], "acc-2")
        self.assertEqual(res["active_account"], "first@example.com")
        self.assertEqual(res["resets_at"], 1797649386.0)
        self.assertEqual(len(res["accounts"]), 2)
        self.assertEqual(res["accounts"][0]["email"], "second@example.com")
        self.assertEqual(res["accounts"][1]["email"], "first@example.com")

    def test_falls_back_to_agy_usage_when_orca_unavailable(self) -> None:
        agy_out = (
            "Gemini Models Weekly Limit Remaining 70.0% 2026-12-19 03:00 UTC\n"
            "Gemini Models Five Hour Limit Remaining 85.0% 2026-12-14 08:00 UTC\n"
        )
        side_effects = [
            mock.Mock(returncode=1, stdout="", stderr="orca offline"),
            mock.Mock(returncode=0, stdout=agy_out, stderr=""),
        ]
        with mock.patch("agent_ops.quota.subprocess.run", side_effect=side_effects):
            res = quota.probe_antigravity(self.now_ts, green_min=20.0, yellow_min=5.0)

        self.assertEqual(res["source"], "agy usage")
        self.assertEqual(res["status"], "GREEN")
        self.assertEqual(res["remaining_percent"], 70.0)

    def test_select_antigravity_switches_and_respects_dry_run_and_noop(self) -> None:
        payload_need_switch = self._orca_payload([
            {
                "accountId": "acc-1",
                "email": "first@example.com",
                "active": True,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 85, "resetsAt": 1797727311000},
                    ],
                },
            },
            {
                "accountId": "acc-2",
                "email": "second@example.com",
                "active": False,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 20, "resetsAt": 1797649386000},
                    ],
                },
            },
        ])

        # dry-run does not call `orca account select`
        buf = io.StringIO()
        with mock.patch("agent_ops.quota.subprocess.run", return_value=mock.Mock(returncode=0, stdout=payload_need_switch, stderr="")) as m_run, \
             redirect_stdout(buf):
            rc = quota.cmd_select_antigravity(["--config", TEMPLATE_CONFIG, "--dry-run", "--json"], now_ts=self.now_ts)
        self.assertEqual(rc, 0)
        self.assertEqual(m_run.call_count, 1)
        out_dry = json.loads(buf.getvalue())
        self.assertTrue(out_dry["ok"])
        self.assertFalse(out_dry["switched"])
        self.assertTrue(out_dry["dry_run"])
        self.assertEqual(out_dry["to_account"], "second@example.com")

        # real run calls `orca account select --agent antigravity --account acc-2`
        buf2 = io.StringIO()
        side_effects = [
            mock.Mock(returncode=0, stdout=payload_need_switch, stderr=""),
            mock.Mock(returncode=0, stdout="ok", stderr=""),
        ]
        with mock.patch("agent_ops.quota.subprocess.run", side_effect=side_effects) as m_run2, \
             redirect_stdout(buf2):
            rc2 = quota.cmd_select_antigravity(["--config", TEMPLATE_CONFIG, "--json"], now_ts=self.now_ts)
        self.assertEqual(rc2, 0)
        self.assertEqual(m_run2.call_count, 2)
        select_cmd = m_run2.call_args_list[1].args[0]
        self.assertEqual(select_cmd[1:], ["account", "select", "--agent", "antigravity", "--account", "acc-2"])
        out_sw = json.loads(buf2.getvalue())
        self.assertTrue(out_sw["ok"])
        self.assertTrue(out_sw["switched"])
        self.assertEqual(out_sw["from_account"], "first@example.com")
        self.assertEqual(out_sw["to_account"], "second@example.com")

        # already active -> no-op
        payload_already = self._orca_payload([
            {
                "accountId": "acc-2",
                "email": "second@example.com",
                "active": True,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 20, "resetsAt": 1797649386000},
                    ],
                },
            },
        ])
        buf3 = io.StringIO()
        with mock.patch("agent_ops.quota.subprocess.run", return_value=mock.Mock(returncode=0, stdout=payload_already, stderr="")) as m_run3, \
             redirect_stdout(buf3):
            rc3 = quota.cmd_select_antigravity(["--config", TEMPLATE_CONFIG, "--json"], now_ts=self.now_ts)
        self.assertEqual(rc3, 0)
        self.assertEqual(m_run3.call_count, 1)
        self.assertFalse(json.loads(buf3.getvalue())["switched"])

        # sticky protection: active account is GREEN (44% left) while other is 55% -> stays put unless --force-highest
        payload_both_green = self._orca_payload([
            {
                "accountId": "acc-1",
                "email": "first@example.com",
                "active": True,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 56, "resetsAt": 1797727311000},
                    ],
                },
            },
            {
                "accountId": "acc-2",
                "email": "second@example.com",
                "active": False,
                "rateLimits": {
                    "status": "ok",
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 45, "resetsAt": 1797649386000},
                    ],
                },
            },
        ])
        buf4 = io.StringIO()
        with mock.patch("agent_ops.quota.subprocess.run", return_value=mock.Mock(returncode=0, stdout=payload_both_green, stderr="")) as m_run4, \
             redirect_stdout(buf4):
            rc4 = quota.cmd_select_antigravity(["--config", TEMPLATE_CONFIG, "--json"], now_ts=self.now_ts)
        self.assertEqual(rc4, 0)
        self.assertEqual(m_run4.call_count, 1)
        out_sticky = json.loads(buf4.getvalue())
        self.assertFalse(out_sticky["switched"])
        self.assertTrue(out_sticky["sticky_kept"])
        self.assertEqual(out_sticky["to_account"], "first@example.com")

        # --force-highest overrides sticky protection
        buf5 = io.StringIO()
        side_effects_force = [
            mock.Mock(returncode=0, stdout=payload_both_green, stderr=""),
            mock.Mock(returncode=0, stdout="ok", stderr=""),
        ]
        with mock.patch("agent_ops.quota.subprocess.run", side_effect=side_effects_force) as m_run5, \
             redirect_stdout(buf5):
            rc5 = quota.cmd_select_antigravity(["--config", TEMPLATE_CONFIG, "--force-highest", "--json"], now_ts=self.now_ts)
        self.assertEqual(rc5, 0)
        self.assertEqual(m_run5.call_count, 2)
        self.assertTrue(json.loads(buf5.getvalue())["switched"])


if __name__ == "__main__":
    unittest.main()
