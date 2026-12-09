# 共享技能裁定 CLI

2026-10-24 修复：新增 `skill submit` 文件候选入口；技能候选保存提交时的正式基础，批准在写事务中核对该基础。当前正式版已变化时返回 `REVISION_CONFLICT`，不允许旧候选重新成为 current。复用既有 `formal_base_revision` 字段，无 schema 迁移；JSON 契约保持 2。

2026-10-04 部署补记：正式库已升级至 schema 16，当前共用构建的 `skill` 成功响应与 `knowledge` 一样输出 `contract_version: 2`，实际待审分页已读回验证。下文的契约 1、schema 12 属于 2026-09-26 历史候选；Skill 命令、待审隔离和裁定语义保持不变。部署证据见[本轮记录](verification/KNOWLEDGE_DEPLOYMENT_20261004.md)。

2026-09-26。DSH 与 Codex 使用现有共用入口和数据根，新增 `skill` 命令族；知识调用仍按 [KNOWLEDGE_CLI_CONTRACT.md](KNOWLEDGE_CLI_CONTRACT.md)。契约版本为 1，复用 schema 12，无新增运行依赖或数据库迁移。

```powershell
$knowledgeCli = if (Test-Path -LiteralPath '<EXPERIENCE_CORE_HOME>\runtime\cli\current.json') {
    '<EXPERIENCE_CORE_HOME>\runtime\cli\current\.venv\Scripts\experience-core.exe'
} else {
    '<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe'
}
$knowledgeData = '<EXPERIENCE_CORE_HOME>\data\knowledge'
& $knowledgeCli skill list-pending --data-dir $knowledgeData --json
```

每次在具体子命令后显式提供 `--data-dir` 与 `--json`；测试必须指向独立合成库。当前成功 stdout 为一行 JSON，含 `ok: true`、`contract_version: 2`；失败沿用知识 CLI 的错误结构和退出码。数据路径也支持 `--config-file`，日常共用调用仍显式指定固定数据根。调用失败只核对固定入口、数据根和手册，不寻找候选库或自动初始化。

## 发现与加载

| 命令 | 参数 | 行为 |
| --- | --- | --- |
| `list-pending` | `--limit` 默认 20、范围 1—100；可带 `--cursor` | 返回尚无裁定记录的所有候选修订，包括同一技能的较早候选；没有正文 |
| `read-body` | 必需 `--asset-id`、`--revision`、`--confirm-load` | 仅加载已确认的确切修订，返回正文、来源版本、发布／验证状态、`is_current` 与 `formal_base_revision` |
| `history` | 必需 `--asset-id`；`--limit` 默认 20、范围 1—100；可带 `--after` | 按审计序号续查；裁定事件包含依据、裁定人、候选修订与时间，没有正文 |

`list-pending` 的 `pending` 对象含 `items`、`next_cursor`、`truncated`、`bytes_used`、`budget_bytes`。完整 UTF-8 JSON 文本（含外层包装，不含行末换行）不超过 8192 字节。实际条数可能少于 `limit`；必须继续传回 `next_cursor`，直到它为 null，才能得出完整数量。游标是不透明令牌，排序为创建时间倒序、资产 ID 与修订升序。分页期间发生写入时，重新遍历才能取得新一轮完整清单。

条目元数据包含 ID、修订、标题、标签、创建时间、来源及验证状态；`current_revision` 可为空。待审不等于已批准，正文加载不授予执行或修改规则的权限。调用方先展示元信息，确认本次要加载的 ID／修订后，才使用 `--confirm-load`；该参数不能替代用户对参考范围的决定。超过 262144 UTF-8 字节的正文会截断，`body_truncated=true` 时不能把片段当全文。

历史分页使用 `history.next_after`；它为空时本轮结束。历史旧版桌面发布可能只有 `asset.publish` 事件而无明确候选裁定记录，不按正文相同推断或补写历史批准。

## 提交技能候选

`submit --asset-id <ID> --title <标题> --body-file <UTF-8 文件> --idempotency-key <稳定键> [--tag <标签>] [--expected-revision <最新修订>]`，另加共用的 `--data-dir` 和 `--json`；`--tag` 可重复。

- 入口只持有 READ／WRITE，复用技能保存用例，始终产生待审候选；不授予 REVIEW 或自动发布权限。正文从文件读取并保留换行。
- 新资产省略 `--expected-revision`；更新必须提供当前最新修订，失配拒绝。同键同载荷重试复用，同键换正文报幂等冲突。
- 候选的 `formal_base_revision` 在提交事务中保存。批准时必须仍与当前正式修订一致；历史未登记基础的候选只可在尚无正式版时首次发布，不能补造基础以通过审核。
- `submit` 响应含 `asset_id`、`revision`、`reference`、`requires_review: true`、`status`、`action`、`event_id` 和 `trace_id`。恢复旧修复内容也须按当前基础提交新候选，再按用户授权裁定。

## 用户裁定

`review --asset-id <ID> --revision <N> --decision approved|rejected --reason <依据> [--idempotency-key <键>]`，另加共用的 `--data-dir` 和 `--json`。

- 裁定由用户决定；当前待审技能不得因安装来源、测试通过、加载正文或这份手册而批量批准。CLI 绑定本机单用户身份，审核用例检查 WRITE 与 REVIEW 能力；它不判断自然语言授权，调用方必须遵守会话授权范围。
- 批准复制选定候选的正文、来源、范围、验证标记、陈述类型与技能元数据，追加新的正式修订并置为 current；候选及旧正式修订保留。较早候选仅在提交时的正式基础仍有效时可批准；有较新待审候选本身不会使其失效，正式版改变才会使其失效。
- 驳回只留裁定与依据，不产生正式修订、不改变 current。已裁定候选不再出现在 `list-pending`；同一候选只能裁定一次。
- 裁定、正式修订（批准时）、审计和幂等记录在同一事务中提交；失败整体回滚。并发冲突会明确返回，不能把失败当空结果或成功。
- 默认幂等键为 `skill-review:<ID>:r<N>`；相同请求重试返回 `status=reused`，不再产生事件，`event_id` 为 null。同键改变候选、理由或裁定会返回 `IDEMPOTENCY_CONFLICT`；重试应保留原键和载荷。
- `review` 响应还含 `reviewed_revision`、`decision`、`revision`、`reference`、`action`、`trace_id`。批准时 `revision` 是新正式修订号；驳回时指向被裁定候选。不要用返回成功推断技能已执行或验证通过。

现有桌面的发布调用复用同一批准用例、基础校验与裁定留痕，保持原接口；未增加桌面待审管理页。Skill 的提交／编辑使用 `skill submit` 或已有导入／桌面入口，不混入 `knowledge submit`。

## 失败处理

| 错误 | 退出码 | 下一步 |
| --- | --- | --- |
| `INVALID_INPUT` | 2 | 核对确认参数、候选类型、修订、分页或裁定状态 |
| `STORAGE_FAILED` / `AUDIT_FAILED` | 3 | 保存脱敏命令与原始错误，停止并检查指定入口与数据根 |
| `PERMISSION_DENIED` | 4 | 当前能力不能完成操作，不绕过入口 |
| `REVISION_CONFLICT` / `IDEMPOTENCY_CONFLICT` | 5 | 查询相关修订／历史，区分正确重试与新的用户决定 |

验证依据见 [本轮维护记录](verification/MEMORY_MAINTENANCE_20260926.md)。这份调用契约不替代 mneme 历史材料的选择与迁移方案。
