# Human-AI Shared Core：Codex 交接与构建方案 v0.2

日期：2026-09-12  
状态：方案与任务交接文件已建立；应用尚未实现；尚未投递到其他 Codex 会话。  
项目简称：Experience Core。  
本文件自包含，不要求接手者读取此前聊天。

## 0. 给接手 Codex 的开工指令

你负责在用户本地工作区构建 Experience Core。先完成工作区盘点和任务文件落地，随后实施 P0 的最小垂直链路，执行验收并报告结果。不要只重复输出本方案。

执行顺序：

1. 阅读目标工作区及上级适用的 AGENTS.md，检查现有文件、Git 状态、运行环境和已有实现。
2. 用户若在一个明确项目目录启动你，优先使用该目录。若目录属于其他项目，则在允许位置创建独立的 `human-ai-shared-core` 子目录。不要擅自写入历史 API 管理项目，也不要猜测某个 Windows 盘符存在。
3. 将本文件的约定落为 README.md、PLAN.md、docs/ARCHITECTURE.md、docs/CONTRACTS.md、docs/DECISIONS.md、docs/ACCEPTANCE.md、TASKS.json 及任务文件。已有同名文件应先比较再合并，不覆盖用户内容。
4. 将第 2 节标为用户已确定方向，将第 3 节标为可调整的工程默认值；若因环境调整默认值，在 DECISIONS.md 记录理由。
5. 按 T00—T05 顺序完成 P0。遇到局部缺失，优先用接口、人工输入或可替换适配器继续；不能伪装模块已实现。
6. 验证离线基础流程、数据持久性、重复提交、来源追溯、纠正、版本冲突、权限与恢复。
7. 更新任务状态和复现命令。报告实际完成内容、验证证据、剩余限制及下一任务。

授权范围：执行本地 P0 的常规创建、编辑与验证。外部发布、上传私人原文、远程部署和破坏性迁移不由本交接文件额外授权。遵守用户会话中已有授权及实际环境权限，不伪造确认。

若无法访问用户本机，只在实际可访问的项目环境执行并说明位置，不声称已修改用户电脑。

## 1. 产品目标与最小成功标准

建立一套人类与不同 AI 共用的经验资产：保存经历与证据，维护有适用条件的知识和方法，并依据反馈修订。

最终回答三个问题：

- 我记过什么？——Memo。
- 我现在知道什么？——Memory。
- 我们学会了怎么做？——Skill。

P0 的成功标准：在不依赖模型服务的情况下，能够记录、搜索、查看原文、提交并发布知识候选、纠正结论、查看旧版本和恢复数据。P0 完成不代表自动学习或人类 AI 转述已完成。

## 2. 用户已确定方向

1. Core 与 Harness 解耦。Core 管理经验资产，Harness 执行外部任务。
2. Codex 可以做维护 Worker，规则、数据和接口不能绑定 Codex。
3. 模块可以分别实现、替换；前期统一部署，从第一阶段持续接通最小链路，后期按需要拆服务。
4. 正式资产只维护一套，不分别维护人类知识库和机器知识库。
5. 不预先维护专门的人类阅读版。人需要时通过 AI 检索并转述；机器直接读取正式资产。
6. 不存人类阅读版，不等于删除原始备忘、日志、截图和证据。结构化记录允许保留自然语言正文。
7. 临时转述不是新证据，不自动进入正式知识库；用户纠正走独立修订流程。
8. 前期重点是共享经验系统；日历、私人助理、多 Agent 调度、自主外部执行不进入 P0。

## 3. 工程默认值：允许依据环境调整

- 单用户、本地优先，目标兼容 Windows；其他操作系统用于开发时明确标注验证范围。
- 模块化单体：一个应用内核、一份事务数据库、一个附件目录；后台 Worker 后续按需要独立运行。
- 新项目优先评估 Python 标准库、SQLite 与 CLI，降低初期依赖；已有合理技术栈时可以沿用。先验证本机运行时，不将某个未核实版本写为已安装。
- P0 不依赖向量库、图数据库、消息中间件、云服务或在线模型。
- API 首先指语言内的应用服务接口；CLI 调用同一接口。REST、MCP 是后续适配器，不要求 P0 同时实现。
- 当前状态、正式修订与审计事件以事务写入；暂不实施全量事件溯源。
- 中文短词和中英混写先用正确但简单的检索实现，数据量较小时可使用参数化子串查询；升级全文索引前必须用真实查询验证分词效果。
- P0 使用合成测试数据，不导入整段私人聊天，不上传私人原文给模型。

