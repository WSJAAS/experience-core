# 索引式知识库验证记录（节点二）

2026-09-23。状态：**8 KiB 调整已验收；源码自用入口、正式空库、初始备份与两份全局规则已启用，见第 12—13 节。** 第 1—11 节保留此前候选的验证过程。未制作安装包；DSH 加载新规则后的首次实际调用尚待确认。

| 项 | 值 |
| --- | --- |
| 工作树 | `<REPO_ROOT>\.worktrees\indexed-knowledge`（`codex/indexed-knowledge`） |
| 基础提交 | `43ac81613a64b37571b06c0460cb7d35d3d26030` |
| 首轮候选 | `c10d45b`（Codex 首轮复核对象，结论为「需修复」） |
| 二轮候选 | `8404793`（首轮 7 项缺陷修复；Codex 复验确认全部关闭） |
| **三轮候选** | 本记录第 11 节所述两处 P2 修复所在提交；以 `git log --oneline 43ac816..HEAD` 为准 |
| 候选范围 | schema v12（v11 四张表 + 一条唯一索引 + 只读升级预检）+ 共享知识领域／应用／适配层 + `knowledge` CLI 子命令族 + 测试 + 调用说明 |
| 前候选本地核验（DSH） | Ruff format／lint、mypy 严格类型、**800 项测试**全部通过；13 阶段端到端验收通过；按 Codex 步骤重放 11／11 通过 |
| 数据范围 | 全部使用合成资料与独立合成库；**未读写日程运行库，未导入真实私人资料** |
| 未包含 | MCP／HTTP 服务、日程桌面接入、真实私人导入、云同步、推送、删除语义 |

复核要点：差异相对基础提交 `43ac816` 只含知识库增量与随之同步的文档／术语／契约；`tests/test_desktop_preferences.py` 的改动是新增迁移导致的过期断言修正（见第 4 节末）。Codex 的规划文件 `docs/plans/INDEXED_KNOWLEDGE_DSH_HANDOFF.md` 与 `docs/research/INDEXED_KNOWLEDGE_PRODUCTS.md` **按任务书保留为未跟踪状态，未纳入本次候选**。

## 1. 交付物与改动清单

新增：

| 文件 | 职责 |
| --- | --- |
| `src/experience_core/domain/knowledge.py` | 分区／状态／来源性质／裁定枚举，体积预算，待审规则，摘要截断，续查令牌 |
| `src/experience_core/adapters/sqlite/knowledge.py` | 知识仓储：分区、修订元信息、标签、裁定留痕、索引／简介／待审／查重查询 |
| `src/experience_core/adapters/sqlite/rowvalues.py` | `sqlite3.Row` 取值收窄的**唯一定义处**（原先私有在 `repository.py`） |
| `src/experience_core/application/knowledge.py` | 应用用例：简介、索引、正文、提交、裁定、停用恢复、历史 |
| `src/experience_core/cli_knowledge.py` | 统一 CLI 子命令族 + 结构化 JSON 输出 |
| `src/experience_core/exitcodes.py` | 退出码与错误码映射的唯一定义处 |
| `tests/test_knowledge.py` | 应用层行为测试（含中断、幂等、并发、预算、较早待审提案等回归） |
| `tests/test_knowledge_cli_subprocess.py` | **真实子进程**契约测试：覆盖 console script 才走的 `argv=None` 路径（进程内调用测不到） |
| `tools/knowledge_acceptance.py` | 13 阶段端到端验收脚本（合成资料；已纳入 `scripts/check.ps1` 的格式／lint／类型范围） |
| `tools/knowledge_codex_replay.py` | 按 Codex 报告原始步骤的独立重放（11 项断言；同样纳入检查范围），供后续回归时快速复核 |
| `tools/knowledge_p2_recheck.py` | 复现并复核第二轮两处 P2（旧重复裁定升级、简介预算）；退出码 0 表示符合预期 |
| `docs/KNOWLEDGE_CLI_CONTRACT.md` | 调用说明（字段级契约，由实现导出后抄录） |
| `docs/verification/INDEXED_KNOWLEDGE_VALIDATION.md` | 本文件 |

修改：

| 文件 | 改动 |
| --- | --- |
| `adapters/sqlite/schema.py` | 迁移 v11：`knowledge_entry`、`knowledge_revision_metadata`、`knowledge_revision_tag`、`knowledge_review_decision` + 2 个索引；迁移 v12：`ux_knowledge_review_one_decision` 唯一索引；登记 3 个枚举 CHECK 列 |
| `application/writes.py` | `publish_asset_revision` 支持知识元信息与分区，**与修订同事务**提交；新增 `ReviewDecisionRecordInput`／`AdditionalAuditEvent` 使裁定留痕与正式修订同事务（缺陷 11）；新增 `fingerprint_expected_revision` 把派生基础修订排除出幂等指纹（S2）；新增公开 `apply_mutation` |
| `domain/writes.py` | 新增 `Capability.INGEST`，与 `REVIEW` 互不包含 |
| `domain/knowledge.py` | 新增 `ReviewDecisionRecordInput`（批准的同事务裁定载荷）；`CONTRACT_VERSION` 单一来源 |
| `application/knowledge.py` | 简介默认只聚合 personal 并保留验证／陈述类型（R2）；索引预算按真实序列化计量（R3）；`review` 基础改用当前最新修订、资格校验移入事务（S2／S3）；`set_state` 载荷去掉动态 `previous_state`（S1） |
| `adapters/sqlite/knowledge.py` | `list_pending` 返回全部未裁定提案（R1）；简介查询补 `verification_state`／`statement_type` |
| `application/backup.py` | 4 张知识表纳入备份计数与指纹核对（漏加会让改值型篡改不被发现） |
| `adapters/sqlite/repository.py` | 新增 `read_subject_history_page`（跨 `subject_kind` 读历史）；取值收窄函数改为转出 |
| `cli.py` | 退出码改为从 `exitcodes` 导入并重新导出；注册 `knowledge` 子命令；参数解析失败在 `--json` 下也返回结构化错误（C1） |
| `cli_knowledge.py` | `profile` 新增 `--partition`；`retire`／`restore` 默认幂等键按次生成（S1）；序列化与预算共用同一函数（R3） |
| `tests/test_desktop_preferences.py` | 把硬编码的“迁移 1 个”改为按 `LATEST_SCHEMA_VERSION - 9` 推导 |
| `scripts/check.ps1` | 把 `tools/knowledge_acceptance.py` 纳入格式／lint／严格类型检查范围 |
| `docs/EXTENSION_CONTRACTS.md` | 应用入口契约细化；新增第 9 节并随本轮修复更新 |
| `docs/KNOWLEDGE_CLI_CONTRACT.md` | 调用说明随本轮修复更新（参数位置、简介范围、幂等语义、预算计量、失败协议） |
| `CONTEXT.md` | 补充分区／简介／索引项／来源性质／停用等术语 |
| `README.md`、`docs/TASK_PLAN.md`、`docs/plans/PERSONAL_MEMORY.md`、`docs/verification/DESKTOP_UI_BASELINE.md` | 同步状态、入口与 schema 版本表述 |

