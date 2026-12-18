# 交付核算、请求用量与缺陷毕业证明（进阶）

本文档记录 `agent-ops` 在 Orca 集群模式下的交付事实回执、单任务请求计量与缺陷门禁毕业规范。日常单机使用可忽略本文档，直接参考 [quickstart.md](./quickstart.md)。

## 交付事实与请求用量

`queue start` 绑定工单开始时间，按仓、领域、授权档取最多三项开工检查。单独查用 `brief --checks-for <工单号>`。独立盲审使用干净会话，启动评审专单时加 `queue start <工单号> --blind-review`，不给写手结论。

`queue done <工单号> --quality-stdin` 从标准输入读取交付事实（缺失项可省略）：

```json
{"version":"h2","baseline":"h1","model":"actual-model-id","risk":"A","size":"small","task_type":"tooling","first_review":"conditional","review_session":"review-session-id","review_version":"revision-id","review_evidence":"dispatch-id","review_rounds":2,"development_rework":1,"ci_reruns":0,"scope_changes":0,"post_deploy_fixes":0,"pull_requests":{"123":true}}
```

### Orca 调度关联顺序

1. 将本次独立任务正文送入 `agent-ops queue dispatch-spec <工单号> --phase review --version <版本>`，输出交给 `orca orchestration task-create --spec-file - --json`（开发用 `coding`，整改用 `defect-fix`）。
2. 总控在派发前执行 `agent-ops queue link-task <工单号> --orca-task <原生任务ID> --phase review --version <版本>`，再执行 `orca orchestration worker-start --task <原生任务ID>`。
3. Worker 执行派单正文中的 `agent-ops queue attach <工单号> --phase review --version <版本>`；首审完成时评审会话运行 `agent-ops queue review-result <工单号> --revision <评审版本> --verdict pass`（取值 `pass` / `conditional` / `fix` / `unverified`）。
4. 总控使用 `agent-ops queue done <工单号> --quality-stdin` 收口。单项回读用 `queue list --status all --json`，总体只读回查用 `audit --no-write --no-ci --no-quota`。

### 显式请求元数据与结构化回执

重核指定请求时，给 `rsi record --task <工单号> --repo <仓> --provider-stdin` 传入仅含元数据的 JSON（严禁传入原始日志、提示词、业务字段或密钥）：

```json
{"task":"Q-demo-001","repo":"demo","engine":"codex","session":"session-id","requests":["request-id"],"phase":"review","version":"h2"}
```

已有结构化回执使用 `--usage-stdin`，四列 `cache_read`、`cache_write`、`new_input`、`output` 互斥，未知用 `null`，`reasoning` 是 `output` 子集。单事项最多 2048 条请求，活跃文件按 14 天、100 条记录按周压缩归档。

## 缺陷登记与门禁毕业证明

`rsi record --task <工单号> --repo <仓> --defect-stdin` 接受单条缺陷事实（或放入交付 JSON 的 `defects` 数组）：

```json
{"incident":"demo-1","domain":"export","risk":"A","module":"renderer","trigger":"second-export","expected":"png-created","evidence":"fixture-1","status":"open","scenario":"png-export","root":"renderer-state","miss":"weak-assertion","version":"revision-id","at":"2026-12-01T10:00:00Z"}
```

- 同次失败复用 `incident`；修复实测后以 `verified` 记录修复版本和证据；实际门禁覆盖后以 `graduated` 记录 `gate`（JUnit testcase 精确 `name`）和 `gate_proof`（`.local/test-evidence/<摘要>.xml` 的 SHA-256）。
- `testsuite` 的 `properties` 需包含 `repo` 和 `version`；精确命名的 `testcase` 的 `properties` 需包含关联的 `incident`、`module`、`root`、`trigger`、`expected`。
- 已验证修复后 7 天内若发现同模块同根因新故障，使用新 `incident`、`prior` 指向旧 `incident`，在新的开工检查中优先呈现。
