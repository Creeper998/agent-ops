# agent-ops 一页快速上手

纯 Python 3.11+ 标准库实现的多引擎编码集群工具集，零第三方依赖，支持纯终端 CLI 独立运行，也可接入 Orca 作为宿主调度。

## 1. 环境准备

1. Python `>= 3.11`（无需 `pip install` 任何外部依赖）。
2. 至少安装并登录以下任意一家引擎 CLI（装几家启用几家，支持单引擎降级与多引擎异构写审）：
   - Claude Code（`claude`）
   - Codex（`codex`）
   - Antigravity（`agy`）
3. 一键安装 CLI（或软链 `bin/agent-ops` 进 `PATH`）：

```bash
./install.sh
# 或：uv tool install --editable .
```

## 2. 三步初始化工作区

把你的业务 Git 仓库放在同一个工作区目录下（支持直接平铺或一层分组目录），进入该工作区运行：

```bash
cd ~/work
agent-ops init                       # 自动检测引擎，一键生成路由配置、盲审清单、AGENTS.md 宪章与三角色技能
agent-ops init --link-global-skills  # 可选：同步把 architect / builder / reviewer 软链到全局引擎技能目录
agent-ops doctor                     # 只读体检：核对 CLI、登录态、实时额度与工作区仓库数
agent-ops brief                      # 输出约 500 Token 的开局态势卡（队列 / 额度路由 / 仓库状态 / 健康体检）
```

`init` 严格只补缺、不覆盖任何已有文件，配套落盘四件套：
- `config/agent-routing.json`：按本机已安装引擎生成的动态额度路由表；
- `config/review-checklist.md`：通用工程高频坑起始清单（供 `review-diff` 前缀加载与 `audit --apply-l1` 自动生长）；
- `AGENTS.md`（及 `CLAUDE.md` 软链）：静态工作区宪章（锁死前缀吃缓存、薄信封派单与四行回执收口、L1/L2 刹车线）；
- `skills/{agent-ops,architect,builder,reviewer}/SKILL.md`：总控入口及勘探切片、连贯编码自测、独立只读盲审技能（同时纳入 `signals` 打开率巡检）。

> 工作区定位规则（无需到处传参）：优先读 `--workspace` 或环境变量 `AGENT_OPS_WORKSPACE`；未设置时从当前目录向上查找 `config/agent-routing.json`（自动跳过 `agent-ops` 自身包目录）；若 `agent-ops` 直接克隆在 `<workspace>/agent-ops`，在工作区外调用也能自动定位。

## 3. 零配置仓库发现（按需再配 `pilot_repos`）

`init` 生成的 `pilot_repos` 默认为空数组 `[]`，此时所有命令都是**零配置开箱即用**：

- 本地状态、Worktree 巡检与 `AGENTS.md` 32 KiB 截断检查：自动扫描工作区下 1 至 2 层深度的 Git 仓库（自动跳过隐藏目录与 `agent-ops` 自身）。
- GitHub 24h CI 巡检（`agent-ops audit`）：自动从各本地仓库 `.git/config` 的 `origin` 解析 `owner/repo`（需本机 `gh auth status` 已登录）。
- 只有当工作区很大、只想纳管指定几个核心仓库时，才需要在 `config/agent-routing.json` 的 `pilot_repos` 显式列出：

```json
"pilot_repos": [
  { "name": "web", "path": "web", "github": "your-org/web" },
  { "name": "api", "path": "services/api", "github": "your-org/api" }
]
```

## 4. 日常核心命令

```bash
# 1) 按实时额度自动挑选编码（T2/T3）或盲审（T4/T5）引擎
agent-ops quota
agent-ops quota --pick T2
agent-ops quota --pick T5 --exclude claude

# 2) 零宿主跨大厂派单（加 --review 完成后自动调用异厂只读盲审）
agent-ops dispatch --repo ~/work/web --task "修复登录重试逻辑" --review

# 3) 一键调用异厂 CLI 对当前改动做只读盲审（零宿主依赖）
agent-ops review-diff --repo ~/work/web

# 3) 跨会话任务队列与同仓串行锁（单线小活不必排队，批量待办再用）
agent-ops queue add --title "修复登录重放" --repo web --spec docs/login.md --priority P1
agent-ops queue list

# 4) 安全同步工作区全部干净主分支（全量 fetch + 仅干净默认分支 ff-only）
agent-ops sync

# 5) 防膨胀硬预算体检与安全清理（默认 dry-run，加 --apply 才执行）
agent-ops health
agent-ops prune --days 14
```

## 5. 可选：零 Token 后台定时巡检（`crontab`）

日常巡检、快进同步与超期清理全部走纯本地脚本，无需常驻高消耗的 LLM 定时会话。运行 `crontab -e` 按需选用：

```cron
PATH=/home/you/.local/bin:/home/you/.orca/cli/bin:/usr/local/bin:/usr/bin:/bin
AGENT_OPS_WORKSPACE=/home/you/work

# 每日安全同步干净主分支（0 Token；日志路径请写字面量绝对路径，供 signals 心跳巡检识别）
25 0 * * * /bin/sh -c 'date -u -Iseconds > /home/you/work/.local/git-sync.log && agent-ops sync >> /home/you/work/.local/git-sync.log 2>&1'

# 每日巡检汇总并自动消费成熟 L1 清单提案（0 Token，无 GitHub CLI 时可加 --no-ci）
30 0 * * * agent-ops audit --quiet --apply-l1 > /home/you/work/.local/audit-cron.log 2>&1

# 每周生成一次 0 Token 盲区证据包
0 13 * * 0 /bin/sh -c 'date -u -Iseconds > /home/you/work/.local/signals-cron.log && agent-ops signals --write >> /home/you/work/.local/signals-cron.log 2>&1'
```

> 注意：Vixie cron 会把命令行里未转义的 `%` 截断成换行，时间戳请固定使用 `date -u -Iseconds`。