**未修改**：全局 `<USER_HOME>/.dsh\AGENTS.md`、`<USER_HOME>/.codex\AGENTS.md`、任何接入配置、日程工作树、`docs/research/MEMOS_LEARNING_NOTES.md` 的既有实测结论（仅按任务书修正口径与结论强度）。

## 2. 集中验收结果

脚本 `tools/knowledge_acceptance.py` 以**同一个 CLI、同一个数据目录**跑完整闭环，两侧用同一实现（模拟 DSH 与 Codex 两个调用者）。13 个阶段全部 PASS：

| # | 阶段 | 核对结果 |
| --- | --- | --- |
| 1 | DSH 从合成材料提取并入库 | 3 条忠实内容均 `requires_review=false` 直接入库 |
| 2 | Codex 查简介 | 两分区各 2／1 条；**响应不含正文字段** |
| 3 | Codex 查索引 | personal 只返回 `{k-commute, k-project}` 且 `partition` 全为 personal；general 只返回 `{k-git}`；**两字中文 `通勤` 命中**；索引响应不含正文 |
| 4 | 按需读正文 | 读到正文，且返回来源 `source_id`／`source_version`（来源可追溯） |
| 5 | 重复提交 | 同键同载荷重提 `status=reused`、引用同一修订；同键换载荷 `IDEMPOTENCY_CONFLICT`(5)；已存在条目省略 `expected_revision` → `REVISION_CONFLICT`(5) |
| 6 | 冲突修订 | `origin=correction` + `supersedes_revision=1` → `requires_review=true`，写入 r2 待审 |
| 7 | 待审不污染正式读取 | 索引仍只显示 r1 且 `published_state=published`；`read-body r1` 仍是原正式正文；`list-pending` 能发现 r2 |
| 8 | 用户裁定（批准） | 产生**新正式修订 r3** |
| 9 | 两边读取一致 | DSH 与 Codex 各自调用后读到**同一 r3**；r3 正文为更正后内容；**r1 旧正式修订仍可回查** |
| 10 | 停用 | 停用条目不再出现在索引与简介；`read-body` 标记 `state=retired` 且正文仍可回查；`history` 含 `knowledge.retire` |
| 11 | 分页与预算 | 默认返回 5 条；给出 `next_cursor`；两页无重复；报告 `budget_bytes` |
| 12 | 重启一致 | 重新打开同一数据目录后索引一致（已停用项仍不出现） |
| 13 | 备份恢复一致 | 备份清单 schema 正确；恢复报告 `is_consistent=true`；恢复目录的索引与正文与源库一致 |

## 3. 完成依据逐项对照

任务书 §节点二 表的六项要求与证据：

| 要求 | 实现落点 | 证据 |
| --- | --- | --- |
| 唯一事实源 | 复用现有 SQLite 与 `asset`／`asset_revision`；知识分区是其上的补充字段，不建第二套资产表 | `knowledge_entry` 有指向 `asset` 的外键；未新增正文本体表（正文仍在 `asset_revision.statement`） |
| 简介与分区 | `partition ∈ {personal, general}` 是**显式字段**，与 `AssetKind` 独立；标签只辅助查找 | `test_partition_is_independent_of_tags`；简介由正式 `active` 条目有界聚合且带 ID／修订 |
| 索引优先 | 索引默认 5 条、含 ID／标题／摘要／分区／标签／来源版本／时间／修订／发布与验证状态；正文另按 ID＋修订读取 | `test_default_limit_is_five`、`test_index_never_contains_body_text`、`test_cursor_pages_through_without_loss_or_duplication`、`test_index_response_is_within_budget` |
| 自动积累 | 提交按**规则**决定是否待审；受控用例把忠实无冲突内容直接入库 | `test_faithful_submission_is_published_directly`、`test_inference_submission_requires_review`、`test_correction_requires_review_even_with_review_capability`；演示阶段 1／6 |
| 修订与维护 | 更正保留旧版与依据；待审不替换正式内容；支持裁定、停用与回查；重复提交与中断不丢原正式版 | `test_approve_creates_new_published_revision_and_keeps_pending_evidence`、`test_reject_keeps_published_version_and_records_reason`、`test_pending_revision_does_not_hide_published_content`、`test_same_content_resubmission_reuses_result`；**中断另由 4 项专项回归覆盖**：`test_interrupted_publish_keeps_previous_published_revision`、`test_interrupted_review_leaves_no_decision_record`、`test_interrupted_first_publish_leaves_no_half_written_entry`、`test_interrupted_approval_does_not_strand_the_candidate` |
| 双 Agent 接入 | 两边调用同一 CLI、同一实现、同一数据目录，遵循同一状态与预算；返回结构化结果与明确错误 | 演示阶段 9 两侧独立调用读到同一结果；错误响应带稳定 `code` 与非零退出码 |

