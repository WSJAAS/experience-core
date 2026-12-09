# 交付一验证记录：可靠的记忆更新与来源追溯

2026-10-03。范围与完成依据来自 [共享记忆更新项目书](../plans/KNOWLEDGE_EVOLUTION.md) §2。**本记录是 DSH 侧的实施自测**，不是 Codex 的审核结论；各项按项目书「完成依据」表逐行给出实际命令与结果。

| 项 | 值 |
| --- | --- |
| 工作树 | `<REPO_ROOT>\.worktrees\indexed-knowledge`（`codex/indexed-knowledge`） |
| 接续基线 | 现场提交 `0739ccd`（含此前未提交的技能裁定增量，实施前已确认 `check.ps1` 全绿：**820 项测试** + ruff + mypy） |
| **本项候选** | `798c605`（`feat(knowledge): 交付一 可靠的记忆更新与来源追溯`） |
| 本项候选范围 | schema v13（4 处结构 + 1 组新列）+ 候选组装领域层 + 知识应用／仓储／CLI 增量 + 33 项新测试 + 交付一验收脚本 + 契约文档增补 |
| 数据范围 | 全部使用**合成资料与独立临时库**；未读写正式库 `<EXPERIENCE_CORE_HOME>\data\knowledge`，未导入真实私人资料，未调用模型 |
| 未包含 | 桌面审核页面、语义／中文近义检索（属交付二）、长期摘要（属交付三）、真实私人资料、上云、推送；**未裁定任何真实待审内容** |

候选另含此前现场未提交的技能裁定增量（`cli_skill.py`、`SKILL_CLI_CONTRACT.md`、`test_skill_*` 等）：按「固定现有共用入口基线，区分已有候选和未提交增量，**保留现场工作**」的要求一并纳入，未做修改性重写。Codex 的两个规划文件（`docs/plans/INDEXED_KNOWLEDGE_DSH_HANDOFF.md`、`docs/research/INDEXED_KNOWLEDGE_PRODUCTS.md`）按原有约定**保持未跟踪**，未纳入候选。

## 1. 基线固定（项目书 §2 实现范围第 1 条）

实施前先核对现场状态并保留，未从旧 main 另写一份替代入口：

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 分支与提交 | `git -C <树> status --short --branch`、`git log --oneline -1` | `codex/indexed-knowledge`，`0739ccd` |
| 现场未提交增量 | `git diff --stat` | 7 个已跟踪文件修改 + 8 个未跟踪文件（技能裁定 CLI 等）**全部保留**，未 stash、未提交、未回退 |
| 基线健康度 | `pwsh -NoProfile -File .\scripts\check.ps1` | ruff format／check、mypy、**820 项测试**全部通过 |

本次改动叠加在上述增量之上；`scheduler-mvp` 等其它工作树的运行库与源码未触碰。

## 2. 需求到实现的落点

项目书 §2「实现范围」六条与代码的对应关系：

| # | 要求 | 落点 |
| --- | --- | --- |
| 1 | 固定基线、保留现场工作 | 第 1 节；无 stash／回退 |
| 2 | 经现有读取入口取得**正式**全文与目标基础修订 | 新增 `formal-text`（取 `is_current=1 AND published`）；`assemble-candidate` 自行从库读基准，调用方无法用自述代替 |
| 3 | 用正式全文与本次变化构造**完整**候选，列出新增／修改／删除及依据 | `domain/candidates.py`：句／行片段双向比对 + 逐条依据必填 + 长期约束核对；`submit --changes-file` 写入前先核对 |
| 4 | 结论与确切来源 ID／修订／定位关联；区分存档与未取得的上游 | `knowledge_revision_source_role`（含 `self_archive`）＋ `sources` 命令；角色外键指向既有来源关联 |
| 5 | 复用发布分流与写协调器；竞争／失败时原正式版不变 | 全部经 `WriteCoordinator`；`expected_revision` 与差异基准**分开**；核对失败在写入前抛出 |
| 6 | 经共享 CLI 读回正式版本、候选、来源与历史，区分陈述主体与验证范围 | `assertion_basis`、`verification_scope`、`evidence_state` 贯穿索引／简介／正文；`history` 含来源失效事件 |