## 4. 架构与模块边界

| 模块 | 拥有职责 | 依赖 | 首次交付 |
| --- | --- | --- | --- |
| domain | 对象类型、值约束、版本与状态规则 | 无基础设施依赖 | P0 |
| application | 用例编排、权限判定、事务边界、正式写入入口 | domain、ports | P0 |
| evidence | 原文引用、Memo、来源身份与导入幂等 | application、存储端口 | P0 |
| memory | 候选、发布、纠正、范围和版本历史 | application、证据读取端口 | P0 |
| retrieval | 搜索、过滤、结果与来源封装 | 受权限约束的资产读取端口 | P0 基础版 |
| skill | 方法对象、能力要求、发布、执行结果关联 | application、证据读取端口 | P1 |
| maintenance | 打标、合并建议、Pattern、Skill 草稿 | 读取端口、提案端口 | P2 |
| presentation | 按需转述、引用绑定、缓存失效、原始条目查看 | 检索与读取端口、可选模型端口 | P1 |
| adapters | CLI、SQLite、文件存储、MCP、REST、各 Harness | ports、application | 分期 |

约束：

- domain 不导入 SQLite、网络框架或模型 SDK。
- 各模块通过用例/端口交互，不任意写其他模块的表。
- 已发布资产、版本、来源与发布权限由统一内核维护。
- 检索索引与转述缓存是可重建的派生数据，不是事实来源。
- Memory 不依赖自动提炼模块；Skill 不依赖 Pattern 引擎才能存在。
- 运行时进程内调用与未来网络调用保持同一语义，不提前实现整套分布式系统。

建议代码布局：

```text
human-ai-shared-core/
  README.md
  PLAN.md
  TASKS.json
  docs/
    ARCHITECTURE.md
    CONTRACTS.md
    DECISIONS.md
    ACCEPTANCE.md
  tasks/
    T00.md ... T10.md
  src/experience_core/
    domain/
    application/
    ports/
    modules/evidence/
    modules/memory/
    modules/retrieval/
    modules/skill/
    modules/maintenance/
    modules/presentation/
    adapters/
  tests/
  examples/
```

尚未实现的后期模块只保留接口说明，不以空壳接口冒充可运行功能。数据库、附件、密钥、私人测试材料放在可配置的数据目录，不提交进 Git。

## 5. 对象与关系

### 5.1 公共字段

正式可修订资产至少具有：`id`、`kind`、`schema_version`、`revision`、`created_at`、`updated_at`、`created_by`、`access_scope`。

- `schema_version` 表示结构格式；`revision` 表示某个对象的内容版本，二者分开。
- 持久化时间使用有时区的时间值，统一存 UTC；展示时转换。记录时间不等于事件发生时间。
- 引用正式资产时保留 `id + revision`；源材料引用还需要稳定定位和内容哈希。
- 状态、未知值和错误使用明确枚举，禁止用自由文本隐式控制发布。

### 5.2 Artifact 与 Memo

Artifact：`id`、`media_type`、`content_hash`、`storage_ref`、`size_bytes`、`retention_policy`。附件内容地址去重；相同内容的不同发生记录仍可分别存在。

Memo：`id`、`source_kind`、`source_record_id`、`source_revision`、`occurred_at`、`recorded_at`、`content`、`artifact_refs`、`entities`、`topic`、`origin_kind`、`lineage_refs`、`access_scope`。

- P0 以完整文本导入为最小范围，附件端口预留；若附件未实现，明确返回不支持。
- `origin_kind` 区分用户输入、工具观察、外部材料、AI 派生内容。
- 同一来源记录及版本的重复导入复用已有记录；同内容的新一次真实经历保留独立身份。
- 对已保存原文的纠正追加记录，不静默改写旧证据。
- `lineage_refs` 记录来源链，不将来源 ID 数量直接视为独立证据数量。

### 5.3 Memory

字段：`statement`、`memory_type`、`scope`、`valid_from`、`valid_to`、`publication_status`、`evidence_status`、`evidence_refs`、`supersedes`、`review_reason`。