**离线关键词／标签检索**：`--query`（标题／摘要／标签字面子串，大小写不敏感）与 `--tag`；**中文字面检索不冒充语义检索**，文档与响应字段均如此声明。**未部署任何本地模型**。

## 4. 实现过程中发现并修复的缺陷

以下都是**实现过程中自查或被测试捕获**的真实缺陷，不是事后追认：

| # | 缺陷 | 后果 | 修复 |
| --- | --- | --- | --- |
| 1 | 索引查询用 `JOIN` 挂标签 | 多标签修订会产生**多行**，导致 `LIMIT` 少返回条目、同一资产在分页中重复出现 | 改为相关子查询 `group_concat`，每个资产恒为一行 |
| 2 | 续查比较写成了同向元组比较 | 排序是 `created_at DESC, asset_id ASC`，两个字段同向会让**时间并列的条目被永久跳过** | 改为 `created_at < ? OR (created_at = ? AND asset_id > ?)` |
| 3 | 过滤待审时仍取 `MAX(revision)` | 存在更新待审修订时，该资产会先被限定到待审再被过滤掉，**连已有正式内容一起消失** | `_latest_revision_only(published_only=...)`，按是否过滤待审决定限定条件 |
| 4 | 元信息与修订分两次事务写 | 会出现「修订已提交、幂等已记录、但索引里查不到」的静默不一致，且重试因幂等复用**永不修复** | 元信息与分区并入 `publish_asset_revision` 的**同一事务** |
| 5 | 停用事件记为 `ASSET`，而历史只查 `REVISION` | 停用后 `history` **查不到停用事件**——「管了但查不到」比没有审计更糟 | 新增 `read_subject_history_page` 跨类型读取；`test_history_includes_retire_event_not_only_revisions` 为回归 |
| 6 | 查重未排除刚写入的条目自身 | 新条目必然命中自己并占掉一个候选位，把真正的重复候选挤下去 | 增加 `exclude_asset_id` |
| 7 | 停用引用的修订号为 0 | 0 不是合法修订（`Revision` 从 1 开始），幂等复用还原引用时会出错 | 改为取当前最新修订号 |
| 8 | `INGEST` 与 `REVIEW` 混用 | 若按“已批准规则自动入库”授予 `REVIEW`，「自动积累」路径就能批准任意待审提案 | 拆成两个互不包含的能力；`submit` 只给 `INGEST`，`review` 只给 `REVIEW` |
| 9 | 私有方法跨层调用 | 应用层调用 `WriteCoordinator._execute`，加 `# noqa` 绕过检查，属脆弱接线 | 新增公开 `apply_mutation`，复用同一套权限／幂等／审计语义 |
| 10 | 取值收窄函数在仓储里私有重复定义 | 共享知识仓储需要同一套规则，导致重复实现或跨层导入私有名 | 抽到 `rowvalues.py` 作为唯一定义处，`repository.py` 以原名转出 |
| 11 | **「批准」提交分成两次事务**（发布修订一次、写裁定留痕一次） | 若在发布成功之后中断，会留下「新正式修订已 current、但无裁定留痕」的状态；且被裁定的那个待审修订因为不再是最大修订而从 `list_pending` **永久消失**，既不能批准也不能驳回，重试又因幂等而永不补齐——即「管了但查不到」且**不可恢复** | 新增 `ReviewDecisionRecordInput` 与 `AdditionalAuditEvent`，把裁定留痕与正式修订并入**同一事务**提交；批准路径不再分两次写 |

**第 11 项是本节最严重的一条**，因为它产生的是**不可恢复**状态（重试也无法修复），而不是仅少一条记录。它由一次主动探针发现——先让第 1 次 `add_event` 成功、第 2 次失败，以精确模拟「修订已写、留痕未写」；修复前输出为「新修订 = 5、裁定记录数 = 1、待审列表 = 空（孤儿）」，修复后为「新修订 = 4（未产生）、索引仍指向 3、待审列表 = [4]（可重新裁定）」。回归用例 `test_interrupted_approval_does_not_strand_the_candidate` 已确认对修复敏感（临时撤销修复即失败）。

另有一处**既有测试的过期断言**：`test_desktop_preferences.py` 硬编码「从 v9 恢复后应用 1 个迁移」，新增 v11 后失效。已改为按 `LATEST_SCHEMA_VERSION - 9` 推导，避免每次新增迁移都要改测试。

## 5. 全局规范与接入差异草案（**未应用，待审核**）

按任务书：「全局 AGENTS 及接入配置只提交差异草案，获单独审核后应用」。以下为**草案文本**，本轮**未写入**任何全局文件。

### 5.1 `<USER_HOME>/.dsh\AGENTS.md` 追加段