## 3. 完成依据逐项验证（真实 CLI）

运行：`& .\.venv\Scripts\python.exe tools/knowledge_delivery1_acceptance.py` → **退出码 0，全部通过**。

该脚本经真实入口 `experience_core.cli.main` 逐步调用并读回结果（合成材料、临时库）。关键步骤与实测结果：

| 项目书完成依据 | 实测（节选） |
| --- | --- |
| 正式正文含长期约束，本次只新增近期结果 | `assemble-candidate` 返回 `base_revision=1`、`preserved_items` 含「必须保留」「不要」「适用范围」，`changed_items` 为空；**只给增量**时退出码 2 且 `INVALID_INPUT`，报文列出 5 处未声明的删除 |
| 多份摘要／同文不同经历／同名主体 | `sources k-commute r1` 返回 `role=primary, role_recorded=true`；未登记角色的来源按 `supporting` 回显并置 `role_recorded=false`，不冒充判断 |
| 修复方自测通过，尚无独立验收 | `--assertion-basis independent` 未给 `--verification-scope` → 退出码 2 `INVALID_INPUT`；`fixer_selftest` + 范围可入库，`read-body` 回读 `assertion_basis=fixer_selftest`、`verification_scope=修复方本机 3 项合成检查`、`verification_state=unverified` |
| 更正／新推断／待审未裁定／第二次修订 | r2 待审期间索引仍指向 r1（`formal-text` 亦为 r1）；随后更正提交为 r3，正式版仍是 r1；基于过期基准报 `REVISION_CONFLICT`（退出码 5） |
| 来源更正、撤回或定位不可解析 | `invalidate-source` 后 `affected` 列出 **r1 与 r2**（含待审提案）且均为 `invalidated`；`search-index`、`read-body` 同样带 `invalidated`；正文与历史**仍可回查**，`history` 含 `knowledge.source.invalidate` |
| 中断、失败和同键重试，随后备份恢复 | 核对失败的候选未留下任何修订；同键重提返回 `reused` 且修订号一致；备份／恢复 `schema=13`、`is_consistent=True`，恢复后失效状态、待审提案（r2、r3）与正文一致 |

补充：交付一验收脚本同时核对输出体积契约未受影响（`search-index` 仍守 8192 字节预算，既有断言继续通过）。

## 4. 自动化检查

```powershell
pwsh -NoProfile -File .\scripts\check.ps1
```

| 检查 | 结果 |
| --- | --- |
| ruff format --check | passed |
| ruff check | passed |
| mypy（`src` + `tests`，strict） | passed |
| unittest | **853 项通过**（接续基线 820 + 本项新增 33；`test_schema_version_is_twelve_and_consistent` 随版本号更名为 `..._thirteen_...`，数量不变） |

在**候选提交 `798c605` 上**复跑确认：`Ran 853 tests ... OK`，四项检查全部通过。

新增测试文件 `tests/test_knowledge_candidate.py`（33 项）按项目书「完成依据」六行分组：
`LongTermConstraintTest`、`EvidenceRoleTest`、`AssertionBasisTest`、`ConcurrencyAndReviewTest`、`SourceInvalidationTest`、`DurabilityTest`、`CliContractTest`、`VersionMismatchTest`、`SourceStateRecordTest`。

另有两个端到端验收脚本均通过（真实入口、合成库）：本项 `tools/knowledge_delivery1_acceptance.py`（退出码 0）与既有 `tools/knowledge_acceptance.py`（节点二 13 阶段，退出码 0，未受本次改动影响）。

**两项由测试发现的真实缺陷（已修，保留证据）**：