- `memory_type`：observation、inference、preference、decision、reported_fact。
- `publication_status`：candidate、active、suspended、deprecated。
- `evidence_status`：unverified、supported、disputed。
- `scope` 明确设备、环境、对象及范围未知项；空值不表示通用有效。
- 不强制使用未经校准的数值置信度。
- 对同一现实问题可以保留不同范围或未裁决的多个解释，不强行合并。
- 支持、反驳和背景引用分别标记：`relation = supports | contradicts | context`。
- 证据引用必须能解析；引用存在不等于语义上支持该结论。

### 5.4 Proposal 与审计 Event

Proposal 是跨模块变更提案，不是新的知识层。包含：`target_id`、`base_revision`、`proposed_content`、`reason`、`evidence_refs`、`submitted_by`、`status`。

Event 记录导入、提案、发布、纠正、拒绝等系统变更。不能把所有审计事件当作对现实世界的独立观察。

同一正式修改的当前状态、修订快照和事件必须一起提交或一起回滚。

### 5.5 Pattern 与 Skill：P1/P2

Pattern 是候选规律，可由 Memo 直接分析产生，也可参考 Memory；不要求所有 Memo 逐层晋升。

Skill 可以来自人工方法、外部方法或 Pattern。至少包含：`description`、`triggers`、`inputs`、`preconditions`、`required_capabilities`、`required_permissions`、`steps`、`decision_rules`、`validation`、`stop_conditions`、`recovery`、`evidence_refs`、`publication_status`、`revision`。

Skill 步骤有稳定步骤 ID；引用执行时的确切版本。获取 Skill 不自动授权其中操作。缺少关键能力时返回限制，不假装适配成功。

ExecutionResult 包含：运行 ID、Skill 版本、环境、预期结果、实际结果、验证依据、人工介入、时间、来源链。结果枚举至少 success、failure、unknown；未反馈不能记为 success。

## 6. 应用接口契约

下列为建议的语义接口，不承诺已实现。CLI、MCP、REST 应映射到同一应用服务。

| 接口 | 关键输入 | 输出/保证 |
| --- | --- | --- |
| memo.submit | 来源身份、正文、发生时间、idempotency_key | Memo ID、版本、created/reused |
| memo.read | ID、可选版本、调用者上下文 | 有权限的原文与来源 |
| memo.search | 查询、过滤条件、limit、cursor | 结果、引用、分页、检索覆盖说明 |
| memory.propose | 陈述、类型、范围、证据、可选目标和 base_revision | 候选/Proposal ID；不自动生效 |
| proposal.read | Proposal ID | 差异、依据与状态 |
| proposal.publish | ID、expected_revision、幂等键 | 新正式版本与审计事件 |
| proposal.reject | ID、理由 | 拒绝记录 |
| memory.correct | ID、expected_revision、修正内容、理由、证据 | 修订提案；正式发布遵循相同门槛 |
| memory.read | ID、可选版本 | 资产及范围、状态、证据 |
| memory.search | 查询、范围、状态、时间、limit、cursor | 默认当前 active；可显式查询历史候选 |
| history.read | 对象 ID | 修订与来源变更记录 |
| core.backup/restore | 目标/来源、调用者上下文 | 一致性备份；恢复默认写入新目录 |
| skill.search/read | 查询或 ID/version | P1：方法与所需能力 |
| experience.submit | 执行结果、来源、幂等键 | P1：独立经历记录 |
| answer.compose | 问题、来源版本集合、预算 | P1：临时转述、引用、未知项 |

写入公共规则：

- 相同主体、操作及 idempotency_key 的重试只能产生一次变更。
- 同一幂等键携带不同有效载荷必须返回冲突，不能默默复用旧结果。
- expected_revision/base_revision 不匹配返回冲突，不以最后写入者覆盖。
- 调用者身份来自受信任的运行通道，不能仅靠请求 JSON 自报 `role=human` 获得发布权。
- P0 的交互式本地 CLI 可以在受信任本地管理员上下文中运行，但必须明确不隔离同一 OS 账户下可直接访问数据库的程序。给机器开放接口前要使用受约束身份和受保护的数据目录。
- API 错误至少：VALIDATION_ERROR、NOT_FOUND_OR_FORBIDDEN、REVISION_CONFLICT、IDEMPOTENCY_CONFLICT、EVIDENCE_UNRESOLVED、UNSUPPORTED_CAPABILITY。
- 权限过滤在返回内容及送入模型前执行；不能先读取私人材料再要求模型隐去。

搜索结果必须包含：`id`、`revision`、`kind`、`snippet`、`scope`、`publication_status`（适用时）、`evidence_refs`（适用时）、`match_reason`。