```markdown
## 共享知识库（个人记忆与通用知识）

- 需要个人背景或已保存经验时，先查简介／索引，再按选中的 ID 与修订读取正文；不要凭印象作答。
- 入口：`experience-core knowledge <子命令> [子命令参数] --json`。
  调用方法与字段见 `<REPO_ROOT>\.worktrees\indexed-knowledge\docs\KNOWLEDGE_CLI_CONTRACT.md`
  （按需读取该文件，不要把整份手册或全库正文注入上下文）。
- 稳定可执行文件路径与共享数据根**由用户确定后填入**；在此之前使用工作树内的
  绝对路径调用，例如
  `<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe`。
- 待审正文**先征询用户，获准后再按指明的具体修订读取**；读取后必须把 `pending_review`
  与 `unverified` 标记一并带上，不得把待审或未验证内容当作正式依据。
- 写入前先查重（`search-index --query`）；忠实且无冲突的知识可直接入库，新推断与更正一律待审。
- 自动提取只处理**当前已授权的对话或用户选定的材料**；不扩大为扫描私人记录，不自行裁定冲突，
  不把重复转述当作新证据。正式、待审、未验证、已停用四种标记随使用保留。
- 已停用或已纠正的内容不再引用；派生内容保留来源与来源版本关联。
```

### 5.2 `<USER_HOME>/.codex\AGENTS.md` 追加段

同上（**同一组规则**，两份文件保持一致）。Codex 侧同样以 CLI 为入口，只是由 Codex 自行调用以形成自己的回执。两侧的具体可执行路径可各写各的，规则正文应一致。

### 5.3 接入配置差异

- **本轮不需要新增任何接入配置**：入口是 CLI，两边都用既有 shell 工具执行，不涉及 MCP server、令牌或端口。
- **稳定安装位置与共享数据根仍待用户确定**：调用说明里当前给的是工作树内的绝对路径；`experience-core` 未在本机 `PATH` 上，因此草案不假设存在一个现成的命令名。
- 关于 MCP：本轮**不采用**，也未做任何连接验证。先前草案中「DSH 侧需 insert 哪个插件、Codex 侧 `Authorization` 只能用某种字段」等推论**已删除**——它们来自未连接验证的配置调研，不适合作为接入规范；确需 MCP 时另行提交经过实际回执验证的方案。

## 6. 剩余范围与未完成项

- **双 Agent 同库读取已互证，但「各自实际调用」仍需两侧回执齐全**：DSH 已在 Codex 保留的合成库上执行 Codex 给出的两条只读命令，结果与其基准一致（见第 10 节），因此「两边访问同一持久库」成立。但**任务要求的仍是两侧各自发起调用**；DSH 侧回执见本记录，**Codex 侧修复后复验回执待其自行产生**，不因本次互证而宣布双端完成。
- **未接入自动提取流水线**：第 9 节的提取由当前会话 AI 完成、程序侧接收结构化候选。**没有**接入「由当前 AI 自动提取并提交」的常驻流程，也不启动项目模型通道。
- **未做界面**：本轮不改日程双卡或主控界面；`docs/plans/PERSONAL_MEMORY.md` 里“主控提供统一维护入口”的桌面目标仍待日程工作树后续接入。
- **未做迁移**：现有日程／技能运行数据原样保留，未迁移任何既有知识；共享库与日程库目前是两个独立数据目录。
- **本候选未合入 main、未推送**：它含已验收但未合并的日程代码，**不能整树合入 main**；集成时须区分知识库差异与上游日程差异。
- 检索仍是字面子串 + `LIKE`，无 FTS／向量；规模上升后需另行评估（本记录不声称大规模性能）。

## 7. 复现方法

```powershell
# 环境（仅首次）
pwsh -File scripts/setup-env.ps1

# 全部检查：Ruff format/lint + mypy 严格类型 + 800 项测试
pwsh -File scripts/check.ps1

# 单独跑共享知识测试（应用层）
.venv\Scripts\python.exe -m unittest tests.test_knowledge -v

# 真实子进程契约测试（覆盖 console script 才走的 argv=None 路径）
.venv\Scripts\python.exe -m unittest tests.test_knowledge_cli_subprocess -v

# 集中验收（合成资料端到端，13 阶段）
.venv\Scripts\python.exe tools/knowledge_acceptance.py

# 按 Codex 报告原始步骤独立重放（11 项断言，含 6 轮并发裁定）
.venv\Scripts\python.exe tools/knowledge_codex_replay.py

# 第二轮两处 P2 的复核（旧重复裁定升级、简介预算）
.venv\Scripts\python.exe tools/knowledge_p2_recheck.py

# 手工试用手感（合成库）
experience-core store init --data-dir <合成目录>
experience-core knowledge submit --data-dir <合成目录> --json `
  --asset-id k-demo --partition personal --origin faithful `
  --title "示例" --summary "示例摘要" --source-name "合成材料" --body-file <正文.md>
experience-core knowledge search-index --data-dir <合成目录> --json
```

**注意**：`--data-dir` 必须指向独立合成目录；不要把日程运行库 `data/scheduler/` 作为试验目标（任务书要求，本轮亦如此执行）。

## 8. Codex 复核（`logs/CODEX_KNOWLEDGE_REVIEW_20260921.md`）与逐项修复

Codex 复核首轮候选 `c10d45b`，结论「需修复，暂不通过整体验收」。以下 7 项缺陷与 1 项证据缺口**已全部修复**；每项都先复现、后修复、再补回归。

