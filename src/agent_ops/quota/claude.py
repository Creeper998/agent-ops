"""Claude 额度快照手工登记（record-claude）与无头轻量刷新（refresh-claude）。

隔离设计：
`refresh-claude` 在独立临时目录与独立进程组中执行 `claude -p --model haiku --no-session-persistence`，
并剥离 `CLAUDECODE` / `ORCA_*` 环境变量，确保不加载工作区规则与 MCP、不污染正常会话统计、超时可整组清理。
"""

from __future__ import annotations

import math
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_ops.paths import WorkspacePaths, resolve_cli_binary

from .base import (
    CLAUDE_RATE_LIMITS_PATH,
    COOLDOWN_PATH,
    _CLAUDE_WINDOW_MAX_AGE_S,
    _INITIAL_CLAUDE_RATE_LIMITS_PATH,
    _INITIAL_COOLDOWN_PATH,
    _atomic_write_json,
    _quota_file_lock,
    _resolve_runtime_path,
    _valid_epoch,
    fmt_ts,
    parse_timestamp_arg,
)
from .engines import _parse_used_pct

def cmd_record_claude(
    argv: list[str],
    snapshot_path: Path | None = None,
    cooldown_path: Path | None = None,
    now_ts: float | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-ops quota record-claude",
        description="Atomically record observed Claude used_pct snapshot and/or 429 cooldown (no credentials stored)",
    )
    parser.add_argument("--five-hour-used", type=float, default=None, help="Observed 5h window USED percent (0-100)")
    parser.add_argument("--five-hour-resets-at", default=None, help="5h reset time (epoch, ISO-8601, or 'YYYY-MM-DD HH:MM UTC')")
    parser.add_argument("--seven-day-used", type=float, default=None, help="Observed 7d window USED percent (0-100)")
    parser.add_argument("--seven-day-resets-at", default=None, help="7d reset time (epoch, ISO-8601, or 'YYYY-MM-DD HH:MM UTC')")
    parser.add_argument("--observed-at", default=None, help="Observation timestamp (default: now UTC)")
    parser.add_argument("--source", default="manual_cli", help="Non-secret observation source tag")
    parser.add_argument("--replace", action="store_true", help="Overwrite existing snapshot windows instead of merging unexpired ones")
    parser.add_argument("--cooldown-until", default=None, help="Record Claude 429 cooldown until time in .local/agent-quota-cooldown.json")
    parser.add_argument("--cooldown-reason", default="429 rate_limit", help="Reason text for local cooldown record")
    parser.add_argument("--clear-cooldown", action="store_true", help="Remove claude entry from .local/agent-quota-cooldown.json")
    parser.add_argument("--json", action="store_true", help="Emit JSON result")
    args = parser.parse_args(argv)

    if (
        args.five_hour_used is None
        and args.seven_day_used is None
        and args.cooldown_until is None
        and not args.clear_cooldown
    ):
        print(
            "Error: provide at least one of --five-hour-used, --seven-day-used, --cooldown-until, or --clear-cooldown",
            file=sys.stderr,
        )
        return 2

    if args.cooldown_until is not None and args.clear_cooldown:
        print("Error: --cooldown-until and --clear-cooldown are mutually exclusive", file=sys.stderr)
        return 2

    now = float(now_ts) if now_ts is not None else datetime.now(timezone.utc).timestamp()

    obs_ts = now
    if args.observed_at is not None:
        parsed_obs = parse_timestamp_arg(args.observed_at)
        if parsed_obs is None:
            print(f"Error: invalid --observed-at: {args.observed_at}", file=sys.stderr)
            return 2
        obs_ts = parsed_obs

    for flag_name, val in (("--five-hour-used", args.five_hour_used), ("--seven-day-used", args.seven_day_used)):
        if val is not None and _parse_used_pct(val) is None:
            print(f"Error: {flag_name} must be a finite number in [0, 100], got {val}", file=sys.stderr)
            return 2

    if args.five_hour_resets_at is not None and args.five_hour_used is None:
        print("Error: --five-hour-resets-at requires --five-hour-used", file=sys.stderr)
        return 2
    if args.seven_day_resets_at is not None and args.seven_day_used is None:
        print("Error: --seven-day-resets-at requires --seven-day-used", file=sys.stderr)
        return 2

    fh_reset = None
    if args.five_hour_resets_at is not None:
        fh_reset = parse_timestamp_arg(args.five_hour_resets_at)
        if fh_reset is None:
            print(f"Error: invalid --five-hour-resets-at: {args.five_hour_resets_at}", file=sys.stderr)
            return 2

    sd_reset = None
    if args.seven_day_resets_at is not None:
        sd_reset = parse_timestamp_arg(args.seven_day_resets_at)
        if sd_reset is None:
            print(f"Error: invalid --seven-day-resets-at: {args.seven_day_resets_at}", file=sys.stderr)
            return 2

    cd_until = None
    if args.cooldown_until is not None:
        cd_until = parse_timestamp_arg(args.cooldown_until)
        if cd_until is None or cd_until <= now:
            print(f"Error: --cooldown-until must be a valid future timestamp, got {args.cooldown_until}", file=sys.stderr)
            return 2

    snap_file = _resolve_runtime_path(
        snapshot_path,
        CLAUDE_RATE_LIMITS_PATH,
        _INITIAL_CLAUDE_RATE_LIMITS_PATH,
        "claude_rate_limits_file",
    )
    cd_file = _resolve_runtime_path(
        cooldown_path,
        COOLDOWN_PATH,
        _INITIAL_COOLDOWN_PATH,
        "cooldown_file",
    )

    result: dict[str, Any] = {"ok": True}

    if args.five_hour_used is not None or args.seven_day_used is not None:
        with _quota_file_lock(snap_file):
            existing: dict[str, Any] = {}
            if not args.replace and snap_file.is_file():
                try:
                    loaded = json.loads(snap_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception:
                    existing = {}

            payload: dict[str, Any] = {
                "schema_version": 1,
                "observed_at": datetime.fromtimestamp(obs_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                "observed_ts": round(obs_ts, 3),
                "source": str(args.source),
            }

            old_obs_ts = parse_timestamp_arg(existing.get("observed_ts")) if existing.get("observed_ts") is not None else None
            if old_obs_ts is None and existing.get("observed_at") is not None:
                old_obs_ts = parse_timestamp_arg(existing.get("observed_at"))

            # Merge unexpired existing windows unless --replace or overridden
            for win_key, used_field, reset_field, win_obs_field, new_used, new_reset in (
                ("five_hour", "five_hour_used_pct", "five_hour_resets_at", "five_hour_observed_ts", args.five_hour_used, fh_reset),
                ("seven_day", "seven_day_used_pct", "seven_day_resets_at", "seven_day_observed_ts", args.seven_day_used, sd_reset),
            ):
                if new_used is not None:
                    payload[used_field] = _parse_used_pct(new_used)
                    payload[win_obs_field] = round(obs_ts, 3)
                    if new_reset is not None:
                        payload[reset_field] = round(new_reset, 3)
                    else:
                        old_reset = parse_timestamp_arg(existing.get(reset_field)) if existing.get(reset_field) is not None else None
                        if old_reset is not None and old_reset > now:
                            payload[reset_field] = round(old_reset, 3)
                elif not args.replace:
                    old_used = _parse_used_pct(existing.get(used_field))
                    old_reset = parse_timestamp_arg(existing.get(reset_field)) if existing.get(reset_field) is not None else None
                    old_win_obs = parse_timestamp_arg(existing.get(win_obs_field)) if existing.get(win_obs_field) is not None else None
                    effective_old_obs = old_win_obs if old_win_obs is not None else old_obs_ts
                    if old_used is not None:
                        if old_reset is not None:
                            still_valid = old_reset > now
                        else:
                            still_valid = effective_old_obs is not None and (now - effective_old_obs) <= _CLAUDE_WINDOW_MAX_AGE_S[win_key]
                        if still_valid:
                            payload[used_field] = old_used
                            if effective_old_obs is not None:
                                payload[win_obs_field] = round(effective_old_obs, 3)
                            if old_reset is not None:
                                payload[reset_field] = round(old_reset, 3)

            _atomic_write_json(snap_file, payload)

        result["snapshot_file"] = str(snap_file)
        result["snapshot"] = payload
        # Also include explicit used -> remaining conversion preview
        preview: dict[str, Any] = {}
        for key, uf, rf in (
            ("five_hour", "five_hour_used_pct", "five_hour_resets_at"),
            ("seven_day", "seven_day_used_pct", "seven_day_resets_at"),
        ):
            if uf in payload:
                u = float(payload[uf])
                r = payload.get(rf)
                expired = r is not None and float(r) <= now
                rem = 100.0 if expired else max(0.0, min(100.0, round(100.0 - u, 1) + 0.0))
                preview[key] = {
                    "used_percent": 0.0 if expired else u,
                    "remaining_percent": rem,
                    "resets_display": fmt_ts(r),
                }
        result["used_to_remaining"] = preview

    if cd_until is not None or args.clear_cooldown:
        with _quota_file_lock(cd_file):
            cd_data: dict[str, Any] = {}
            if cd_file.is_file():
                try:
                    loaded_cd = json.loads(cd_file.read_text(encoding="utf-8"))
                    if isinstance(loaded_cd, dict):
                        cd_data = loaded_cd
                except Exception:
                    cd_data = {}
            if args.clear_cooldown:
                removed = cd_data.pop("claude", None) is not None
                _atomic_write_json(cd_file, cd_data)
                result["cooldown_file"] = str(cd_file)
                result["cooldown_cleared"] = removed
            else:
                cd_data["claude"] = {
                    "resets_at": round(cd_until, 3),
                    "resets_display": fmt_ts(cd_until),
                    "reason": str(args.cooldown_reason),
                    "recorded_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                }
                _atomic_write_json(cd_file, cd_data)
                result["cooldown_file"] = str(cd_file)
                result["cooldown"] = cd_data["claude"]

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if "used_to_remaining" in result:
            segs = [
                f"{k}: used {v['used_percent']:.1f}% -> remaining {v['remaining_percent']:.1f}% (resets {v['resets_display'] or '-'})"
                for k, v in result["used_to_remaining"].items()
            ]
            print(f"已写入 Claude 额度快照: {result['snapshot_file']} | {'; '.join(segs)}")
        if "cooldown" in result:
            c = result["cooldown"]
            print(f"已写入 Claude 429 冷却: {result['cooldown_file']} | resets {c['resets_display']} ({c['reason']})")
        if result.get("cooldown_cleared") is not None:
            print(f"已更新 Claude 冷却记录: {result['cooldown_file']} (cleared={result['cooldown_cleared']})")
    return 0


CLAUDE_PROBE_WINDOWS = ("five_hour", "seven_day")
CLAUDE_PROBE_DEFAULT_TIMEOUT_S = 60.0
CLAUDE_PROBE_SOURCE = "claude_headless_probe"
# Session/pane markers that must not leak into the probe: they would make the nested CLI and the
# host's status hooks treat the probe as part of the calling agent session.
_CLAUDE_PROBE_ENV_DROP_EXACT = frozenset({"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_JOB_DIR"})
_CLAUDE_PROBE_ENV_DROP_PREFIXES = ("ORCA_PANE", "ORCA_AGENT")


def _claude_probe_env(base: dict[str, str] | None = None) -> dict[str, str]:
    src = os.environ if base is None else base
    return {
        k: v
        for k, v in src.items()
        if k not in _CLAUDE_PROBE_ENV_DROP_EXACT and not k.startswith(_CLAUDE_PROBE_ENV_DROP_PREFIXES)
    }


def _default_claude_probe_runner(timeout_s: float) -> tuple[int, str]:
    """Run one minimal headless Claude turn from a neutral directory and return (exit_code, stdout).

    The turn is not persisted as a session (so it never counts as a real successful call in
    probe_claude), runs outside the workspace so no project rules or memory are loaded, and
    starts no MCP servers. It runs in its own process group so a timeout kills every descendant.
    Never raises: timeout -> 124 (with any partial output), launch failure -> 127.
    """
    probe_dir = Path.home() / ".cache" / "agent-ops" / "claude-probe"
    try:
        probe_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [
                resolve_cli_binary("claude"),
                "-p",
                "只回复 ok",
                "--model",
                "haiku",
                "--output-format",
                "stream-json",
                "--verbose",
                "--no-session-persistence",
                "--strict-mcp-config",
            ],
            cwd=str(probe_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_claude_probe_env(),
            start_new_session=True,
        )
    except OSError:
        return 127, ""
    try:
        raw, _ = proc.communicate(timeout=timeout_s)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            raw, _ = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            raw = b""
        rc = 124
    return rc, (raw or b"").decode("utf-8", errors="replace")


def parse_claude_rate_limit_events(stream_text: str) -> dict[str, Any]:
    """Read Claude stream-json output and return what it says about rate limits.

    Returns a dict with:
    - windows: {window: {used_pct, resets_at, rejected}} for the 5h / 7d windows. `utilization` is
      a 0..1 fraction; a rejected window is 100% used. The top-level block describes the request
      itself, so a top-level rejection overrides a sub-window that still says "allowed".
    - cooldown: {resets_at, type} when the request was rejected by a limit other than 5h / 7d.
    - events: number of well-formed rate_limit_event lines.
    - completed: True when the turn finished successfully.
    Later events replace earlier ones. Unknown windows and malformed values are ignored.
    """
    windows: dict[str, dict[str, float | None]] = {}
    cooldown: dict[str, Any] | None = None
    events = 0
    completed = False
    for raw in stream_text.splitlines():
        if '"rate_limit_event"' not in raw and '"result"' not in raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "result":
            completed = obj.get("subtype") == "success" and obj.get("is_error") is False
            continue
        if obj.get("type") != "rate_limit_event":
            continue
        info = obj.get("rate_limit_info")
        if not isinstance(info, dict):
            continue
        events += 1
        cooldown = None
        top_type = info.get("rateLimitType")
        top_rejected = info.get("status") == "rejected"
        if not top_rejected:
            # A later request that was let through supersedes every rejection seen before it.
            windows = {k: v for k, v in windows.items() if not v["rejected"]}
        candidates: dict[str, dict[str, Any]] = {}
        unified = info.get("unifiedWindows")
        if isinstance(unified, dict):
            for key in CLAUDE_PROBE_WINDOWS:
                if isinstance(unified.get(key), dict):
                    candidates[key] = unified[key]
        if top_type in CLAUDE_PROBE_WINDOWS:
            # Field-level merge: the sub-window's own values win, the top-level block fills what it
            # lacks, and a top-level rejection always marks the window rejected.
            merged = {k: info.get(k) for k in ("utilization", "resetsAt", "status")}
            sub = candidates.get(top_type, {})
            if _claude_event_fraction(sub.get("utilization")) is not None:
                merged["utilization"] = sub["utilization"]
            if _claude_event_epoch(sub.get("resetsAt")) is not None:
                merged["resetsAt"] = sub["resetsAt"]
            if isinstance(sub.get("status"), str):
                merged["status"] = sub["status"]
            if top_rejected:
                merged["status"] = "rejected"
            candidates[top_type] = merged
        for key, win in candidates.items():
            util = _claude_event_fraction(win.get("utilization"))
            rejected = win.get("status") == "rejected"
            if util is None:
                if not rejected:
                    continue
                util = 1.0
            used_pct = 100.0 if rejected else min(100.0, util * 100.0)
            windows[key] = {
                "used_pct": round(used_pct, 1) + 0.0,
                "resets_at": _claude_event_epoch(win.get("resetsAt")),
                "rejected": rejected,
            }
        if top_rejected and top_type not in CLAUDE_PROBE_WINDOWS:
            label = re.sub(r"[^a-z0-9_]", "", str(top_type or "").lower())[:40] or "unknown"
            resets_at = _claude_event_epoch(info.get("resetsAt"))
            same_named = unified.get(top_type) if isinstance(unified, dict) and isinstance(top_type, str) else None
            if resets_at is None and isinstance(same_named, dict):
                resets_at = _claude_event_epoch(same_named.get("resetsAt"))
            cooldown = {"resets_at": resets_at, "type": label}
    return {"windows": windows, "cooldown": cooldown, "events": events, "completed": completed}


def _claude_event_fraction(raw: Any) -> float | None:
    """Return a non-negative finite utilization number, or None when absent or malformed."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        return None
    return float(raw)


def _claude_event_epoch(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return _valid_epoch(float(raw))


def cmd_refresh_claude(
    argv: list[str],
    *,
    runner: Any = None,
    snapshot_path: Path | None = None,
    cooldown_path: Path | None = None,
    now_ts: float | None = None,
) -> int:
    """Refresh the local Claude used_pct snapshot from one minimal headless Claude turn.

    Exit codes: 0 = snapshot/cooldown written, or the turn succeeded without reporting a
    percentage (nothing to write); 1 = the probe failed, or was rejected without a future reset
    time (nothing is written; stderr starts with "Error:"); 2 = bad arguments.
    """
    parser = argparse.ArgumentParser(
        prog="agent-ops quota refresh-claude",
        description=(
            "Run one minimal headless Claude (haiku) turn, read its rate_limit_event and write the "
            "used_pct snapshot. Spends a few thousand haiku tokens per run; stores no credentials."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=CLAUDE_PROBE_DEFAULT_TIMEOUT_S,
        help=f"Headless turn timeout in seconds (default: {int(CLAUDE_PROBE_DEFAULT_TIMEOUT_S)})",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON result")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print(f"Error: --timeout must be finite and > 0 (got {args.timeout})", file=sys.stderr)
        return 2

    try:
        rc, out = (runner or _default_claude_probe_runner)(args.timeout)
    except Exception as exc:  # A broken probe must surface as one "Error:" line, never a traceback.
        print(f"Error: Claude 无头探测执行异常（{type(exc).__name__}），快照未更新", file=sys.stderr)
        return 1
    # Sampled after the probe returns, so a reset time the turn itself ran past counts as past.
    now = float(now_ts) if now_ts is not None else datetime.now(timezone.utc).timestamp()
    parsed = parse_claude_rate_limit_events(out if isinstance(out, str) else "")
    cooldown = parsed["cooldown"]

    # A rejection is only recorded when it comes with a reset time still in the future. Written
    # with a missing or past reset it would be read back as "reset passed, 100% remaining", so any
    # such rejection fails loudly and nothing at all is written.
    unusable: list[str] = [
        key for key, win in parsed["windows"].items()
        if win["rejected"] and (win["resets_at"] is None or win["resets_at"] <= now)
    ]
    if cooldown is not None and (cooldown["resets_at"] is None or cooldown["resets_at"] <= now):
        unusable.append(cooldown["type"])
    if unusable:
        print(
            f"Error: Claude 无头探测被限流（{', '.join(unusable)}），但未给出有效的未来重置时间，快照与冷却均未更新",
            file=sys.stderr,
        )
        return 1

    record_argv: list[str] = []
    for key, flag in (("five_hour", "--five-hour"), ("seven_day", "--seven-day")):
        win = parsed["windows"].get(key)
        # A non-rejected window whose reset is already past describes a window that no longer
        # exists; skip it instead of recording an expired figure.
        if win is None or (win["resets_at"] is not None and win["resets_at"] <= now):
            continue
        record_argv.extend([f"{flag}-used", str(win["used_pct"])])
        if win["resets_at"] is not None:
            record_argv.extend([f"{flag}-resets-at", str(win["resets_at"])])
    if cooldown is not None:
        record_argv.extend([
            "--cooldown-until",
            str(cooldown["resets_at"]),
            "--cooldown-reason",
            f"headless probe rejected ({cooldown['type']})",
        ])

    if not record_argv:
        if rc == 0 and parsed["completed"]:
            # Claude answered normally but reported no usable percentage: nothing to write, not a failure.
            if args.json:
                print(json.dumps({"ok": True, "updated": False, "reason": "no_utilization_reported",
                                  "rate_limit_events": parsed["events"]}, ensure_ascii=False))
            else:
                print(f"Claude 无头探测成功，但本次未返回占用百分比（额度事件 {parsed['events']} 条），快照保持不变")
            return 0
        print(
            f"Error: Claude 无头探测未返回可识别的额度窗口（exit={rc}），快照未更新",
            file=sys.stderr,
        )
        return 1

    record_argv.extend(["--source", CLAUDE_PROBE_SOURCE])
    if args.json:
        record_argv.append("--json")
    return cmd_record_claude(
        record_argv,
        snapshot_path=snapshot_path,
        cooldown_path=cooldown_path,
        now_ts=now,
    )