1. **继承证据关联缺失**：新修订只登记本次主来源，导致「材料 A 被撤回」只标记 r1，而 r2（内容大部分仍来自 A）看起来不受影响。已修为 `_inherit_evidence_links`：新修订继承上一修订的来源关联与角色（显式登记可覆盖）。若不修，`affected` 会漏报 r2。
2. **来源失效在资产历史里不可见**：失效事件主体是来源，而 `history --asset-id` 只读 REVISION／ASSET 两类事件，故该变更在资产历史中**完全消失**。已修为对每个受影响资产追加一条 ASSET 事件。

另有一处**设计纠正**：初版把 `assemble-candidate` 的差异基准与 `submit --expected-revision`（版本竞争基准）绑为同一值，导致「已有待审提案后再做更正」永远报冲突。项目书 §2 第 2 条明确两者分别处理（「已有待审候选不充当正式全文」），已改为分开并以 `test_diff_base_is_formal_text_while_competition_base_is_latest` 固定该语义。

### 4.1 实施中发现的正式库阻塞（需用户决定）

**现象**：本项把 schema 从 v12 升到 v13，而正式共享库
`<EXPERIENCE_CORE_HOME>\data\knowledge\experience_core.db` 仍停在 **v12**（实测
`PRAGMA user_version=12`、`source_state` 表不存在、`quick_check=ok`、内容完整）。由于全局
规则里的共享入口直接运行本工作树源码，读取路径会因此失败。

**修复前**：以 `sqlite3.OperationalError: no such table: source_state` 逃出入口，表现
为 traceback + 退出码 1，**违反**「失败返回结构化错误与稳定退出码」的契约——这与
`LOCAL_USE.md`「已知待修问题」记录的同一类缺陷同源。

**已修**：在 **CLI 边界**把逃出的 `sqlite3.DatabaseError` 转成分类错误，实测输出为

```json
{"ok": false, "error": {"code": "STORAGE_FAILED",
 "message": "database could not be read; it may need migration to the current schema
 or may be damaged (run 'store init' with this build to migrate). 底层错误：no such table: source_state"}}
```

退出码 `3`（存储故障），`--json` 与人类模式都只给一行可读错误，不再有 traceback。回归见
`VersionMismatchTest`。

**为什么不在 `StorageService.open()` 里强制版本一致**：初版确实那样做，结果**弄坏了
4 项既有迁移测试**（`test_migrating_to_intermediate_version_succeeds`、
`test_upgrade_renumbers_legacy_null_sequences_deterministically` 等）——迁移路径本身必须
能打开旧版本的库，在 `open()` 处一律要求最新版本会把正常升级和旧备份核对一起挡掉。
分类与提示因此放在**入口边界**，那是「结构化错误与稳定退出码」契约真正生效的地方。

**未做（需授权）**：**没有**迁移正式库。迁移会改动正式共享数据，按项目规则「讨论、
状态查询和验收默认只读」「正式切换入口前核对新旧能力、备份恢复及调用方」，该动作需
用户明确授权。已确认正式库**未被本次实施改动**（仍为 v12、`quick_check=ok`；全部测试
与验收都在临时合成库中运行；实施期间该库的既有写入来自其它并发会话，非本次操作）。

**让正式库恢复可用的命令**（先备份，再迁移）：

```powershell
$cli = '<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe'
$data = '<EXPERIENCE_CORE_HOME>\data\knowledge'
# ① 先取一致性备份（恢复点）
& $cli store backup --data-dir $data --to '<EXPERIENCE_CORE_HOME>\backups\knowledge\before-v13-20261003'
# ② 再迁移（只增不改；v1—v12 语句未改动）
& $cli store init --data-dir $data
# ③ 核对
& $cli knowledge profile --data-dir $data --json
```

迁移是**只增**的：新增 3 张表与 2 个列，既有行取默认值（`assertion_basis='unknown'`、
`verification_scope=NULL`），不重写任何既有内容。回退方式为从 ① 的备份恢复。

## 5. 结构变更（schema v13）