| 编号 | 级别 | 缺陷 | 根因 | 修复与证据 |
| --- | --- | --- | --- | --- |
| S1 | P1 | 「停用→恢复→再停用」返回成功但状态仍是启用 | 默认幂等范围永久固定为「操作＋条目」，而指纹又含执行时读到的 `previous_state`；第三次停用命中第一次的记录被当成重试静默跳过 | 幂等载荷只留请求语义（`state`），默认键改为**每次调用生成**；显式键仍可安全复用。回归 `test_retire_restore_retire_ends_retired`、`test_cli_retire_restore_retire_actually_retires`、子进程 `test_retire_restore_retire_over_subprocess`；实测三次依次 `retired/active/retired` |
| S2 | P2 | 成功批准后同键原样重发报错而非复用 | 裁定资格校验在幂等查询**之前**；且批准的基础修订用派生值（按本次执行变化），使同一请求两次指纹不同 | 资格校验移入写事务；新增 `fingerprint_expected_revision`，以被裁定的候选号参与指纹。回归 `test_successful_approval_is_reusable_with_the_same_key`；实测首次 `applied`、重发 `reused` |
| S3 | P1 | 同一修订可同时留下批准与驳回 | 资格只在事务外查询，两线程可各自读到「未裁定」后都提交；表无唯一约束 | 唯一索引 `ux_knowledge_review_one_decision`（迁移 v12）把「一个修订至多一条裁定」变成**数据库不变量**，并在事务内复核给出可读冲突。回归 `test_opposite_decisions_conflict_at_the_database`、`test_rejection_after_approval_is_rejected`；并发探针实测两侧只一条成功 |
| R1 | P2 | 同时存在 r2、r3 时列表只显示 r3，r2 无法批准 | 待审查询沿用了「每资产只取最大修订」；批准又拿候选号当版本竞争基础 | `list_pending` 返回**全部**未裁定提案；批准基础改用当前最新修订。回归 `EarlierPendingProposalTest` 三项；**在 Codex 保留的真实探针库副本上**实测 r2、r3 都可见，且 r2 可成功批准 |
| R2 | P2 | 简介混入 general，且丢失未验证／陈述类型标记 | 聚合遍历全部分区；查询未取 `verification_state`／`statement_type` | 简介默认只聚合 `personal`（`--partition` 可显式扩展）；每项补两个标记。回归 `test_profile_defaults_to_personal_only`、`test_profile_keeps_verification_and_statement_type`、`test_profile_can_include_general_when_explicitly_requested` |
| R3 | P2 | 声明 8192 字节，实际索引对象 8284 字节 | 只累加紧凑单项 JSON，漏掉包装字段与续查令牌；且 `bytes_used` 用占位值估算，位数与实际不符 | 预算改为按**整份最终序列化结果**计量（含真实令牌与真实 `bytes_used` 位数），计量与输出共用 `serialize_response`。回归 `test_actual_serialized_response_never_exceeds_the_declared_budget`（此用例在修复过程中又抓出 8208 > 8192 的残留）、`test_budget_truncation_still_allows_continuation`、子进程 `test_index_budget_holds_for_the_serialized_response`；实测声明值＝实际值 |
| C1 | P2 | `--json` 下非法参数不返回结构化错误 | argparse 直接写 usage 并 `sys.exit`，绕过了 JSON 处理；且 `_requests_json` 在 `argv=None`（真实进程入口）时判为假 | 拦截 `SystemExit` 并在 JSON 模式补结构化错误；`_requests_json` 回退到 `sys.argv`。回归 `test_parser_error_is_structured_in_json_mode`、子进程 6 项 |

**R4（自动提取证据缺口）已补**，见第 9 节。

### 按 Codex 原始步骤的独立重放（11 项，全部通过）

上表的回归用例是我自己写的，措辞与数据形状可能与 Codex 的复现不同。因此另做一次**独立重放**：
严格按 Codex 报告里描述的调用顺序与数据形状（CLI 序列、显式幂等键 `cx-review-r2`、并发相反裁定、
10 条 460 字 ASCII 摘要、`--partition unknown`）在修复后的代码上重跑，共 11 项断言全部通过：

| 项 | 重放结果 |
| --- | --- |
| S1 CLI 序列 `retire → retire → restore → retire` | 四次都 `applied`，**最终状态 `retired`** |
| S2 批准后同键原样重发 | 首次 `applied`、重发 `reused`（不再是「已有裁定记录」错误） |
| S3 并发批准与驳回 | **重复 6 轮，每轮该修订都只有一条裁定记录**（3 轮 approved、3 轮 rejected，取决于竞争胜者；无一轮出现两条） |
| R1 两个待审提案 | `list-pending` 返回 `[2, 3]`；批准 r2 `exit=0` |
| R2 简介范围与标记 | 分区只有 `['personal']`，不含 `cx-general`；首项 `unverified/fact` |
| R3 10 条 460 字摘要 | 实际 **4243** 字节、声明 **4243**、上限 8192（差额 0） |
| C1 非法分区 | `exit=2` 且 stdout 为 `INVALID_INPUT` 结构化 JSON |

S3 之所以要重复多轮：它是**时序相关**的，单次通过不足以说明不变量成立；唯一索引使任何交错
都不可能产生两条记录，因此 6/6 通过是可预期的结果，而修复前该探针能稳定复现两条并存。

### 修复过程中新增的两处认识

1. **进程内测试测不到 CLI 协议问题**。C1 只在安装后的 `experience-core.exe` 上复现：真实入口调用 `main()` 时 `argv=None`，而我的单元测试总是显式传列表，于是把 bug 藏住了。因此新增 `tests/test_knowledge_cli_subprocess.py`，只经 `sys.executable -m experience_core.cli` 起子进程断言真实退出码与 stdout。已用「临时撤销修复」证明该文件会失败（`stdout 不能为空`）。
2. **预算计量本身就容易再错一次**。第一版修复改用「真实令牌 + 占位 bytes_used」，随即被自己的新用例抓出 8208 > 8192——占位与实际位数不同。最终改为构造**最终响应对象**并迭代到不动点，且让 `_fit_index_budget` 直接返回该对象，使调用方无法再拼一个可能超预算的响应。

### Codex 对全局 AGENTS 草案的意见（已采纳，草案见第 5 节）

