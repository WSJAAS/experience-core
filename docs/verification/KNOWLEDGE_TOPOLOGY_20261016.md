# 记忆四：DSH 主题检索与总结来源追溯 —— 核验记录

2026-10-16。按[共享记忆更新项目书第 5 节](../plans/KNOWLEDGE_EVOLUTION.md#5-交付四dsh-主题检索与总结来源追溯)实施。范围、样本和完成依据来自该节已确认的试点清单；本记录只报实际执行结果，未完成的步骤单列于文末。

## 核验范围

- 固定基础：`0b22f11ef12e8548b42a402c0ab3f2a65739d2c8`（`main`，已含第 5 节规划）。
- 工作位置：`.worktrees/knowledge-topology` / `codex/knowledge-topology`，独立 `.venv` 与锁定依赖；未新增运行依赖。
- 代码提交序列：`b19fde1`（实现）→ `d5d5e89`（审计动作修正）→ `a3b5fcd`（首轮文档）→ `edbe794`（第一轮审核整改 D1—D8）→ `b571653`（第二轮审核整改 D1′）。
- 合成材料：`tests/test_knowledge_topology.py`（26 项），全部使用临时库与独立合成条目。
- 缺陷复现脚本：`<REPO_ROOT>\.memory4-audit-verify\`（**在仓库工作树之外**，故不出现在 `git status`）。
- 未调用模型：全部检查 `usage.status=not_called`，token 与 `model_request_bytes` 保持 `null`。

### 证据库与观察时刻

本记录涉及**四个不同的库**，口径不同，引用时务必对照本表（这是上一版记录的缺陷：混用两库而未标注）。

下表计数与指纹均为**同一观察时刻** `2026-10-16T12:37:13Z` 的实测值（快照可由 sha256 与 size 复核）。正式根**另有他方写入**，其数值随时间变化，引用时必须带时刻，不能当作恒定事实。

| 库 | 内容 | 构建版本 | 观察时刻 `2026-10-16T12:37:13Z` 实测 |
| --- | --- | --- | --- |
| 正式根 `<EXPERIENCE_CORE_HOME>\data\knowledge` | schema **16**，本轮全程只读 | 原入口 `9587d4a` | sha256 `<REDACTED_LOCAL_DB_SHA256>`，size 7208960，源版本 542，审计 1672，无 `source_upstream` |
| `data/pilot-rehearsal` | schema 17；**含 r7** | 介于 `a3b5fcd` 与 `d5d5e89` 之间（早于审计动作修正） | sha256 `<REDACTED_LOCAL_DB_SHA256>`，size 7172096，源版本 537，审计 1664 |
| `data/pilot2` | schema 17；**仅 r1—r6，未 retag** | `a3b5fcd` | sha256 `<REDACTED_LOCAL_DB_SHA256>`，size 7172096，源版本 539，审计 1667 |
| `data/pilot3` | schema 17；**当前构建的完整复演** | `edbe794` + D1′ 修复 | sha256 `<REDACTED_LOCAL_DB_SHA256>`，size 7180288，源版本 539，审计 1668 |

正式根在**本轮各次观察中始终为 schema 16、无 `source_upstream` 表**，其余计数随他方写入递增（本轮早期为 539／1666，第三轮复验时为 542／1672）。这些数值都不是本项造成的。

**重要更正**：上一版记录称「`history` 保留 r7 的 `asset.retag`」——该表述在当时的证据库（`pilot-rehearsal`）上**不成立**，其实测 r7 动作为 `asset.publish`。原因是该库构建于审计动作修正 `d5d5e89` **之前**。归因（r7 确由 `retag` 写入）仍成立：r7 的来源与 r3 完全相同（均 `…:v3`，未新增 `source.register`）。本版改用 `pilot3` 重跑，实测动作名为 `asset.retag`，见第一步。

## 核验结果

三项全部实现，源码与合成库回归 **passed**。正式条目上的检索、回退与关系登记已在 `pilot3`（当前构建）复演通过；正式库应用待授权，见文末。

| 检查入口 | 实际结果 |
| --- | --- |
| `.venv/Scripts/python.exe -m unittest discover -s tests -t .` | `b571653` passed：**1002 项**通过，288.8 秒（基线 976 项；本次新增 26 项） |
| `.venv/Scripts/python.exe -m ruff format --check src tests` | passed：105 个文件已格式化 |
| `.venv/Scripts/python.exe -m ruff check src tests` | passed |
| `.venv/Scripts/python.exe -m mypy src tests` | passed：105 个源文件无问题 |
| `.venv/Scripts/python.exe -m unittest ... -p 'test_knowledge_topology.py'` | 26 项通过 |
| 副本 schema 迁移（`pilot3`） | v16 → v17 应用 1 个迁移；539 个源版本、1666 条审计事件保留，原文引用全部可解析 |

基线 `0b22f11` 在实施前先跑完整套件确认 976 项通过，因此新增回归的失败可归因于本次改动。

## 三步试点结果

以下结果全部取自 `pilot3`（当前构建 `edbe794` + D1′ 修复，源版本 539／审计 1668）。

### 第一步：DSH 主题标签整理

复现的原始缺口：`pilot-concat-tag-entry` r3 把 `dsh opencode gemini 协议垫片 生命周期 项目:pilot-plugin` 存成**一个**标签，因此按 `--tag dsh` 查不到它（该标签整串不等于 `dsh`）。

| 项 | `pilot3` 上的实际结果 |
| --- | --- |
| 并集检索 | `--query 协议垫片 --tag dsh` 命中 7 条且含目标；`--query 协议垫片` 单侧 1 条、`--tag dsh` 单侧 7 条，任一侧单独查询都会漏项 |
| 确切 ID 定位 | `recall --query pilot-concat-tag-entry` 返回 `status=matched`（原先索引不含 ID，返回空） |
| **正式应用方式** | 由并集检索 + 确切 ID 匹配已足以找到目标，**正式应用计划不执行 `retag`**（采纳第二轮审核建议，避免动到 r4／r5／r6 三条待审候选） |
| 护栏在真实数据上生效 | 对 shim 直接 `retag` 被**拒绝**：`INVALID_INPUT`，报文点名「有基于当前正式修订 r3 的待审候选（r4、r5、r6）。整理会把正式修订前移，使这些候选无法再批准（只剩驳回）」——即原 D3 损害被挡住 |
| `retag` 机制（在无「未裁定的当前正式基础候选」的条目上验证） | 对 `pilot-topic-entry-b`（formal r3、latest r3）执行 `retag`：`status=applied`、`revision=4`、`action=asset.retag`；`history` 留下 `1667 asset.retag r4`，与 `asset.publish` 明确区分。该条目库内确有 `r2 pending_review`，但已有 `approved` 裁定、`list-pending` 不含它，且其 `formal_base=1 ≠ 当前正式 r3`，因此护栏按设计未触发 |
| 正文一致性与来源复用 | 该条目 r4 与 r3 正文逐字相同（4340 字符），`source` 均为 `knowledge-source-pilot-topic-entry-b v2`，**未产生第二份正文来源** |
| 正常标签不被误拆 | 全库含空格标签共 **4 行（3 个不同取值）**：`pilot-concat-tag-entry` 的 r1／r2／r3 各一行拼接标签，以及已停用条目 `pilot-retired-space-tag-entry` 的 `web profile`。整理只针对已确认的拼接标签，未按空格全局切词 |

### 第二步：旧条目发现与正文回退

复现的原始缺口：`ec-knowledge-design` r1 的索引与正文都可读，但 `recall` 扫描到 1 个候选仍返回 `no_match`，与「根本没有这条」无从区分。

| 项 | `pilot3` 上的实际结果 |
| --- | --- |
| 区分语义 | 该条目返回 `status=found_without_excerpt`、`unknown_reason=no_quotable_excerpt`，`found` 给出 `reason=no_citation_recorded`、`excerpt_available=false`、`next_step=read-body`、`state=active`；`bytes_used=1320/8192` |
| 真无条目仍为 unknown | 对不存在的 `asset-id` 仍返回 `status=unknown`、`unknown_reason=no_match`、`found=[]` |
| 按修订读取 | 按回执的 ID／修订 `read-body` 成功，正文与状态标记完整 |
| 状态与范围不绕过 | 范围限定到 A 时不报出 B；条目 `retire` 后不再进入发现清单；依据已失效的条目既不入 `evidence` 也不入 `found`，其影响面由 `affected` 与按修订 `read-body` 承担 |
| 查重不漏项 | 缺引用登记的旧条目仍作为查重候选出现；回执用 `excerpt_basis` 区分 `citation` 与 `statement_only`，`citations` 保持空数组，不自动合并 |
| 载荷预算 | 摘录按与引入 `found` 之前**逐字相同的配额**先装，`found` 只用剩余余量；`found` 被裁减时置 `found_truncated=true`（与「还有未返回摘录」的 `truncated` 区分，见契约 3.19） |
| 无摘录项不参与续查 | 只在首页报出，翻页不重复出现 |

### 第三步：总结到原记录的来源追溯

复现的原始缺口：`pilot-domain-summary` r2 逐项引用仅到 `src-pilot-compiled-domain` v1，而该汇编材料 `known_upstream` 为空、`upstream_state=not_recorded`，正文提到的 7 条归档记录无法回查。

| 项 | `pilot3` 上的实际结果 |
| --- | --- |
| 多上游登记 | `src-pilot-compiled-domain` v1 登记 7 条已核实上游，逐项带 `partial` 核对结论 |
| 正向查询 | `source-upstreams` 列出全部 7 条上游及其 `evidence_state`、`note` |
| 反向查询 | 从 `knowledge-source-pilot-archived-record-a` v1 可查到下游 `src-pilot-compiled-domain` v1 |
| 总结侧可见 | `pilot-domain-summary` r2 的 `sources` 中 `src-pilot-compiled-domain` v1 现为 `upstream_state=resolved`、`known_upstream=7` |
| 两层链路传播 | `affected --source-id knowledge-source-pilot-archived-record-a` 返回 3 条：`pilot-archived-record-a` r1（retired）、`pilot-domain-summary` r1（pending_review）、`pilot-domain-summary` r2（published, current） |
| 无关变更不误伤 | 对不存在的来源查询返回空集，不泛化为全库 |
| 自引用与重复登记 | 均拒绝（`INVALID_INPUT`）；重复登记不覆盖首次核对结论 |
| 幂等与恢复 | 同键重试返回 `reused` 且不重复写关系行；备份清单含 `source_upstream` 计数，恢复后关系与备注完整 |

**未解析项如实保留**：`pilot-unresolved-upstream-entry` 在汇编材料中查无依据（H3／补丁／迁入／patch／proj-／`<pilot-patch>`／`<pilot-commit>`／`0.17.4`／`<pilot-test>` 全部未命中），且材料自称只整理七条，因此**未登记**为上游，不计作第八项支持依据。`pilot-domain-summary` r2 正文提到的该条目属 H3 迁入历史一句同样无引用覆盖，本轮不补造来源。

同样如实记录：7 条上游的核对结论均为 `partial` 而非 `verified`——汇编材料系统性地比原记录更窄（如 `pilot-archived-record-b` 的「合成学习/WAL 闭环 9 项」被截掉）。

## 实现要点

- `list_index`：`asset_id` 按**整体相等**（大小写不敏感）参与查询；`--query` 与 `--tag` 取**并集**。
- 新增 `knowledge retag`：只改标签／标题／摘要，**沿用正式修订的来源版本**，因此正文只有一份、角色与逐项引用天然保持有效。审计动作单列 `asset.retag`。默认拒绝存在待审候选的条目。
- `recall` 新增 `found` 清单与 `found_truncated`：区分「有条目但无可用摘录」与「没有条目」，且**只占用摘录之后的剩余预算**。
- `match-duplicates`：缺引用登记的旧条目仍可被发现，`excerpt_basis` 标明比对依据。
- schema **v17** 追加纯关系表 `source_upstream`，表达多来源派生；`derived_from` 单链语义不变。正向／反向查询、递归影响传播与摘要依赖闭包均沿该表，未复制任何正文。备份核对表清单同步加入。
- 新增 CLI：`link-upstream`、`source-upstreams`、`retag`。

## 兼容性与部署影响（双向，需在正式应用前确认）

**两个方向都脆弱，切换必须一次完成**（13 个 `knowledge` 命令 × 两种库实测）：

| 组合 | 可用 | 失败 |
| --- | --- | --- |
| 原入口 `9587d4a` × v17 库 | `profile`／`search-index`／`read-body`／`sources`／`citations`／`history`／`list-pending`／`affected`／`formal-text`／`changes` | `store status` 报 `database has unknown migration version 17` |
| 新构建 × v16 库 | `history`／`formal-text`／`changes`／`store status` | 其余读命令及 `match-duplicates` 均 `STORAGE_FAILED`（底层 `no such table: source_upstream`） |

**更正**：上一版记录把 `match-duplicates` 列为新构建对 v16 库可用。该结论来自一次空结果误判——当时所用文本没有匹配到任何候选，因此未触发对 `source_upstream` 的读取。改用确有候选的文本后实测为 `STORAGE_FAILED`。

v17 只追加一张表、不改既有迁移，`store init` 的应用量为 1 个迁移。

## 独立审核与整改

两轮独立子代理只读审核（送审即冻结：审核期间被审树无提交、无跟踪改动）。报告见 `<REPO_ROOT>\.memory4-audit\AUDIT_REPORT_MEMORY4.md`（第一轮）与 `<REPO_ROOT>\.memory4-audit2\REVERIFY_REPORT_MEMORY4.md`（第二轮）。实施方逐条独立复现后再修，未按报告直接改。

### 第一轮：不通过 → 整改 `edbe794`

| 编号 | 实测复现 | 根因与修法 |
| --- | --- | --- |
| D1 `found` 与摘录并存时突破 8 KiB、误报 `oversized_item` | 修复前 `bytes_used=12273/8192`，`oversized_item=True` 而该条 quote 仅约 1.2 K 字符 | `_fit` 原先先装 `found`，命中循环在 `kept` 为空且超预算时把 `found` 与命中一并返回且不再裁减。改为**先装摘录、`found` 只吃余量** |
| D2 新增 `found` 降低同一查询的可引用摘录（`found=0→5` 条，`found=12→2` 条） | 修复后 `found=0/5/8/11/12` 均为 **5 条** | 同上；新增不变量回归 |
| D3 `retag` 使基于当前正式修订的待审候选永久无法批准（只剩驳回） | 修复前 `approve r4/r5/r6 → REVISION_CONFLICT` | 归因：该「正式基础不符」规则基线已有，非本次引入。改法：写入事务内（幂等判定之后）检查并将后果显式化 |
| D4 | `--query dsh` 罗列全部 `dsh-*` 并挤掉内容命中 | `asset_id` 改为整体相等匹配 |
| D5 | `retag` 同键重试报 `REVISION_CONFLICT` | 校验移入事务、位于幂等判定之后；现返回 `reused` |
| D6 | 自引用防护是死代码 | 自引用判定提到 visited 之前 |
| D7 | 多跳失效不传递 | 上游遍历改为真递归 |
| D8 | 下游状态硬编码 | 改为实际查询 |
| D12 | 兼容性只报单向 | 补双向矩阵 |

### 第二轮：有条件通过 → 整改 `b571653`

D1—D8、D12 经独立复现确认已修复；**D13 回退被判定为正确**（见下）。但第一轮整改**引入一处新回归 D1′**：

| 编号 | 实测复现 | 根因与修法 |
| --- | --- | --- |
| D1′ 摘录页本身已超预算且存在 `found` 时，第一阶段选中的那一条摘录被静默丢弃 | 修复前 `pad=6000`：无 found `items=1 quote=6002 status=matched`；有 found **`items=0 status=found_without_excerpt`**。三方对照（基线／旧候选／第一轮整改）确认由第一轮整改引入 | 第二阶段改用 `kept` 重建，而该分支下 `kept` 为空。改为用第一阶段**实际选中的命中**（`excerpt_selection`）重建，保证与第一阶段逐字一致 |

`b571653` 的设计教训：D1′ 与第一轮属**同型失效**——「修了点名的组合，漏了隔壁的组合」。因此本版新增的两项回归都**同时覆盖正常尺寸与单条超预算两种分支**，并把缺陷注入回去验证它们确实会失败（`test_found_does_not_drop_an_oversized_sole_excerpt` 与 `test_excerpt_set_is_invariant_across_oversized_and_normal_sizes` 在注入后分别以 `0 != 1` 与 `found_truncated` 断言失败，修回后通过）。

### 关于 D13：回退

第一轮审核建议把「依据已失效」也报进 `found`。实施后与项目书第 5 节第二步第 1、4 条冲突：回退被限定为「存在**有效**正式候选」，依据失效须「保持各自语义」、不被回退带进默认有效结果。既有 `test_knowledge_evolution_cli` 用例自基线起即断言失效后 `status=="unknown"`，且该文件在本次改动中 `git diff` 为空——是这条契约的独立见证。因此**回退该改动**，该语义继续由 `affected` 与按修订 `read-body` 承担；回退后该既有用例恢复通过。第二轮审核独立确认此判断成立，并撤销其第一轮的相关主张。

### 未被采纳为缺陷的一项

`found ≥ 100` 时摘录集合仍可能不同。三方对照（基线、旧候选、新候选）表现完全一致，根因是既有的 `candidate_limit=100` 候选窗口，**非本次引入**；建议把契约不变量的适用范围限定为「候选窗口之内」，`--candidate-limit` 可恢复。

### 整改后复核

| 检查入口 | 实际结果 |
| --- | --- |
| `unittest discover` | `b571653` passed：**1002 项**通过，288.8 秒 |
| `ruff format --check` / `ruff check` / `mypy` | 三者均 passed，105 个文件 |
| 缺陷复现脚本（`.memory4-audit-verify/`） | D1／D2／D5／D1′ 修复后重跑全部转绿 |
| 缺陷注入反证 | 注入第一轮与第二轮的原始缺陷后，对应回归分别失败；修回后通过（证明用例真的覆盖缺陷路径） |
| `pilot3` 复演 | 三步全部通过；`retag` 护栏在真实数据上拒绝并点名 r4／r5／r6 |

## 未完成范围

- **正式库尚未应用**：正式数据根仍为 schema 16（sha256 `<REDACTED_LOCAL_DB_SHA256>`，源版本 539，审计 1666），标签未整理、上游关系未登记；`pilot3` 复演证据见上。
- 未在正式库执行任何撤回、破坏或失败注入实验（按项目书要求，失败注入只在合成库）。
- 全库分类重整、个人画像迁移、图谱页面、语义提供方与后台自动整理不在本项范围。
- 本记录不宣称整条来源链已经完整：7 条为 `partial`，1 条 `unresolved`，均如实列出。
