# agent-ops

**零依赖的多 AI 引擎协作控制面** — 让本机的 **Claude Code (`claude`)、Codex (`codex`)、Antigravity (`agy`)** 共享同一套动态额度路由、跨大厂派单与盲审闭环、跨会话任务队列、Bounded RSI 质量演进与 0 Token 定时巡检。

- **纯 Python 3.11+ 标准库**：零第三方依赖，CLI 冷启动 `< 50ms`。
- **多客户端原生直连**：一键同步 `agent-ops` + `architect` / `builder` / `reviewer` 四套技能到 Claude Code、Codex 与 Antigravity，三端共享队列与配置。
- **零宿主开箱即用**：不强依赖任何调度平台，单机装任意 1–3 家引擎 CLI 即可直接开干；若本机装有 Orca，则自动解锁高级集群编排与空闲唤醒。

![agent-ops 多引擎协作与全自动闭环全景流程图](./docs/architecture.svg)

---

## 1 分钟快速开干

### 第 1 步：一键安装 CLI

```bash
# 方式 A（最快，无需手动 clone）：使用 uv 直接安装
uv tool install git+https://github.com/shadowtoken/agent-ops.git

# 方式 B：克隆后运行一键安装脚本（自动检测 uv / pipx / Python 3.11+）
git clone https://github.com/shadowtoken/agent-ops.git
cd agent-ops && ./install.sh
```

### 第 2 步：初始化你的工作区并打通三端客户端

进入你存放业务仓库的工作区根目录（平铺或两层分组目录均可，零配置自动发现 Git 仓库）：

```bash
cd ~/workspace
agent-ops init --link-global-skills   # 生成路由/清单/AGENTS.md，并将 Skills 同步至 Claude / Codex / Antigravity
agent-ops doctor                      # 只读体检：核对引擎 CLI、登录态、实时额度与仓库发现
agent-ops brief                       # 输出约 500 Token 的开局态势卡
```

完成以上两步后，你打开本机的 **Claude Code / Codex / Antigravity** 任意一个客户端，就能直接跨引擎协同工作。

---

## 核心用法

```bash
# 1) 实时额度探测与动态路由（自动适配 3-alive / 2-alive / 1-alive 拓扑）
agent-ops quota
agent-ops quota --pick T2                # 自动挑选核心编码引擎
agent-ops quota --pick T4 --exclude codex

# 2) 零宿主跨大厂派单 + 可选自动异厂盲审闭环
agent-ops dispatch --repo ./web --task "修复登录重试冷却逻辑" --review
agent-ops dispatch --repo ./web --task "补齐边界单测" --engine codex --print-only

# 3) 跨大厂一键只读盲审当前 Git Diff（零宿主依赖）
agent-ops review-diff --repo ./web
agent-ops review-diff --repo ./web --exclude claude --slot T4

# 4) 跨客户端共享任务队列与同仓串行互斥锁（持久化至 .local/task-queue.jsonl）
agent-ops queue add --title "修复登录重放" --repo web --spec docs/login-spec.md --priority P1 --auth-tier A
agent-ops queue list
agent-ops queue next
agent-ops queue start Q-20261218-001
agent-ops queue done Q-20261218-001 --note "单测与盲审通过"

# 5) 纯本地 0 Token 巡检、安全同步与防膨胀体检
agent-ops sync                           # 全量 fetch，仅干净默认主分支 ff-only 快进
agent-ops audit --apply-l1               # 巡检汇总并自动消费成熟 L1 清单提案（L2 强制停人工确认）
agent-ops health                         # 检查 AGENTS.md 32 KiB 截断线、清单预算与过时项
agent-ops prune --days 14                # 清理超期会话日志（默认 dry-run，加 --apply 执行）
agent-ops signals                        # 每周 0 Token 盲区证据包（基线漂移 / 心跳 / Skill 打开率）
```

> 详细上手指南与 `crontab` 零 Token 定时巡检模板见 [docs/quickstart.md](./docs/quickstart.md)；Orca 集群交付核算与缺陷门禁毕业规范见 [docs/delivery-and-defects.md](./docs/delivery-and-defects.md)。

---

## 目录结构

- `install.sh`：一键本地安装脚本
- `bin/agent-ops`：零依赖可执行入口（带 Python >= 3.11 友好检查）
- `src/agent_ops/cli.py`：CLI 子命令总分发入口
- `src/agent_ops/paths.py`：工作区定位与仓库/远端零配置发现（支持 `AGENT_OPS_WORKSPACE` 覆盖）
- `src/agent_ops/commands/`：子命令集合（`init`、`doctor`、`brief`、`dispatch`、`review`、`audit`、`health`、`prune`、`sync`、`worktrees`）
- `src/agent_ops/quota/`：三引擎实时额度探测与 7 组合动态路由（`base`、`engines`、`routing`、`claude`）
- `src/agent_ops/queue/`：跨会话持久化任务队列、文件锁原子写、同仓串行互斥锁与空闲唤醒（`core`、`notify`）
- `src/agent_ops/rsi/`：Bounded RSI 质量遥测、按周归档与 L1 清单预算守卫（`core`、`metrics`、`checklist`）
- `src/agent_ops/delivery/`：任务级交付对账、Orca 准入核验、请求计量与缺陷毕业证明
- `src/agent_ops/signals/`：0 Token 基线对比、定时任务心跳看门狗与文档/技能打开率扫描
- `src/agent_ops/config/`：中性路由模板与内置提示词套件（`AGENTS.example.md`、`review-checklist.example.md`、`skills/{agent-ops,architect,builder,reviewer}`）
- `tests/`：标准库 `unittest` 回归套件

## 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```
