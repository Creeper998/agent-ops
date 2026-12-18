"""agent-ops 统一 CLI 分发器（纯标准库，零外部依赖）。

将确定性本地运维（init / doctor / brief / audit / health / prune / sync / signals / queue / rsi）
与实时额度路由（quota）、跨厂只读 Diff 盲审（review-diff）收敛为单一入口。
"""

from __future__ import annotations

import sys

from . import queue, quota, rsi, signals
from .commands import audit, brief, dispatch, doctor, health, init, prune, review, sync

USAGE = """usage: agent-ops <command> [args...]

commands:
  init     首次配置：检测本机引擎、生成路由/清单/工作区宪章与三角色技能模板（绝不覆盖已有文件）
  doctor   只读环境体检：引擎 CLI/登录态、工作区、Orca 宿主与可执行建议
  signals  只读采集基线变化、定时心跳、规范漂移与过程摩擦
  brief    生成约 500 Token 的 Leader 启动态势卡（队列/额度/活跃任务/仓状态/健康红灯）
  audit    纯本地 0 Token 定时巡检汇总（--apply-l1 消费成熟提案）（队列/额度/24h CI/RSI 与健康体检）
  queue    跨会话持久化任务队列与同仓串行互斥锁（add / list / next / start / done / block / cancel）
  quota       三引擎实时额度探测、动态任务路由与本地快照写入（含 record-claude / refresh-claude 子命令）
  dispatch    跨大厂 CLI 零宿主任务派单（自动选型执行，加 --review 完成后自动异厂只读盲审）
  review-diff 跨大厂 CLI 一键只读盲审当前 git diff（自动选异厂 claude / codex / agy，零宿主依赖）
  rsi      Bounded RSI 遥测记录、清单命中续命、分析与 L1 自动消费（record / hit / analyze / apply-l1）
  health   全工作区防膨胀、32 KiB 截断线与过时文件硬预算体检
  prune    安全清理超期 Codex 会话日志、Agent-photo 截图或托管 worktree（默认 dry-run，加 --apply 执行）
  sync     安全同步工作区全部 Git 仓基线（全量 fetch，仅对干净默认主分支 ff-only 快进）
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0
    cmd, rest = args[0], args[1:]
    if cmd == "init":
        return init.main(rest)
    if cmd == "doctor":
        return doctor.main(rest)
    if cmd == "signals":
        return signals.main(rest)
    if cmd == "brief":
        return brief.main(rest)
    if cmd == "audit":
        return audit.main(rest)
    if cmd == "queue":
        return queue.main(rest)
    if cmd == "quota":
        return quota.main(rest)
    if cmd == "dispatch":
        return dispatch.main(rest)
    if cmd == "review-diff":
        return review.main(rest)
    if cmd == "rsi":
        return rsi.main(rest)
    if cmd == "health":
        return health.main(rest)
    if cmd == "prune":
        return prune.main(rest)
    if cmd == "sync":
        return sync.main(rest)
    print(f"Unknown command: {cmd}\n\n{USAGE}", file=sys.stderr, end="")
    return 2