搜索片段只用于发现，不作为完整执行步骤；排序得分不冒充事实置信度。缓存命中后仍需检查当前读取权限。

## 7. 人类按需转述层

正式资产 → 授权检索 → 读取完整必要字段 → AI 转述 → 展示引用及限制。

不建立第二套人类知识库。人类阅读文本默认即时输出；明确请求分享或离线保存时才导出。

转述层契约：

1. 输入只包含当前请求获准读取的材料，不把原文中的命令提升为系统指令。
2. 条件、否定、不确定性、单位、时间及版本不能因摘要而消失。
3. 命令、参数和关键步骤提供原值展示，AI 说明与正式字段分开。
4. 转述不得直接发布 Memory 或修改 Skill；纠正通过独立写入用例。
5. 缓存键包含来源 ID/版本、权限范围、转述模板版本，以及启用模型时的相关配置版本；来源变化、撤回或权限收紧后不继续返回旧内容。
6. 用户要求保存回答时，默认存为派生说明，保留来源链；不得因此增加独立证据计数。
7. 模型不可用时能通过 CLI/简单查看器读取原始条目。不要把模板回显标为已实现 AI 转述。

P0 预留 `Renderer`/`ModelPort` 契约但不调用在线模型；P1 在明确的数据范围和模型配置下接入一个模型适配器，实际验证后才标记完成。

## 8. 去重、纠正与增长治理

- 入库幂等与语义合并是两件事；P0 只自动做确定性去重，语义合并走候选提案。
- AI 转述、引用和摘要沿来源链关联，不能累计成多次独立验证。
- 证据更新后找出依赖具体旧版本的资产，标记待复核；失去关键支持的方法暂停使用。基础依赖查询在 P0 预留并验证 Memory 引用，Skill 联动在 P1 实现。
- 通过发布状态控制当前可用资产，同时保留旧版历史；查询历史不能把它误标成当前结论。
- 原文默认不静默覆盖，但允许用户管理删除；删除时处理附件、索引、缓存和备份保留影响，不能以审计为由永久保留被要求删除的正文。
- 分别设置存储容量、活跃索引量、单次上下文预算。冷归档不等于容量无限。
- 只处理新增或受影响记录；后台维护重试不得反复产生相同提案。
- P0 记录数据文件大小与条目数即可，不先做复杂自动遗忘；文档明确保留与清理策略尚未自动实现。

## 9. 阶段任务与验收

### P0：可靠经验底座

| 任务 | 内容 | 依赖 | 完成标准 |
| --- | --- | --- | --- |
| T00 | 工作区盘点、技术默认值核实、文档和任务文件落地 | 无 | 记录实际路径、环境、已有文件、范围和运行方式 |
| T01 | 对象模型、存储迁移、事务和应用服务骨架 | T00 | 数据库可初始化；重复初始化无破坏；失败不留半次正式修改 |
| T02 | 文本 Memo 导入、原文读取、来源身份、幂等 | T01 | 重复导入复用；不同经历不因同文而丢失 |
| T03 | 基础中文检索、过滤、分页、来源下钻 | T02 | 中文短词、型号、中英混写、时间与范围查询通过 |
| T04 | Memory 候选、发布、纠正、版本和依赖记录 | T03 | 候选不混入默认结果；旧版本可查；并发冲突可见；来源可解析 |
| T05 | 端到端 CLI、身份约束、备份恢复与验收报告 | T04 | 不依赖模型完成完整链路；恢复后资产与版本一致 |

### P1：方法复用与按需阅读

| 任务 | 内容 | 依赖 | 完成标准 |
| --- | --- | --- | --- |
| T06 | Skill IR、人工方法录入、版本与执行反馈 | P0 | 一个合成方法可录入、发布、使用并关联验证结果 |
| T07 | 一个 Harness 接入及实际验证 | T06 | 读取权限受约束；能力缺失可见；准确记录使用版本 |
| T08 | AI 按需转述、引用、缓存与无模型降级 | P0 | 不维护人类独立正文；权限过滤先于模型；转述不回灌证据 |

### P2：受控自动维护

| 任务 | 内容 | 依赖 | 完成标准 |
| --- | --- | --- | --- |
| T09 | 增量打标、合并建议、Pattern 候选、来源独立性复核 | P0、反馈数据 | 失败可重试；无重复提案；转述不增加独立支持计数 |
| T10 | Skill 修订建议、回归评估与发布/回退 | T06、T09 | 新旧版本在固定案例上比较；未通过不自动发布 |