1. 占位符 `<共享库>` 与「现成可执行文件」表述不成立 → 草案改为写明稳定可执行路径与共享数据根**仍待用户确定**，并给出当下可用的绝对路径示例。
2. 「引用时带标记」不足以表达已批准的加载规则 → 草案补「待审正文先征询，再按获准的具体修订读取」。
3. 需说明自动提取的授权边界 → 草案补「只处理当前授权对话／选定材料；写前查重；正式／待审／未验证／停用标记随使用保留；不扩大为扫描私人记录或自行裁定冲突」。
4. 删除尚未采用、未连接验证的 MCP 推论 → 草案已删除该段（尤其不再因某字段被拒就断言 `Authorization` 只有一种配置方式）。

## 9. 自动积累回执（R4，合成材料）

按任务书「不能只演示预填候选」，本轮由**当前 AI（DSH）实际阅读合成材料后提取**，再经真实 CLI 提交与读回。材料与库都在 `data/dsh-extraction-20260921/`（合成，未入库）：

| 步骤 | 实际结果 |
| --- | --- |
| 1. 阅读材料并提取 | AI 从 `material.md` 提取 5 条忠实条目（①通勤 ②咖啡因 ③项目 ④工作习惯 ⑤Git 技巧，均标注来源节）、1 条推断（通勤时间稳定性偏好）、1 条更正（改走公交专线） |
| 2. 提交前查重 | `search-index --query 通勤` 当时为 0 命中 |
| 3. 忠实条目入库 | 5 条 `origin=faithful` 全部 `requires_review=false` 直接入库 |
| 4. 推断待审 | `origin=inference` → `requires_review=true`，默认索引不可见、`list-pending` 可见 |
| 5. 查重回显 | 重复转述提交后 `duplicate_candidates=[x-commute]`，未自动合并 |
| 6. 冲突修订 | `origin=correction` + `--supersedes-revision 1` → r2 待审，**原正式正文未变**（读回仍是地铁二号线） |
| 7. 待审未污染读取 | 默认索引里 `x-commute` 仍为 r1 `published` |
| 8. 裁定批准（**程序模拟，非人工授权**） | 产生新正式 r3；索引指向 r3，正文为更正后内容（公交专线） |
| 9. 旧版可回查 | `read-body r1` 仍返回原文 |
| 10. 简介 | 默认只 `personal`，每项带 `verification=unverified` 与 `type=fact` |
| 11. 重启一致 | 新进程读取同库，条目数与 r3 指向不变 |
| 12. 历史 | `asset.publish r1/r2/r3` + `knowledge.review.approve r2` |
| 13. 收尾：整理重复旧条目（Codex 复验要求） | 用既有维护入口 `retire` 停用重复的 `x-commute-dup:r1`；简介与默认索引此后只剩 `x-commute:r3`（公交专线），**不再互相矛盾**；该条目 `read-body` 仍可回查，未删除任何证据 |

**如实说明（两点，避免把程序结果当成授权）**：

1. 第 1 步的提取由**当前会话的 AI**完成，程序侧看到的是结构化候选；本轮**未调用项目模型通道**（任务书不要求，也不授权启动项目模型）。因此这份回执证明的是「提取后的提交—查重—待审—裁定—读回」链路可用，**不等于**已接入自动提取流水线。
2. 第 8 步的「批准」是**程序调用成功**，**不构成人工授权**。它只证明裁定链路可用（留痕、事务性、幂等），不证明有真人审阅过该合成提案——本轮没有可核验的用户决定。真实人工裁定应在用户试用时完成；本记录**不追认**该次模拟为人工审核。

## 10. 与 Codex 的同一持久库读取比对

Codex 在本轮复核中保留了一个合成库
`data/codex-knowledge-review-20260921/shared`，并给出两条只读命令请 DSH 在同一库上执行。
DSH 已按要求执行，结果与其给出的基准一致：

| 项 | Codex 基准 | DSH 实测 |
| --- | --- | --- |
| `search-index --partition personal --query cx-personal` | `asset_id=cx-personal`、`revision=1`、`partition=personal`、`published_state=published`、`verification_state=unverified` | 完全一致（退出码 0，单行 JSON） |
| `read-body --asset-id cx-personal --revision 1` | 来源 `knowledge-source-cx-personal` v1，正文含「虚构用户甲偏好地铁二号线通勤」 | 完全一致（正文为该句，来源版本 v1） |

**这证明两条**：一是 DSH 与 Codex 确实访问同一个持久库、读出同一结果；二是「同一个 CLI 换一个 Agent 调用」不需要任何额外适配。

**但不等于双端验收完成**：上述两条是 **DSH 发起**的调用（执行 Codex 给的命令）。任务书要求 DSH 与 Codex **各自**产生实际调用回执，因此仍以第 6 节的表述为准——Codex 侧复验回执待其自行产生。

另外，R1 的验证正是在该库的**隔离副本**上做的（`data/dsh-r1-verify-20260921`，验证后已删除）：修复前 `list-pending` 只返回 r3，修复后 r2 与 r3 都在列表中，且 r2 可被成功批准。**未改动 Codex 的原始物证目录**。

## 11. 第二轮复验（`logs/CODEX_KNOWLEDGE_RECHECK_20260922.md`）与两处 P2 修复

Codex 复验 `8404793`，确认上轮 7 项全部关闭（S1／S2／S3、R1／R2／R3／C1 逐一复验通过），
并新报 2 项 P2。两项均已复现、修复、补回归；**Codex 对第 11 节的其余结论也已按第 9 节处理**
（重复旧条目已用既有入口整理、模拟裁定已改标）。

