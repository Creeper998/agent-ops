"""三引擎（Antigravity / Codex / Claude）本地状态采集与 429 冷却叠加逻辑。

探测优先级与防误判规则：
- 本地未过期的 429 冷却记录（`.local/agent-quota-cooldown.json`）优先级最高，命中即强制置 `RED`；
- Claude 若检测到终端登录态失效（`Sign in again`），立即置 `RED` 并忽略旧百分比快照，避免派发必败任务；
- 无精确百分比但已验证可用的引擎赋予保守绿区基准分（`UNMETERED_GREEN_SCORE`），排在高余量实测绿区之后。
"""

from __future__ import annotations

import math
import glob
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_ops.paths import WorkspacePaths, resolve_cli_binary

from .base import (
    ANSI_RE,
    CLAUDE_RATE_LIMITS_PATH,
    COOLDOWN_PATH,
    UNMETERED_GREEN_SCORE,
    _CLAUDE_WINDOW_MAX_AGE_S,
    _INITIAL_CLAUDE_RATE_LIMITS_PATH,
    _INITIAL_COOLDOWN_PATH,
    _resolve_runtime_path,
    _valid_epoch,
    classify_percent,
    fmt_ts,
    parse_timestamp_arg,
    parse_utc_str,
)

def _parse_used_pct(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f < 0.0 or f > 100.0:
        return None
    return round(f, 1) + 0.0


def load_claude_rate_limits(
    now_ts: float,
    snapshot_path: Path | None = None,
) -> dict[str, Any] | None:
    """Read local non-secret Claude rate-limit snapshot (used_pct -> remaining_percent)."""
    path = _resolve_runtime_path(
        snapshot_path,
        CLAUDE_RATE_LIMITS_PATH,
        _INITIAL_CLAUDE_RATE_LIMITS_PATH,
        "claude_rate_limits_file",
    )
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None

    obs_ts = parse_timestamp_arg(raw.get("observed_ts")) if raw.get("observed_ts") is not None else None
    if obs_ts is None and raw.get("observed_at") is not None:
        obs_ts = parse_timestamp_arg(raw.get("observed_at"))
    if obs_ts is None:
        try:
            obs_ts = _valid_epoch(path.stat().st_mtime) or now_ts
        except OSError:
            obs_ts = now_ts

    windows: dict[str, dict[str, Any]] = {}
    for win_key, used_field, reset_field, win_obs_field in (
        ("five_hour", "five_hour_used_pct", "five_hour_resets_at", "five_hour_observed_ts"),
        ("seven_day", "seven_day_used_pct", "seven_day_resets_at", "seven_day_observed_ts"),
    ):
        used_pct = _parse_used_pct(raw.get(used_field))
        if used_pct is None:
            continue
        resets_raw = raw.get(reset_field)
        resets_at = parse_timestamp_arg(resets_raw) if resets_raw is not None else None
        win_obs_ts = parse_timestamp_arg(raw.get(win_obs_field)) if raw.get(win_obs_field) is not None else None
        effective_obs_ts = win_obs_ts if win_obs_ts is not None else obs_ts
        max_age = _CLAUDE_WINDOW_MAX_AGE_S[win_key]
        if resets_at is not None:
            expired = resets_at <= now_ts
            if expired and (now_ts - resets_at) > max_age:
                continue
        else:
            if now_ts - effective_obs_ts > max_age:
                continue
            expired = False

        effective_used = 0.0 if expired else used_pct
        remaining = 100.0 if expired else max(0.0, min(100.0, round(100.0 - effective_used, 1) + 0.0))
        windows[win_key] = {
            "used_percent": round(effective_used, 1) + 0.0,
            "recorded_used_percent": used_pct,
            "remaining_percent": remaining,
            "resets_at": resets_at,
            "resets_display": fmt_ts(resets_at),
            "window_reset_passed": expired,
            "observed_ts": effective_obs_ts,
        }

    if not windows:
        return None

    return {
        "path": str(path),
        "observed_ts": obs_ts,
        "observed_at": datetime.fromtimestamp(obs_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": str(raw.get("source") or "local_snapshot"),
        "windows": windows,
    }


def _is_synthetic_assistant_message(obj: dict[str, Any]) -> bool:
    msg = obj.get("message")
    if isinstance(msg, dict):
        model = msg.get("model")
        if isinstance(model, str) and model.strip().lower() == "<synthetic>":
            return True
    model_top = obj.get("model")
    if isinstance(model_top, str) and model_top.strip().lower() == "<synthetic>":
        return True
    return False


def load_local_cooldowns(now_ts: float, cooldown_path: Path | None = None) -> dict[str, dict[str, Any]]:
    path = _resolve_runtime_path(
        cooldown_path,
        COOLDOWN_PATH,
        _INITIAL_COOLDOWN_PATH,
        "cooldown_file",
    )
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        out: dict[str, dict[str, Any]] = {}
        if isinstance(data, dict):
            for eng, rec in data.items():
                if isinstance(rec, dict):
                    resets_at = rec.get("resets_at")
                    if (
                        isinstance(resets_at, (int, float))
                        and not isinstance(resets_at, bool)
                        and _valid_epoch(float(resets_at)) is not None
                        and float(resets_at) > now_ts
                    ):
                        out[eng] = rec
        return out
    except Exception:
        return {}


def _parse_orca_epoch_ts(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f <= 0:
        return None
    # Orca emits millisecond timestamps (e.g. 1797649386000)
    if f > 1e11:
        f /= 1000.0
    return _valid_epoch(f)


def _orca_rate_limits(timeout_s: int = 15) -> dict[str, Any] | None:
    """Read Orca's rate-limit block when the Orca CLI is available; never required."""
    try:
        proc = subprocess.run(
            [resolve_cli_binary("orca"), "account", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        payload = json.loads(proc.stdout)
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    rl_root = result.get("rateLimits")
    return rl_root if isinstance(rl_root, dict) else None


def _claude_offline_reason(rate_limits: dict[str, Any] | None) -> str | None:
    """Detect an errored or credential-less Claude account from Orca's read-only listing."""
    if not isinstance(rate_limits, dict):
        return None
    entry = rate_limits.get("claude")
    if not isinstance(entry, dict):
        return None
    status = str(entry.get("status") or "").strip().lower()
    failure = str(entry.get("failureKind") or entry.get("failure_kind") or "").strip().lower()
    text = " ".join(str(entry.get(k) or "") for k in ("error", "note", "message")).lower()
    offline = status == "error" or failure == "missing-credentials" or "sign in again" in text
    if not offline:
        return None
    if "sign in again" in text:
        return "Claude 凭证掉线（Sign in again），需重新登录 claude"
    if failure == "missing-credentials" or "credential" in text:
        return "Claude 缺少凭证（missing-credentials），需重新登录 claude"
    return "Claude 凭证不可用，需重新登录 claude"


def _probe_antigravity_via_orca(
    now_ts: float,
    green_min: float,
    yellow_min: float,
    timeout_s: int = 15,
) -> dict[str, Any] | None:
    rl_root = _orca_rate_limits(timeout_s)
    if rl_root is None:
        return None
    raw_accounts = rl_root.get("antigravityAccounts")
    if not isinstance(raw_accounts, list) or not raw_accounts:
        return None

    accounts_out: list[dict[str, Any]] = []
    usable: list[dict[str, Any]] = []
    active_email: str | None = None
    active_id: str | None = None

    for item in raw_accounts:
        if not isinstance(item, dict):
            continue
        account_id = str(item.get("accountId") or "").strip()
        email = str(item.get("email") or "").strip()
        if not account_id and not email:
            continue
        is_active = bool(item.get("active"))
        is_selected = bool(item.get("selected"))
        if is_active:
            active_email = email or active_email
            active_id = account_id or active_id

        rl = item.get("rateLimits")
        acct_windows: dict[str, dict[str, Any]] = {}
        acct_other: dict[str, dict[str, Any]] = {}
        gemini_vals: list[tuple[str, float, float | None]] = []

        if isinstance(rl, dict) and rl.get("status") == "ok" and isinstance(rl.get("buckets"), list):
            for bucket in rl["buckets"]:
                if not isinstance(bucket, dict):
                    continue
                bid = str(bucket.get("id") or "")
                group = str(bucket.get("group") or "")
                win_name = str(bucket.get("windowName") or bucket.get("name") or "")
                used = bucket.get("usedPercent")
                if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
                    continue
                rem = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
                reset_ts = _parse_orca_epoch_ts(bucket.get("resetsAt"))
                win_key = "weekly" if ("weekly" in bid.lower() or "Weekly" in win_name) else "five_hour"

                if bid in ("gemini-weekly", "gemini-5h") or group == "Gemini Models":
                    gemini_vals.append((win_key, rem, reset_ts))
                    acct_windows[win_key] = {
                        "remaining_percent": rem,
                        "resets_at": reset_ts,
                        "resets_display": fmt_ts(reset_ts),
                    }
                elif group == "Claude and GPT models" or bid.startswith("3p-"):
                    acct_other[win_key] = {
                        "remaining_percent": rem,
                        "resets_at": reset_ts,
                        "resets_display": fmt_ts(reset_ts),
                    }

        if gemini_vals:
            min_win = min(gemini_vals, key=lambda x: x[1])
            eff_rem = round(min_win[1], 1)
            acct_rec: dict[str, Any] = {
                "account_id": account_id,
                "email": email,
                "active": is_active,
                "selected": is_selected,
                "remaining_percent": eff_rem,
                "status": classify_percent(eff_rem, green_min, yellow_min),
                "resets_at": min_win[2],
                "resets_display": fmt_ts(min_win[2]),
                "windows": acct_windows,
            }
            if acct_other:
                acct_rec["info_other_pools"] = {"claude_and_gpt": acct_other}
            usable.append(acct_rec)
            accounts_out.append(acct_rec)
        else:
            accounts_out.append(
                {
                    "account_id": account_id,
                    "email": email,
                    "active": is_active,
                    "selected": is_selected,
                    "remaining_percent": None,
                    "status": "UNKNOWN",
                    "resets_at": None,
                    "resets_display": None,
                    "windows": {},
                    "note": "额度尚未刷新",
                }
            )

    if not usable:
        return None

    def _acct_rank(a: dict[str, Any]) -> tuple[float, float, int]:
        five_h = a.get("windows", {}).get("five_hour", {}).get("remaining_percent")
        return (
            float(a["remaining_percent"]),
            float(five_h) if isinstance(five_h, (int, float)) else -1.0,
            1 if a.get("active") else 0,
        )

    usable.sort(key=_acct_rank, reverse=True)
    best = usable[0]
    unknowns = [a for a in accounts_out if a.get("remaining_percent") is None]
    ordered_accounts = usable + unknowns

    if len(ordered_accounts) >= 2:
        note = (
            f"Orca {len(ordered_accounts)} 号池({len(usable)}/{len(ordered_accounts)} 可探测)，"
            f"推荐 {best['email']} ({best['remaining_percent']:.1f}%)；仅用 Gemini 池"
        )
    else:
        note = f"Orca 单号({best['email']})，仅使用 Gemini 池路由（禁用 Antigravity 内置 Claude/GPT 池）"

    res: dict[str, Any] = {
        "engine": "antigravity",
        "pool": "gemini",
        "source": "orca account list",
        "remaining_percent": best["remaining_percent"],
        "status": best["status"],
        "resets_at": best["resets_at"],
        "resets_display": best["resets_display"],
        "windows": best["windows"],
        "info_other_pools": best.get("info_other_pools", {}),
        "accounts": ordered_accounts,
        "active_account": active_email,
        "active_account_id": active_id,
        "recommended_account": best["email"],
        "recommended_account_id": best["account_id"],
        "note": note,
    }
    return res


def probe_antigravity(now_ts: float, green_min: float, yellow_min: float, timeout_s: int = 15) -> dict[str, Any]:
    orca_res = _probe_antigravity_via_orca(now_ts, green_min, yellow_min, timeout_s=timeout_s)
    if orca_res is not None:
        return orca_res

    res: dict[str, Any] = {
        "engine": "antigravity",
        "pool": "gemini",
        "source": "agy usage",
        "remaining_percent": None,
        "status": "RED",
        "resets_at": None,
        "resets_display": None,
        "windows": {},
        "info_other_pools": {},
        "note": "",
    }
    try:
        proc = subprocess.run(
            [resolve_cli_binary("agy"), "usage"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        raw = ANSI_RE.sub("\n", (proc.stdout or "") + "\n" + (proc.stderr or ""))
    except Exception as exc:
        res["note"] = f"agy usage failed: {exc}"
        return res

    line_re = re.compile(
        r"^(Gemini Models|Claude and GPT models)\s+"
        r"(Weekly Limit Remaining|Five Hour Limit Remaining)\s+"
        r"(\d+(?:\.\d+)?)%\s+"
        r"(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z|\s+\d{2}:\d{2}\s+UTC))$"
    )
    gemini_vals: list[tuple[str, float, float | None]] = []
    other_vals: dict[str, dict[str, Any]] = {}
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        m = line_re.match(line)
        if not m:
            continue
        pool_name, win_name, pct_str, reset_str = m.groups()
        pct = float(pct_str)
        reset_ts = parse_utc_str(reset_str)
        win_key = "weekly" if "Weekly" in win_name else "five_hour"
        if pool_name == "Gemini Models":
            gemini_vals.append((win_key, pct, reset_ts))
            res["windows"][win_key] = {
                "remaining_percent": pct,
                "resets_at": reset_ts,
                "resets_display": fmt_ts(reset_ts),
            }
        else:
            other_vals[win_key] = {
                "remaining_percent": pct,
                "resets_at": reset_ts,
                "resets_display": fmt_ts(reset_ts),
            }

    if other_vals:
        res["info_other_pools"]["claude_and_gpt"] = other_vals

    if not gemini_vals:
        res["note"] = f"未能从 agy usage 解析 Gemini Models 额度 (exit={proc.returncode})"
        return res

    # Effective remaining is the minimum across active windows
    min_win = min(gemini_vals, key=lambda x: x[1])
    res["remaining_percent"] = round(min_win[1], 1)
    res["resets_at"] = min_win[2]
    res["resets_display"] = fmt_ts(min_win[2])
    res["status"] = classify_percent(res["remaining_percent"], green_min, yellow_min)
    res["note"] = "仅使用 Gemini 池路由（禁用 Antigravity 内置 Claude/GPT 池）"
    return res


def _codex_window_used(win: Any) -> float | None:
    """Return a Codex rate-limit window's numeric used_percent, or None when absent or malformed."""
    if not isinstance(win, dict):
        return None
    used = win.get("used_percent")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
        return None
    return float(used)


def probe_codex(now_ts: float, green_min: float, yellow_min: float) -> dict[str, Any]:
    res: dict[str, Any] = {
        "engine": "codex",
        "pool": "codex_pro",
        "source": "~/.codex/sessions/*.jsonl",
        "remaining_percent": None,
        "status": "RED",
        "resets_at": None,
        "resets_display": None,
        "windows": {},
        "snapshot_at": None,
        "note": "",
    }
    home = Path.home()
    pattern = str(home / ".codex" / "sessions" / "**" / "*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    if not files:
        res["status"] = "GREEN"
        res["note"] = "未找到 Codex 历史会话，按可用处理"
        return res

    found_rl: dict[str, Any] | None = None
    found_ts: str | None = None
    found_file: str | None = None
    found_rank: tuple[int, float] | None = None

    # File mtime is not snapshot time: an old session can be touched or resumed without a new
    # token_count event. Take each recent file's last usable rate_limits line and keep the newest
    # by its own timestamp; lines without a parseable timestamp are ordered by file mtime and
    # only used when no dated line exists.
    for fp in files[:15]:
        try:
            with open(fp, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 262144))
                chunk = f.read().decode("utf-8", errors="ignore")
            mtime = os.path.getmtime(fp)
        except Exception:
            continue
        for line in reversed(chunk.splitlines()):
            if "rate_limits" not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            payload = obj.get("payload")
            rl = (payload.get("rate_limits") if isinstance(payload, dict) else None) or obj.get("rate_limits")
            if not isinstance(rl, dict) or not any(
                _codex_window_used(rl.get(key)) is not None for key in ("primary", "secondary")
            ):
                continue
            ts_raw = obj.get("timestamp")
            snap_epoch = parse_utc_str(ts_raw) if isinstance(ts_raw, str) else None
            # A line with its own timestamp always outranks one ordered only by file mtime,
            # so an undated line can never displace a dated snapshot.
            rank = (1, snap_epoch) if snap_epoch is not None else (0, mtime)
            if found_rank is None or rank > found_rank:
                found_rank = rank
                found_rl = rl
                found_ts = ts_raw if snap_epoch is not None else None
                found_file = os.path.basename(fp)
            break

    if not found_rl:
        res["status"] = "GREEN"
        res["note"] = "最近会话无 rate_limits 记录，按可用处理"
        return res

    res["snapshot_at"] = found_ts
    active_remains: list[tuple[str, float, float | None]] = []
    for key in ("primary", "secondary"):
        win = found_rl.get(key)
        if not isinstance(win, dict):
            continue
        used_f = _codex_window_used(win)
        if used_f is None:
            continue
        resets_at = win.get("resets_at")
        if isinstance(resets_at, bool) or not isinstance(resets_at, (int, float)):
            resets_at = None
        if resets_at is not None and resets_at <= now_ts:
            rem = 100.0
            expired = True
        else:
            rem = max(0.0, min(100.0, 100.0 - used_f))
            expired = False
        res["windows"][key] = {
            "remaining_percent": round(rem, 1),
            "used_percent": round(used_f, 1),
            "window_minutes": win.get("window_minutes"),
            "resets_at": resets_at,
            "resets_display": fmt_ts(resets_at),
            "window_reset_passed": expired,
        }
        active_remains.append((key, rem, resets_at if not expired else None))

    hard_red = bool(
        found_rl.get("rate_limit_reached_type")
        and any((w.get("resets_at") or 0) > now_ts for w in res["windows"].values())
    )
    if not active_remains:
        res["status"] = "GREEN"
        res["note"] = f"来自 {found_file}，无有效窗口数据"
        return res

    min_win = min(active_remains, key=lambda x: x[1])
    res["remaining_percent"] = 0.0 if hard_red else round(min_win[1], 1)
    res["resets_at"] = min_win[2]
    res["resets_display"] = fmt_ts(min_win[2])
    res["status"] = classify_percent(res["remaining_percent"], green_min, yellow_min, hard_red=hard_red)
    res["note"] = f"快照时间 {found_ts or 'unknown'} (plan={found_rl.get('plan_type', 'unknown')})"
    return res


def probe_claude(
    now_ts: float,
    green_min: float,
    yellow_min: float,
    snapshot_path: Path | None = None,
    claude_projects_dir: Path | None = None,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "engine": "claude",
        "pool": "claude_code",
        "source": "~/.claude/projects/**/*.jsonl",
        "remaining_percent": None,
        "status": "GREEN",
        "resets_at": None,
        "resets_display": None,
        "windows": {},
        "note": "无实时百分比快照（仅未检出 429，勿当满血连续派重 Opus；可跑 agent-ops quota refresh-claude 自动刷新快照）",
    }
    offline = _claude_offline_reason(_orca_rate_limits())
    if offline:
        # An errored account cannot serve requests: never trust an older local snapshot.
        res["source"] = "orca account list"
        res["remaining_percent"] = 0.0
        res["status"] = "RED"
        res["note"] = f"{offline}；已忽略本地旧额度快照"
        return res
    projects_dir = claude_projects_dir if claude_projects_dir is not None else (Path.home() / ".claude" / "projects")
    pattern = str(projects_dir / "**" / "*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    # Inspect recent sessions modified within the last 8 days
    cutoff = now_ts - 8 * 86400
    recent_files = [fp for fp in files[:40] if os.path.getmtime(fp) >= cutoff]

    active_rejection: dict[str, Any] | None = None
    latest_event_ts: float = 0.0
    latest_success_ts: float = 0.0

    for fp in recent_files:
        try:
            with open(fp, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 262144))
                chunk = f.read().decode("utf-8", errors="ignore")
        except Exception:
            continue

        for line in reversed(chunk.splitlines()):
            if '"type":"assistant"' not in line and '"type": "assistant"' not in line and "quotaLimits" not in line and "rate_limit_info" not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue

            ts_str = obj.get("timestamp")
            ev_ts = 0.0
            if isinstance(ts_str, str):
                try:
                    ev_ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
                except Exception:
                    try:
                        ev_ts = os.path.getmtime(fp)
                    except OSError:
                        ev_ts = 0.0

            api_err = obj.get("apiErrorParams")
            api_err_dict = api_err if isinstance(api_err, dict) else {}
            ql = obj.get("quotaLimits") or api_err_dict.get("rate_limit_info")
            is_rejected = False
            if isinstance(ql, dict) and ql.get("status") == "rejected":
                is_rejected = True
                resets_at = ql.get("resetsAt") if ql.get("resetsAt") is not None else ql.get("resets_at")
                if (
                    isinstance(resets_at, (int, float))
                    and not isinstance(resets_at, bool)
                    and _valid_epoch(float(resets_at)) is not None
                    and float(resets_at) > now_ts
                ):
                    if ev_ts >= latest_event_ts:
                        latest_event_ts = ev_ts
                        active_rejection = {
                            "resets_at": float(resets_at),
                            "rate_limit_type": ql.get("rateLimitType"),
                            "plan_limit_line": api_err_dict.get("plan_limit_line"),
                            "timestamp": ts_str,
                        }

            if (
                not is_rejected
                and obj.get("type") == "assistant"
                and not obj.get("isApiErrorMessage")
                and not obj.get("error")
                and not _is_synthetic_assistant_message(obj)
                and ev_ts > latest_success_ts
            ):
                latest_success_ts = ev_ts

    snap = load_claude_rate_limits(now_ts, snapshot_path=snapshot_path)
    effective_snap_windows: dict[str, dict[str, Any]] = {}
    if snap:
        for wkey, wdata in snap["windows"].items():
            # If window reset already passed AND real Claude calls ran after reset, snapshot no longer proves 100%
            if (
                wdata["window_reset_passed"]
                and wdata["resets_at"] is not None
                and latest_success_ts > float(wdata["resets_at"])
            ):
                continue
            effective_snap_windows[wkey] = wdata
        # A 5h window whose reset has passed says nothing about the weekly window: without a
        # usable 7d window it must not be read as "100% remaining".
        if "seven_day" not in effective_snap_windows and all(
            w["window_reset_passed"] for w in effective_snap_windows.values()
        ):
            effective_snap_windows = {}
        if effective_snap_windows:
            res["windows"].update(effective_snap_windows)
            res["snapshot_observed_at"] = snap["observed_at"]

    # A newer genuine (non-synthetic) successful assistant response after the rejection clears stale cooldown
    if active_rejection and latest_success_ts <= latest_event_ts:
        res["remaining_percent"] = 0.0
        res["status"] = "RED"
        res["resets_at"] = active_rejection["resets_at"]
        res["resets_display"] = fmt_ts(active_rejection["resets_at"])
        res["windows"]["cooldown"] = {
            "remaining_percent": 0.0,
            "rate_limit_type": active_rejection.get("rate_limit_type"),
            "resets_at": active_rejection["resets_at"],
            "resets_display": res["resets_display"],
        }
        line_hint = active_rejection.get("plan_limit_line") or f"429 cooldown ({active_rejection.get('rate_limit_type')})"
        res["note"] = f"命中限额冷却: {line_hint}"
        return res

    if snap and effective_snap_windows:
        res["source"] = ".local/claude-rate-limits.json (used->remaining)"
        win_items: list[tuple[str, float, float | None, dict[str, Any]]] = []
        for wkey, wdata in effective_snap_windows.items():
            rem = float(wdata["remaining_percent"])
            rst = None if wdata["window_reset_passed"] else wdata["resets_at"]
            win_items.append((wkey, rem, rst, wdata))

        min_win = min(win_items, key=lambda x: x[1])
        res["remaining_percent"] = round(min_win[1], 1) + 0.0
        res["resets_at"] = min_win[2]
        res["resets_display"] = fmt_ts(min_win[2])
        res["status"] = classify_percent(
            res["remaining_percent"],
            green_min,
            yellow_min,
            hard_red=(res["remaining_percent"] <= 0.0),
        )
        parts: list[str] = []
        label_map = {"five_hour": "5h", "seven_day": "7d"}
        for wkey in ("seven_day", "five_hour"):
            if wkey in effective_snap_windows:
                wd = effective_snap_windows[wkey]
                lbl = label_map[wkey]
                if wd["window_reset_passed"]:
                    parts.append(f"{lbl} 已过重置点(尚无新调用，按剩余 100.0% 计)")
                else:
                    parts.append(f"{lbl} used {wd['used_percent']:.1f}% -> remaining {wd['remaining_percent']:.1f}%")
        if "seven_day" not in effective_snap_windows:
            parts.append("7d 窗口未知")
            if res["status"] == "GREEN" and res["remaining_percent"] > UNMETERED_GREEN_SCORE:
                # With the weekly window unknown, a 5h figure is only an upper bound: cap the engine
                # at the unmetered score instead of ranking it by that percentage. A 5h figure at or
                # below the cap is kept as is, so this can lower a score but never raise one.
                res["remaining_percent"] = None
                res["resets_at"] = None
                res["resets_display"] = None
        obs_str = fmt_ts(snap["observed_ts"]) or snap["observed_at"]
        res["note"] = f"本地快照({obs_str}, used->remaining): {'; '.join(parts)}"
    return res


def apply_local_cooldowns(
    probes: dict[str, dict[str, Any]],
    cooldowns: dict[str, dict[str, Any]],
) -> None:
    for eng, rec in cooldowns.items():
        if eng not in probes:
            continue
        resets_at = float(rec["resets_at"])
        probes[eng]["status"] = "RED"
        probes[eng]["remaining_percent"] = 0.0
        probes[eng]["resets_at"] = resets_at
        probes[eng]["resets_display"] = fmt_ts(resets_at)
        probes[eng]["note"] = f"本地冷却记录: {rec.get('reason', '429 rate_limit')}"


def apply_simulation(
    probes: dict[str, dict[str, Any]],
    sim_spec: str,
    green_min: float,
    yellow_min: float,
) -> None:
    for item in sim_spec.split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        eng, val = item.split("=", 1)
        eng = eng.strip().lower()
        val = val.strip().upper()
        if eng not in probes:
            continue
        if val == "RED":
            probes[eng]["remaining_percent"] = 0.0
            probes[eng]["status"] = "RED"
            probes[eng]["note"] = "simulated RED"
        elif val == "GREEN":
            probes[eng]["remaining_percent"] = 80.0
            probes[eng]["status"] = "GREEN"
            probes[eng]["note"] = "simulated GREEN"
        elif val == "YELLOW":
            probes[eng]["remaining_percent"] = 18.0
            probes[eng]["status"] = "YELLOW"
            probes[eng]["note"] = "simulated YELLOW"
        else:
            pct = float(val)
            probes[eng]["remaining_percent"] = pct
            probes[eng]["status"] = classify_percent(pct, green_min, yellow_min)
            probes[eng]["note"] = f"simulated {pct}%"