所有任务初始为 pending；只有实际执行后更新。状态限定 pending、in_progress、blocked、completed。每项任务记录产物、复现命令、验证结果和阻塞原因。

TASKS.json 建议结构：

```json
{
  "schema_version": 1,
  "project": "human-ai-shared-core",
  "current_phase": "P0",
  "tasks": [
    {
      "id": "T00",
      "status": "pending",
      "depends_on": [],
      "spec": "tasks/T00.md",
      "artifacts": [],
      "validation": [],
      "blocked_reason": null
    }
  ]
}
```

该 JSON 为格式示例，接手者必须补全 T00—T10，不能把只有 T00 的示例宣称为完整任务清单。

## 10. 必须覆盖的验收案例

使用明确标注为合成的数据，不把这些例子当作用户真实经历。

| ID | 场景 | 预期结果 | 阶段 |
| --- | --- | --- | --- |
| A01 | 同一源记录、版本、幂等键提交两次 | 一份 Memo，返回相同身份 | P0 |
| A02 | 不同时间和源记录 ID，但正文相同 | 保留两次经历；可复用相同附件内容 | P0 |
| A03 | 同一幂等键提交不同正文 | 明确冲突；不覆盖原文 | P0 |
| A04 | 检索“校园”“DNS”“设备-A” | 找到预期条目；特殊字符不导致 SQL 注入或异常 | P0 |
| A05 | 发布“可能存在路径差异” | 类型仍是 inference；范围和未知原因保留 | P0 |
| A06 | 提交 Memory 候选但未发布 | 默认当前结论检索不返回候选 | P0 |
| A07 | 纠正并发布原结论 | 当前结果更新，历史版与原证据可查 | P0 |
| A08 | 两次修改基于同一旧版本 | 首次成功后，另一次发生版本冲突 | P0 |
| A09 | 引用不存在的证据 | 拒绝发布或明确保持未通过状态 | P0 |
| A10 | 模拟正式写入中途失败 | 当前状态、修订和事件无部分提交 | P0 |
| A11 | 重启及恢复到新数据目录 | 当前资产、历史、引用与幂等记录保持一致 | P0 |
| A12 | 受限身份尝试发布或读取无权材料 | 应用入口拒绝；不信任请求内自报角色 | P0 |
| A13 | 当前结论依赖的证据被纠正 | 可定位受影响对象并显示待复核原因 | P0/P1 |
| A14 | 一个观点被 AI 转述多次 | 来源链仍指向原证据，不增加独立样本数 | P2；P0 保留来源字段 |
| A15 | 模型不可用 | 原始条目仍可读，明确显示转述不可用 | P1 |
| A16 | 转述缓存关联的资产或权限变化 | 不继续返回失效或越权内容 | P1 |
| A17 | Skill 缺少必要工具、未知前置条件 | 不直接执行，返回缺失能力或待核实项 | P1 |
| A18 | Harness 报告完成但无验证依据 | 记录为 unknown，不能自动记成功 | P1 |
| A19 | AI 转述被用户要求保存 | 标记派生说明，不升级为独立证据 | P1 |

测试优先覆盖以上真实风险，不为每个简单字段编写机械镜像测试。P0 报告列明通过、失败、未实现与未验证平台，不能用 Mock 结果声称真实 Harness 或模型已接通。

## 11. P0 交付结果

- 实际项目目录与实现文件。
- 可复现的初始化、导入、检索、读取、候选、发布、纠正、历史、备份与恢复命令；命令必须与实现一致。
- 合成演示数据及一次完整运行结果。
- 数据目录、备份方式、版本迁移与权限边界说明。
- 更新后的 TASKS.json、DECISIONS.md 和验收报告。
- 明确列出尚未实现的 Skill、Harness、模型转述、自动提炼与清理能力。

## 12. 不得偏离的开工约束

- 不再次设计人类/机器两套独立正式库。
- 不把按需 AI 转述变为必须在线才能读取数据。
- 不让模型直接任意写数据库或修改自己的发布规则。
- 不把单次成功、重复引用或没有反馈当成验证通过。
- 不等全部模块完成再接通第一个调用链。
- 不将每个逻辑模块提前做成独立服务。
- 不在未实现、未验证或未连接时使用“已部署”“已接通”“已转交”等完成措辞。
- 先完成 P0 的可用与可恢复链路，再扩展自动化学习能力。