| 编号 | 级别 | 缺陷 | 根因 | 修复与证据 |
| --- | --- | --- | --- | --- |
| P2-1 | P2 | 含旧并发裁定的 v11 库升级时抛未分类异常 | v12 的唯一索引直接建在既有数据上；旧版本允许同一修订留下两条相反裁定，冲突时抛裸 `sqlite3.IntegrityError`（traceback、退出码 1），绕过「可预期失败返回退出码」契约 | 给 `Migration` 增加可选的**只读前置校验**；v12 在建索引前检查历史冲突，报出具体 `asset_id:rN（条数）` 并抛 `StorageFailedError`。**不删改任何证据行**，库停在 v11、索引未创建。回归 `test_duplicate_review_decisions_block_the_unique_index_migration`、`test_migration_precheck_is_not_part_of_checksum`、`test_clean_library_still_upgrades_to_latest`；实测真实 CLI `store init` 退出码 3、schema 仍 11、两条裁定保留 |
| P2-2 | P2 | 简介 4 KiB 预算按紧凑单项累计，实际响应超限 | `profile()` 累加的是单项紧凑 JSON，漏掉分区包装、条目数组、`bytes_used`／`budget_bytes` 与分隔符；实测声明 3996 而真实响应 4260 | 复用索引预算的同一套做法：构造最终响应对象、迭代到不动点后返回该对象，使调用方无法再拼超预算响应。回归 `test_profile_response_never_exceeds_the_declared_budget`、`test_profile_budget_keeps_at_least_one_item`、`test_profile_budget_reports_used_bytes_for_empty_library`、`test_profile_keeps_every_requested_partition_section`；实测真实可执行文件下声明＝实际＝3576 ≤ 4096 |

两项回归都用「临时撤销修复」验证过敏感性：撤销 P2-1 后用例以裸 `sqlite3.IntegrityError`
失败，撤销 P2-2 后用例报 `4218 字节 > 4096`。

**P2-1 在 Codex 自己的物证上复验**（比自建用例更有说服力）：对
`data/codex-knowledge-recheck-20260922/migration-conflicted` 的**隔离副本**执行真实
`experience-core store init`，得到退出码 3 与可读错误
`existing duplicates at cx-race:r2（2 条）`；副本仍为 `user_version=11`，`approved` 与
`rejected` 两条裁定都在，唯一索引未创建。**未改动 Codex 的原始物证目录**（其最近写入时间
早于本次复验）。

**顺带删除的死代码**：`_json_size()` 原先只服务简介预算，且**本身就是误导**——它用
`separators=(",", ":")` 的紧凑编码，与 CLI 真实输出（默认分隔符）不同，正是 P2-2 的成因之一。
两项预算现在共用 `serialize_response()` 单一编码路径，该函数已无引用并被移除。

另外修掉一处**我自己引入的缺陷**：上一轮用 PowerShell 批量替换时，在 `test_knowledge.py`
写入了一个字面 `\n`，使紧随其后的分区断言变成注释的一部分而被**静默禁用**。已修正该行并
全库扫描确认无同类残留。

## 12. 用户调整简介预算为 8 KiB（2026-09-23）

用户在了解简介预算用途后明确要求“改到 8k”，随后要求验收。固定基线为 `e1590b50875d4c7260fcad7042da07091f1c735e`。本节由 Codex 实施并实测；只调整个人简介预算，不改索引／正文预算、存储内容、数据库结构或发布规则。

代码候选：`d9281d57300d05366d969e9593b63a383aa3afe2`；此后仅补本段审查记录。以 `git diff e1590b50875d4c7260fcad7042da07091f1c735e...d9281d57300d05366d969e9593b63a383aa3afe2` 做独立双轴只读复核：**Standards 0 项新增发现（无最高级别），Spec 0 项发现（无最高级别）**。结合下列实测，本次 8 KiB 调整验收通过；不扩大为整个 A1 或正式安装完成。

- `PROFILE_MAX_BYTES`：4096 → **8192**。计量仍包含整份真实 JSON 响应，截断行为保持。
- 调用说明和扩展契约同步为 8 KiB。此前 4 KiB 验证记录保持原值，不改写历史测量。
- 原预算回归扩为 12 条以真正触发新上限；新增真实子进程用例，验证大于 4 KiB 的单条完整返回、两条合计过长时截断、元信息与未验证标记保留。

| 验证 | 实测结果 |
| --- | --- |
| `python -m unittest tests.test_knowledge tests.test_knowledge_cli_subprocess -q` | **85 项 passed，28.603 秒** |
| `pwsh -NoProfile -File scripts/check.ps1 -SkipTests` | Ruff format／lint、mypy passed，85 个文件 |
| `python -m tools.knowledge_p2_recheck` | passed；12 条样例返回 11 条，实际＝声明＝7674 字节，预算 8192，`truncated=true`；此工具为进程内 CLI 调用 |
| 实际 `experience-core.exe` 只读查询旧六条边界合成库 | 返回 6 条，实际＝声明＝4260 字节，预算 8192，`truncated=false` |
| 实际 `experience-core.exe` 只读查询旧 Unicode 单条合成库 | 返回 1 条，实际＝声明＝5127 字节，预算 8192，`truncated=false`；较旧值 5126 多一字节来自 `false` 比 `true` 多一个字符 |
| 回归敏感性 | 测试内临时将应用层预算替回 4096：新增单条用例出现 1 个预期失败（`4096 != 8192`），无异常错误；不修改产品文件 |

本次仅用合成库。实际可执行入口是工作树环境内 `.venv/Scripts/experience-core.exe`，不是新构建的正式安装包；原 wheel 仍是旧候选，安装与规则接入另按已批准步骤继续。源代码改动不代表安装已更新。

上次复核工具的 `sys.path` 与导入即执行两项 P3 仍是已记录的非发布阻塞，不在本次预算调整中扩改。