| 结构 | 用途 | 关键约束 |
| --- | --- | --- |
| `asset_revision.assertion_basis`（新列，默认 `unknown`） | 谁在说这句话 | CHECK 限定 6 个取值；既有行一律 `unknown`，**不回填推断** |
| `asset_revision.verification_scope`（新列，可空） | 验证范围／环境 | 未知为 NULL，不写空串冒充 |
| `knowledge_candidate_change` | 候选逐条差异及依据 | 主键 `(asset_id, revision, ordinal)`；`basis` 非空；外键指向修订 |
| `knowledge_revision_source_role` | 来源在某修订里的证据角色 | 外键指向 `asset_revision_source`，**不能凭空造引用** |
| `source_state` | 来源版本失效状态 | 未记录即视为 active；`reason` 非空；主键 `(source_id, source_version)` |

迁移为**只增不改**：v1—v12 语句未改动，既有库升级后旧记录保持原值。`application/backup.py` 的 `_COUNTED_TABLES` 同步加入 3 张新表（漏加会让改值型篡改不被发现）。

## 6. 契约与文档

- [调用说明](../KNOWLEDGE_CLI_CONTRACT.md)新增 3.8—3.12 节（`formal-text`、`assemble-candidate`、`sources`、`affected`、`invalidate-source`／`restore-source`），并在索引／简介／正文小节补记三个新字段与「未知保持未知」口径。
- `contract_version` 保持 `1`：本次只增字段与子命令，未改动既有字段语义或取值，既有调用方无需改动即可继续工作。

## 7. 剩余范围与未决项

### 7.1 正式库迁移：用户已决定暂缓（2026-10-03）

正式共享库仍停在 v12，而本工作树代码已到 v13。迁移会改动正式共享数据，已就此单独
请示，**用户决定：暂不迁移，等 Codex 审核本项候选后再一起做正式切换**（即下面的 B）。

因此当前状态是**已知且被接受的**：全局规则里的共享入口对 DSH 与 Codex 都会返回
`STORAGE_FAILED`（结构化、退出码 3，**不再** traceback），共享记忆在此期间不可读；
数据本身完好（`user_version=12`、`quick_check=ok`、169 资产／234 修订／489 事件）。
该失败是「明确报错」而不是「静默返回空结果」，也不会损坏任何数据。

- **A（未采用）**：先备份再迁移（按第 4.1 节三条命令），入口立即恢复可用。
- **B（已采用）**：暂不迁移，等 Codex 审核后一起切换。恢复可用的命令仍保留在第 4.1 节，
  切换时先取一致性备份再执行。

无论何时迁移，**正式库当前未被本次实施改动**，可随时按第 4.1 节核对。

**连带影响：本任务的收尾增量记忆尚未写入**。收尾步骤依赖共享入口，而入口在迁移前不可
用；按用户选择，收尾记忆将在迁移完成后按
本机 `<EXPERIENCE_CORE_HOME>/docs/TASK_CLOSEOUT_MEMORY.md` 补做
（届时把本项候选、实测结果与迁移决定作为 `general` 条目入库并读回确认）。**在写入前，
本项结论不存放在共享记忆中**，只以本记录与候选提交为准。

### 7.2 其它剩余范围

- **交 Codex 审核**：本记录是实施自测，按项目书写协调分工，审核结论由 Codex 在核对候选与证据后给出；两者分别保存。
- **`verification_state` 仍恒为 `unverified`**：本项新增 `assertion_basis=independent` 的表达能力，但**未**新增任何自动置为 `verified` 的通道——那属于「独立验证结论」，需真实独立验收证据，按原规则待审。
- **定位不可解析**：目前来源失效是**人工显式**操作（`invalidate-source`）。按任务计划原口径，在正式库上做失败注入不在本轮范围，因此「定位失效后自动标记」未实现；`source_text` 缺失仍由既有 `unreadable_text_locators` 报告。
- **旧待审提案的差异清单缺失**：v13 之前写入的待审修订没有 `knowledge_candidate_change` 行，`submit`／`review` 对它们的处理与既有一致（不回溯补写）。
- 交付二（中文检索与引用）与交付三（按需长期摘要）未开始；本项不构成其前置。
- 未推送、未合并 main、未改动全局 AGENTS。
