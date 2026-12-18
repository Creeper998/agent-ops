---
name: agent-ops
description: 在多引擎（Claude Code / Codex / Antigravity）协作中查询额度路由、查看工作区态势、管理跨会话任务队列、调用异厂执行（dispatch）或独立只读盲审（review-diff）时触发。
---

# agent-ops

本技能让 Claude Code、Codex 与 Antigravity 共享同一套本地多引擎控制面（零宿主依赖，也可配合 Orca 使用）：

1. **开局态势与环境体检**：
   - `agent-ops brief`：获取约 500 Token 的工作区态势卡（置顶队列、实时额度、仓库脏改、健康红灯）。
   - `agent-ops doctor`：只读体检本机引擎 CLI、登录态、实时额度与仓库发现。
2. **动态额度路由**：
   - `agent-ops quota`：查看三家引擎实时剩余额度与当前拓扑（3-alive / 2-alive / 1-alive）。
   - `agent-ops quota --pick T2`（核心编码）/ `T3`（常规开发）/ `T4`（高危盲审）/ `T5`（常规盲审）。
3. **跨大厂独立只读盲审与零宿主派单**：
   - 写完代码后，优先运行 `agent-ops review-diff --repo <目标仓> --exclude <当前写手引擎>`，调用异厂 CLI 做只读盲审。
   - 需要跨引擎执行或一键“编码 + 异厂盲审”闭环时，运行 `agent-ops dispatch --repo <目标仓> --task "<任务描述>" --review`。
4. **跨客户端共享任务队列与巡检**：
   - 批量待办或跨会话交接时使用 `agent-ops queue add / list / next / start / done / block`（同仓自动串行互斥）。
   - 日常维护：`agent-ops sync`（安全同步干净主分支）、`agent-ops health`（防膨胀体检）、`agent-ops audit`（0 Token 巡检汇总）。
