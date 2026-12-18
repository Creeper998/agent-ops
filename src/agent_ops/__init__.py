"""agent-ops 顶层包入口：多引擎额度路由、跨会话队列、Bounded RSI 自进化与工作区防膨胀工具集。

目录分层：
- `cli.py` / `paths.py`：统一 CLI 分发与工作区/仓库零配置定位；
- `commands/`：单文件工作区子命令（init / doctor / brief / audit / review / health / prune / sync / worktrees）；
- `quota/`：三引擎（Antigravity / Claude / Codex）零凭据额度探测与 7 组合动态路由；
- `queue/`：跨会话持久化任务队列、同仓串行互斥锁与空闲唤醒；
- `rsi/`：Bounded RSI 质量遥测、按周压缩归档与 L1 清单自动消费（L2 强制停 Gate）；
- `delivery/`：任务级交付对账、Orca 本地只读准入核验、请求计量与缺陷毕业证明；
- `signals/`：0 Token 基线对比、crontab 心跳看门狗与流式会话日志打开率扫描。

性能与兼容约定：
顶层不预加载重型子模块（保持 CLI 冷启动 < 30ms），通过 PEP 562 `__getattr__` 按需懒加载暴露历史顶层模块名。
"""

from __future__ import annotations

import importlib
from types import ModuleType

_COMMAND_MODULES = frozenset({
    "audit",
    "brief",
    "dispatch",
    "doctor",
    "health",
    "init",
    "prune",
    "review",
    "sync",
    "worktrees",
})
_DELIVERY_MODULES = frozenset({"admission", "defects", "execution"})


def __getattr__(name: str) -> ModuleType:
    if name in _COMMAND_MODULES:
        mod = importlib.import_module(f"agent_ops.commands.{name}")
        globals()[name] = mod
        return mod
    if name in _DELIVERY_MODULES:
        mod = importlib.import_module(f"agent_ops.delivery.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module 'agent_ops' has no attribute {name!r}")