## 13. 源码自用启用（2026-09-23）

用户在“准备测试部署”后明确“不用安装包，自用”。据此取消本次 wheel 构建、独立安装及解释器复制，直接复用当前工作树环境；此前正式数据目录与两份全局规则的条件授权继续适用。本次产品代码仍为 `d9281d5`，执行时文档 HEAD 为 `7369d33`，后续只有启用记录更新。

| 项目 | 位置／实际结果 |
| --- | --- |
| 共用源码入口 | `<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe`；Python 3.12.14，模块从该树 `src/experience_core` 加载 |
| 正式数据根 | `<USER_HOME>\AppData\Local\ExperienceCore\data\knowledge`，schema 12；知识、来源、修订及审计记录均为 0 |
| 初始一致性备份 | 正式根 `backups/knowledge/initial-20260923`，原文 0 份，各业务表 0 行 |
| 独立恢复验证 | 真实 CLI 恢复到本树 `data/knowledge-local-trial-20260923/restored-initial`；恢复报告一致，简介响应与正式空库完全相同 |
| 共用手册 | 正式根 `docs/KNOWLEDGE_CLI_CONTRACT.md`；使用、维护及回退见 `docs/LOCAL_USE.md` |
| 全局规则 | 已向 `<USER_HOME>/.codex\AGENTS.md` 与 `.dsh\AGENTS.md` 追加同一段共享知识规则；各增加 554 字符，原文件文本均为新文件的完整前缀，两段逐字一致 |
| 规则原件备份 | 正式根 `backups/integration/20260923/codex-AGENTS.md`、`dsh-AGENTS.md` |

实跑 `tools/knowledge_acceptance.py`，工作目录为仓库外的系统临时目录，13 阶段及附加回归全部通过，退出 0。脚本中的角色标签和裁定为程序模拟；不当作 DSH 新会话回执。完整输出留在正式根 `logs/source-acceptance-20260923.md`。

真实 CLI 对正式库执行 `store init/status`、`knowledge profile/search-index`、`store backup/restore`：均退出 0。简介返回 personal 空数组、`budget_bytes=8192`、`bytes_used=163`；索引为空、`bytes_used=141`。写入全局规则后，本 Codex 会话实际收到包含新共享规则的指令注入，并再次经指定入口读取同一空库。DSH 规则文件已更新，但其首次实际调用仍需本人会话执行，未由 Codex 代跑。

本次没有创建安装包、常驻服务或开机任务，没有导入合成／私人资料到正式库，没有改动日程运行库。源码运行依赖保留该工作树、`.venv` 和其解释器；后续代码更新会影响同一入口。撤销接入可移除两份 AGENTS 的新增段并保留数据；恢复资料先到新目录验证，不原地覆盖正式库。

## 14. 共享数据迁出 MSIX 私有目录（2026-09-23）

用户转交 DSH 的实际失败回执后，批准迁移到普通用户目录。基线为文档 HEAD `0739ccd`，产品代码仍为 `d9281d5`；本次只变更部署数据位置、接入规则和说明，不修改 Python、schema 或业务记录。

第 13 节的 AppData 路径和空库数量是启用时的历史记录。此后用户授权保存了 8 条真实记录；再由双方路径回执发现 MSIX 视图差异：Codex 内短 AppData 路径与 `Packages\\<CODEX_MSIX_PACKAGE>\\LocalCache\\Local` 下的实体路径返回同一文件 ID，DSH 则报告短路径不存在。因此不能把 Codex 侧读取成功当作跨应用接通证明。

| 项目 | 本次结果 |
| --- | --- |
| 新正式数据根 | `<EXPERIENCE_CORE_HOME>\data\knowledge`；由系统文件 ID 反查确认位于普通用户目录，不在 MSIX 容器内 |
| 一致性迁移 | 真实 CLI `store backup` → `store restore`，目标为不存在的新目录；原文引用全部可解析 |
| 数据基线 | schema 12；8 个资产、8 个修订、8 个来源、8 份原文、16 条审计事件、0 条待审；personal / general 各 4 条 |
| 内容核对 | 新旧 `profile` 完全一致；两区索引及所选 8 个 ID / r1 的正文、历史逐条一致；新 `imports` 副本也与 CLI 正文一致 |
| 新目录副本 | 原 `docs`、`imports`、`logs`、历史 `backups` 均复制保留；旧库与其资料没有删除或覆盖 |
| 新备份 | `<EXPERIENCE_CORE_HOME>\backups\knowledge\before-cutover-20260923` |
| 规则原件备份 | 新根 `backups/integration/20260923-msix-cutover`，含两份全局 AGENTS 和迁移前本机手册 |
| 入口切换 | 两份全局 AGENTS 指向同一新根与手册；新增固定路径失败时报告并停止的边界。当前 Codex 会话已实际收到新规则注入 |
| 双方联测 | Codex 已实际读取；DSH 对新路径的独立调用待其执行，未代跑或修改其访问策略 |

脱敏原始回执在 `<EXPERIENCE_CORE_HOME>\logs\msix-cutover-20260923.md`，使用与回退见同根 `docs/LOCAL_USE.md`。迁移保留所有旧来源 URI 和修订；历史实施快照不是当前运行配置。自动测试仍使用独立合成库，不将 DSH 私人镜像纳入此次资料。

**独立待修项**：用户转交的 DSH 回执称，数据库文件本身只读时 `sqlite3.OperationalError` 从开库处逃出，退出码 1，未符合结构化错误契约。该项尚未由 Codex 独立复现或修复；留给 DSH 在合成库上补回归，不为此次迁移改动真实库 ACL、切换日志模式或使用 immutable 接入。
