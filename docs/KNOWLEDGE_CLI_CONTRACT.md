# 共享知识库调用说明

本手册对应 schema **v17**、CLI 契约 **2**。2026-11-25 的本机部署回执记录了 v17 和多上游查询入口。本文关于未解析线索、成环和多源查重的规则在 `codex/v17-review-fixes` 验证，正式入口应用这次修复的状态见[本轮核验](verification/REVIEW_FIXES_20261125.md)。v14–v16 的部署与读回见[历史记录](verification/KNOWLEDGE_DEPLOYMENT_20261004.md)。

```powershell
$knowledgeCli = if (Test-Path -LiteralPath '<EXPERIENCE_CORE_HOME>\runtime\cli\current.json') {
    '<EXPERIENCE_CORE_HOME>\runtime\cli\current\.venv\Scripts\experience-core.exe'
} else {
    '<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe'
}
$knowledgeData = '<EXPERIENCE_CORE_HOME>\data\knowledge'
& $knowledgeCli knowledge profile --data-dir $knowledgeData --json
```

2026-09-26 增补：同一入口已支持完整 Skill 的待审分页、确认加载、批准／驳回与历史，见 [技能裁定 CLI](SKILL_CLI_CONTRACT.md)。本文件的 `knowledge` 命令只处理知识资产，不能代替 Skill 裁定。下文保留原知识契约与历史接入记录；当前本机状态见 `LOCAL_USE.md`。

2026-09-21。状态：**节点二实现候选的调用契约**，对应 `experience-core knowledge ...` 子命令族。字段与示例由实现导出后抄录，不是设计草案。

适用范围：DSH 与 Codex 通过**同一个 CLI** 访问**同一个知识库**。两边不各自实现一套知识库逻辑，也不直接读写 SQLite 表；所有写入经唯一写入闭环，带权限、幂等、版本校验与审计。

| 项 | 值 |
| --- | --- |
| 入口 | `experience-core knowledge <子命令>` |
| 契约版本 | `contract_version = 2`（每个成功响应都带）；本次 Skill CLI 也输出 2，命令与裁定语义仍见独立手册 |
| 结构化输出 | 加 `--json`：stdout 恰好一行 JSON 对象，`ok` 区分成功与失败 |
| 数据根 | `--data-dir`（显式）→ `EXPERIENCE_CORE_DATA_DIR` → 配置文件 → 默认 `./data`；或用 `--config-file` |
| 权限主体 | 本机单用户 `local-user`，由入口绑定，不接受载荷自报 |
| 退出码 | `0` 成功；`2` 输入错误；`3` 存储故障；`4` 权限不足；`5` 冲突（与 `cli` 完全一致，取值定义在 `experience_core/exitcodes.py`） |

## 1. 通用约定

- **失败不伪装成空结果**：错误响应形如 `{"ok": false, "error": {"code": "INVALID_INPUT", "message": "..."}}`，并配非零退出码。空结果是成功结果（`items: []`），两者必须区分。
- **参数解析阶段的失败同样遵守 JSON 契约**：`--json` 下即使参数非法（枚举取值错误、缺必填参数），stdout 也给出与上形相同的结构化错误对象，而不是只有 stderr 的 usage。不加 `--json` 时保持给人看的用法信息。
- **`--json` 时 stdout 只有一行 JSON**：诊断与人类可读文案不混入 stdout，调用方可直接 `json.loads(stdout)`。
- **索引与简介不含正文**：`search-index`、`profile`、`list-pending`、`history`、`sources`、`affected` 的响应里没有正文字段。正文只能经 `read-body`、`formal-text` 或 `assemble-candidate` 读取。
- **默认只取有效内容**：`search-index` 默认排除待审、停用及依据失效条目；显式历史发现使用 `--include-pending` / `--include-retired` / `--include-invalidated`。
- **字面检索而非语义检索**：`--query` 是大小写不敏感的子串匹配（含标题、摘要、标签）。中文字面检索**不冒充**语义检索。
- **ID 规则**：`^[A-Za-z0-9]([A-Za-z0-9-]{0,34}[A-Za-z0-9])?$`，不得含 `|`（续查令牌的分隔符）。
- **参数位置**：`--data-dir` / `--config-file` / `--json` 属于**子命令**（如 `knowledge search-index`），须写在子命令之后。
- **未知保持未知**：v13 之前的既有修订，`assertion_basis` 一律为 `unknown`、`verification_scope` 为 `null`。补一个具体取值等于伪造当时没有的信息，因此不推断、不回填。

## 2. 推荐使用顺序

1. `profile` —— 每轮对话先取有限个人背景（默认只聚合 personal）。
2. `search-index` —— 需要更多细节时按分区／关键词／标签查索引，默认最多 5 条。
3. `read-body` —— 只对选中的 `asset_id` + `revision` 读正文。
4. `submit` —— 写入口；是否待审由规则决定，不由调用方声明。
5. `list-pending` → `review` —— 人（或持有 `REVIEW` 的入口）裁定。
6. `retire` / `restore` —— 停用与恢复。
7. `history` —— 回查某条目的全部事件（含停用、裁定与来源失效）。
8. **更新既有条目时**：`formal-text` → 组装完整候选 → `assemble-candidate` 核对 → `submit --changes-file`。同时传回 `revision` 为 `--expected-formal-revision`、`latest_revision` 为 `--expected-revision`；提交事务再次核对，不以预览通过代替生效检查。
9. `sources` —— 看某修订依据了哪些材料、各是什么角色、是否仍有效。
10. `affected` / `invalidate-source` / `restore-source` —— 来源撤回与受影响引用回查。
11. `citations` —— 按确切修订回查结论与源原文字符范围。

## 3. 子命令契约

### 3.1 `profile`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--max-items` | 否 | 每个分区最多取多少条，默认 12 |
| `--partition` | 否 | 要聚合的分区，可重复。**省略时只聚合 `personal`**；通用知识按任务查索引，不做常态注入 |

响应 `profile`：

```json
{
  "sections": [
    {"partition": "personal", "items": [
      {"asset_id": "k-demo-1", "revision": 1, "title": "通勤偏好",
       "summary": "偏好地铁二号线", "tags": ["通勤"],
       "updated_at": "2026-09-21T12:51:47.740713+00:00",
       "verification_state": "unverified", "statement_type": "fact"}
    ]}
  ],
  "bytes_used": 159,
  "budget_bytes": 8192,
  "truncated": false
}
```

- 简介**不是另一份事实源**：每一项都带 `asset_id` 与 `revision`，可回查依据；它不接受单独编辑，更正只能通过修订条目体现。
- 每项带 `verification_state` 与 `statement_type`：**未验证标记必须随简介保留**，否则模型会把未验证的推断当成确定事实使用。
- 每项另带 `assertion_basis`、`verification_scope` 与 `evidence_state`（v13）：简介是交给模型的背景，缺了这三项就会把**修复方自测**当成独立验收、或把**依据已被撤回**的内容当成确定事实使用。
- **默认只聚合 `personal`**：简介是每轮对话的个人背景；`general` 需显式 `--partition general` 才纳入。
- 只聚合 `published`、`active` 且依据有效的条目。来源撤回或原文定位不可解析时不进入简介。
- **体积预算**是 8192 字节（8 KiB，按用户决定由 4 KiB 调整），按**整份真实响应**（含分区包装、条目数组与 `bytes_used` 等字段）计量，`bytes_used` 即该实测值；超出时按分区顺序裁减并置 `truncated=true`，调用方据此知道背景不完整。单条本身就超预算时仍返回该条并置 `truncated=true`（让调用方看到「这条太长」而不是「什么都没有」）。
- 请求了的分区**都会出现**（即使为空），使「该分区为空」与「该分区未请求」可区分。

### 3.2 `search-index`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--partition` | 否 | `personal` / `general`；省略则两区一起查 |
| `--query` | 否 | 关键词子串 |
| `--tag` | 否 | 标签（写入时已 casefold 归一） |
| `--limit` | 否 | **默认 5**，上限 50；超上限报错而不是静默截断 |
| `--cursor` | 否 | 上一页返回的 `next_cursor` |
| `--include-pending` | 否 | 一并返回待审修订 |
| `--include-retired` | 否 | 一并返回已停用条目 |
| `--include-invalidated` | 否 | 显式历史回查依据失效条目；不能作为当前有效依据自动引用 |

响应 `index`：

```json
{
  "items": [
    {"asset_id": "k-demo-1", "revision": 1, "title": "通勤偏好",
     "summary": "偏好地铁二号线", "partition": "personal", "tags": ["通勤"],
     "source": {"source_id": "knowledge-source-k-demo-1", "source_version": 1},
     "published_state": "published", "verification_state": "unverified",
     "statement_type": "fact", "state": "active",
     "created_at": "2026-09-21T12:51:47.740713+00:00", "is_current": true}
  ],
  "next_cursor": null,
  "truncated": false,
  "bytes_used": 375,
  "budget_bytes": 8192
}
```

字段语义：`published_state ∈ {published, pending_review}`；`state ∈ {active, retired}`；`verification_state ∈ {unverified, verified}`；`statement_type ∈ {fact, idea, decision, preference}`；`source` 给出可追溯的来源与来源版本；`is_current` 表示该修订是当前正式版本。

交付一新增的三个字段（v13，既有调用方可忽略，但**转述内容时应一并透出**）：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `assertion_basis` | `unknown`／`user_direct`／`author`／`ai_inference`／`fixer_selftest`／`independent` | **谁在说这句话**。`unknown` 是 v13 之前既有记录的诚实缺省，不代表任何主张方 |
| `verification_scope` | 字符串或 `null` | 验证覆盖的范围／环境；`null` 表示未知，不是「已验证但范围为空」 |
| `evidence_state` | `current`／`invalidated` | 依据是否仍有效。`invalidated` 表示所引用的来源已被撤回，**不得再作为当前有效依据**引用 |

- **续查**：`next_cursor` 非空时把它原样传给下一次 `--cursor`，直到为 `null`。排序键是 `(created_at DESC, asset_id ASC)`，因此并发新增不会造成漏读或重复。
- **体积预算**是 8192 字节，按**整份真实响应**（含包装字段与续查令牌）计量，`bytes_used` 即该实测值；若因预算而未能收录本页剩余条目，会置 `truncated=true` 并把 `next_cursor` 指到**最后一个真正返回的**条目，保证被预算挡下的条目仍能被续到。单条本身就超预算时仍返回该条并置 `truncated=true`（让调用方看到「这条太长」而不是「什么都没有」）。
- **每个 `asset_id` 只出现一行**（其最新相关修订）；历史修订仍可按 `read-body` 指定 `revision` 取回。
- 某条目存在更新的待审修订时，**其已发布的正式修订仍然可见**，不会被待审掩盖。

### 3.3 `read-body`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--asset-id` | 是 | 条目 ID |
| `--revision` | 是 | 明确修订号；不猜「最新」 |

响应 `body`：

```json
{
  "asset_id": "k-demo-1", "revision": 1, "partition": "personal",
  "title": "通勤偏好", "body": "合成正文：地铁二号线通勤。",
  "body_truncated": false,
  "source": {"source_id": "knowledge-source-k-demo-1", "source_version": 1},
  "published_state": "published", "verification_state": "unverified", "state": "active"
}
```

- 正文有字节上限（262144）；超限时截断并置 `body_truncated=true`，不返回非法字节。
- 已授权参考待审修订时，`published_state` 会是 `pending_review`——**调用方必须把这个标记透出去**，不能让待审内容看起来像正式内容。
- 响应同样带 `assertion_basis`、`verification_scope` 与 `evidence_state`：转述正文时把它们一并透出，否则「读到的内容」与「它的证据状态」会在传播中失散。

### 3.4 `submit`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--asset-id` | 是 | 条目 ID；同一 ID 的再次提交即对该条目追加修订 |
| `--partition` | 是 | `personal` / `general`；**创建后不可更改** |
| `--origin` | 是 | `faithful`（忠实无冲突转述）／`correction`（更正既有条目）／`inference`（新推断） |
| `--title` / `--summary` | 是 | 随修订留存的元信息，进入索引 |
| `--tag` | 否 | 可重复；最多 12 个 |
| `--body-file` | 是 | 正文文件（UTF-8）。用文件而不是参数，避免正文进入命令行历史与进程列表 |
| `--source-name` | 是 | 来源显示名（可追溯依据） |
| `--source-uri` | 否 | 来源定位 |
| `--expected-revision` | 否 | 基础修订号；与该条目当前最新修订不符时报冲突并保留既有内容 |
| `--supersedes-revision` | 否 | 被更正的修订号；给出即构成冲突修订，**必然待审** |
| `--statement-type` | 否 | 默认 `fact` |
| `--assertion-basis` | 否 | **谁在说这句话**（v13）：`unknown`／`user_direct`／`author`／`ai_inference`／`fixer_selftest`／`independent`。默认 `unknown` |
| `--verification-scope` | 否 | 验证覆盖的范围／环境。声明 `--assertion-basis independent` 时**必填** |
| `--expected-formal-revision` | 建议 | 组装候选使用的正式修订；与最新修订分开检查，失配时报冲突 |
| `--changes-file` | 更新正文时是 | 完整差异 JSON 文件；修改既有正式正文时省略、空清单或漏报删改均拒绝。正文未改的元信息更新不要求虚构差异 |
| `--evidence-role` | 否 | 可重复，`SOURCE_ID:VERSION:ROLE[:NOTE]`；登记某来源在这条修订里的证据角色 |
| `--citations-file` | 按需 | 逐项引用 JSON 文件，见 3.13。新引用必须指向已登记、有效且可解析的确切源版本 |
| `--idempotency-key` | 否 | 显式幂等键；省略则按本次请求全部影响结果的字段生成，同内容重提会被安全复用 |

`--assertion-basis` 的取值含义：`user_direct`＝用户本人作出或声明；`author`＝材料作者的声明；`ai_inference`＝AI 提取或推断；`fixer_selftest`＝修复方自测（只证明「在自测范围内通过」，**不构成独立验收**）；`independent`＝独立验证。

**是否待审由规则推导，不由调用方声明**：

| 情形 | 结果 | 所需能力 |
| --- | --- | --- |
| `faithful`，不带被替代修订且没有修改／删除正式内容 | 直接入库，`requires_review=false` | `INGEST` |
| `inference` | 写待审修订，`requires_review=true` | 仅 `WRITE` |
| `correction`，带被替代修订，或差异包含修改／删除 | 写待审修订，`requires_review=true` | 仅 `WRITE` |

**能力边界**：`submit` 只持有 `INGEST`（忠实无冲突内容可直接入库），**不持有 `REVIEW`**；`review` 只持有 `REVIEW`。两者互不包含，因此提交路径即使规则判定失误也无法批准一条待审修订。原正式修订在待审期间保持 `is_current`，不会被覆盖或降级。

响应 `submit`：

```json
{
  "status": "applied", "action": "asset.publish", "asset_id": "k-demo-1",
  "revision": 1, "reference": "k-demo-1:r1", "partition": "personal",
  "requires_review": false,
  "duplicate_candidates": [], "event_id": "7b9f…", "trace_id": "knowledge-35ac…"
}
```

- `status ∈ {applied, reused}`：`reused` 表示同键同载荷的重提被安全复用，**没有**重复写入。
- `duplicate_candidates`：同分区内摘要或标题字面相近的**正式**条目（已排除本次提交自身），用于「不能把重复转述当新证据」的人工确认；不自动合并。
- **幂等**：同键同载荷复用既有结果；同键换载荷明确报 `IDEMPOTENCY_CONFLICT`（退出码 5），不静默丢弃新正文。

### 3.5 `list-pending` / `review`

`list-pending --limit N` 返回**全部尚未裁定**的候选修订（结构同 `index.items`，`published_state` 为 `pending_review`）。同一知识可以先后积累多个提案（例如 r2、r3），它们都会列出——较早的提案必须可被发现并裁定，不能只显示最新的那条。

`review`：

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--asset-id` / `--revision` | 是 | 目标待审修订（可以是较早的提案） |
| `--decision` | 是 | `approved` / `rejected` |
| `--reason` | 是 | 裁定依据，记入留痕 |
| `--idempotency-key` | 否 | 显式幂等键；同一键原样重发会复用已有裁定 |

- **批准**：把该待审修订的内容作为**新修订**写入并置为 `current`，同时写入裁定留痕——两者**同一事务**提交。**不改动**待审修订本身，因此它作为证据仍在，且原正式版本在整过程中未被覆盖。若提交中断（例如审计写入失败），整体回滚：不会产生新修订，原正式版仍是 `current`，被裁定的候选也**仍可重新裁定**。响应的 `revision` 是新正式修订号。
- **批准较早的提案是允许的**，前提是其正式基础仍为当前正式版。r2、r3 同基于 r1 时可先批准 r2；这会形成新正式版，之后批准旧 r3 报 `REVISION_CONFLICT`，需要重新组装，不能覆盖刚生效的结论。
- 批准保留候选的主张方、验证范围、陈述类型、差异及来源角色；依据取自被批准候选，不从旁边的另一个待审提案继承。来源失效或定位不可解析时拒绝发布，原正式版和待审记录不变。
- 旧候选没有可核查正式基础时，不猜测其差异；已有正式版的条目需重新组装提交，旧候选仍可回查或驳回。
- **驳回**：只记录裁定与依据，不产生正式修订，待审修订与正式版本都不变。
- **同一待审修订只能裁定一次**，这条由数据库唯一索引保证（不只靠应用层检查）：并发到达的批准与驳回不可能同时留下记录，第二个会被拒绝。不同裁定之间请勿复用同一幂等键——那不是重试而是改判，会被明确拒绝。

### 3.6 `retire` / `restore`

`retire --asset-id X` / `restore --asset-id X`：

- `retire` 只把生命周期状态改为 `retired`：`search-index` 与 `profile` 立即不再引用，但**不删除任何修订或正文**，`read-body` 与 `history` 仍可回查，可随时 `restore`。
- 两者都走唯一写入闭环，带幂等与审计；响应含 `status`、`action`、`reference`、`trace_id`。
- **默认是「每次调用都是一次新操作」**：省略 `--idempotency-key` 时，入口为本次调用生成独立键，因此「停用 → 恢复 → 再停用」的第三次会**真的再次停用**（若默认键固定不变，第三次会命中第一次的幂等记录而被当成重试静默跳过，表现为返回成功但状态没变）。
- 需要安全重试时显式给出 `--idempotency-key`：同一个键加同样的目标状态会返回 `status=reused`，不会重复写入。

### 3.7 `history`

`history --asset-id X [--limit N] [--after SEQ]` 返回该条目的审计事件（按单调 `sequence` 排序）：

```json
{"sequence": 2, "occurred_at": "…", "action": "asset.publish", "revision": 1,
 "detail": "published_state=published"}
```

同时包含修订事件（`subject_kind=revision`）与状态事件（`subject_kind=asset`，如 `knowledge.retire`）——只查一类会让停用这类关键变更在历史里消失。

来源失效／恢复时，除来源自身的事件外，**每个受影响条目**也会各留一条 `knowledge.source.invalidate` / `knowledge.source.restore` 事件，使该条目历史里能查到「我的依据被撤回了」。

### 3.8 `formal-text`

`formal-text --asset-id X` 返回**当前正式**修订号与完整正文：

```json
{"ok": true, "contract_version": 2,
 "formal": {"asset_id": "k-1", "revision": 1, "latest_revision": 2,
            "body": "……完整正式正文……"}}
```

- 「当前正式」＝ `is_current = 1` 且 `published_state = published`。**待审提案不是正式全文**，不会被返回。
- 这是组装候选的基准；`read-body` 仍可按任意历史修订回查。
- `latest_revision` 是包括待审在内的最新修订，供 `submit --expected-revision` 使用；不能拿它的待审正文替代 `body`。

### 3.9 `assemble-candidate`

用库内正式全文核对一份**完整**候选，返回差异与长期约束核对结果：

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--asset-id` | 是 | 目标条目 |
| `--body-file` | 是 | **完整**候选正文（UTF-8） |
| `--changes-file` | 是 | 差异清单 JSON 数组 |
| `--expected-revision` | 否 | 调用方以为的正式基准修订；不符时报 `REVISION_CONFLICT` |

差异清单元素：

```json
[{"kind": "modified", "anchor": "单程大约 30 分钟。",
  "replacement": "单程大约 45 分钟。", "basis": "合成材料 D 的更正"}]
```

`kind ∈ {added, modified, removed, retained}`：`added` 的 `anchor` 必须为空、`removed` 的 `replacement` 必须为空；每条都必须给出非空 `basis`。

响应 `candidate`：

```json
{"ok": true, "contract_version": 2, "candidate": {
  "base_revision": 1,
  "counts": {"added": 0, "modified": 1, "removed": 0, "retained": 0},
  "changes": [{"kind": "modified", "anchor": "单程大约 30 分钟。",
               "replacement": "单程大约 45 分钟。", "basis": "合成材料 D 的更正"}],
  "preserved_items": [{"kind": "must_keep", "text": "必须保留",
                        "context": "必须保留原始记录。"}],
  "changed_items": [{"kind": "unit", "text": "30 分钟", "context": "单程大约 30 分钟。"}]}}
```

核对规则（不通过即 `INVALID_INPUT`，**不写入任何东西**）：

- **只提交增量会被拒**：正式版里消失而未被任何 `removed`／`modified` 声明的片段会逐处报出，因此「把增量当完整正文」不会被静默接受。
- 每条差异必须与两份正文一致：声明了变化就必须真的变了；`retained` 的内容必须确实仍在候选里。
- 核对项包含所在句／行的上下文，另一句出现同样的“不要”或“适用范围”不能冒充本句保留。所在句／行发生明确变化时，该句核对项保守地列入 `changed_items`，即使部分词仍在。
- 差异按**完整句／行**精确重建，可以声明多句；修改、删除的 `anchor` 及新增、修改的 `replacement` 不能只给一个词。重复内容按实际次数处理，位置有歧义时需补足上下文。该校验核对文字变化，不判断依据是否在语义上足以支持结论。
- **基准口径**：差异基准是「当前正式全文」；而 `submit --expected-revision` 是**版本竞争**基准（当前最新修订）。存在待审提案时两者会不同，这是刻意的——已有待审候选不充当正式全文。

### 3.10 `sources`

`sources --asset-id X --revision N [--limit N] [--cursor TOKEN]` 分页读取该修订的来源、证据角色与有效性。默认 5 条，上限 50，按完整 JSON 响应计量 8 KiB；单条超长沿用显式标记规则。

```json
{"source": {"source_id": "knowledge-source-k-1", "source_version": 1},
 "role": "self_archive", "role_recorded": true, "note": "本条目正文自身的存档",
 "evidence_state": "active"}
```

- `role ∈ {self_archive, primary, summary, unresolved, supporting}`。`self_archive` 是**本条正文自身的存档**，只证明「收到过这段文本」，**不能冒充未取得的原始对话，也不算独立验证证据**。
- 未登记角色的来源按 `supporting` 回显并置 `role_recorded = false`：把「没判断过」显示成某个具体角色，会让人以为当初判断过。
- 正文存档由用例按实际源版本登记为 `self_archive`，不能将其显式升格为 `primary`。外部来源须先存在，再按本次选定范围关联；角色不证明结论本身为真。
- 更新从正式基准继承仍需使用的依据，批准从确切待审候选继承；保留原角色，不把摘要或未解析来源改成一般支持材料。明确替换全文时可重建当前依据，历史关联仍在旧修订中。
- 每项另含原文相对定位、可解析性及已知上游来源 ID／版本；未知上游保留未知。失效状态由明确撤回、原文不可解析及已知上游有效性共同判断，不能只看登记时状态。
- 上例为 `sources.items` 的单项字段节选；外层 `sources` 含 `items`、`next_cursor`、`truncated`、整数 `bytes_used` 和 `budget_bytes=8192`。续查令牌须原样传回。

### 3.11 `affected`

`affected --source-id S --source-version V` 列出引用了该来源版本的**全部**知识修订（含待审与已停用）。撤回来源前用它确认影响范围。

### 3.12 `invalidate-source` / `restore-source`

`invalidate-source --source-id S --source-version V --reason R`（及 `restore-source`）：

- **不删除任何修订、正文或历史定位**：`read-body` 与 `history` 仍可回查当时的依据。
- 失效条目不再进入默认索引和简介；显式 `search-index --include-invalidated`、按修订 `read-body`、`list-pending`、`sources` 仍可带标记回查。
- 恢复同样留痕：一次误判的撤回需要可回退，且要说清依据什么恢复。
- 必须给出 `--reason`：没有它，之后无法区分「材料被证伪」与「操作失误」。
- 与 `retire` 一样，省略 `--idempotency-key` 时每次调用都是新操作。

### 3.13 `citations` 与逐项引用

`citations --asset-id X --revision N [--limit N] [--cursor TOKEN]` 返回 `citations.items` 及分页／体积字段，默认 5 条、上限 50、完整响应 8 KiB。响应保留引用定位，不夹带整段正文。

`submit --citations-file` 接收至多 100 条引用，字段示例：

```json
[{"source_id": "selected-note", "source_version": 1,
  "statement_start": 0, "statement_end": 12,
  "source_start": 8, "source_end": 20}]
```

字符区间均按 Python Unicode 字符索引 `[start, end)`，不按 UTF-8 字节计数。空、倒置、越界范围、未知字段、未知或失效来源都会拒绝。原文须按登记编码可读取；正文存档的存在不能替代实际选定材料。引用只登记可回查的支持关系，不将支持条数解释为独立证据数量。

增量更新自动保留新正文中唯一且原样保留的旧结论引用，并重定位其字符范围；改写或删除结论不盲用旧坐标。重复出现导致定位有歧义时，调用方须提供确切引用。批准按被批准候选复制引用，正文、差异、来源、引用与裁定同事务提交。

### 3.14 `changes`

`changes --asset-id X --revision N [--limit N] [--cursor TOKEN]` 回查实际保存的差异和理由；响应 `changes.items` 包含 `ordinal`、`kind`、`anchor`、`replacement`、`basis`、`recorded_at`、`formal_base_revision` 和 `base_revision`。前者是正式全文基准，后者是写入时的最新修订基础。分页和预算与 `citations` 相同。该入口包含选定修订的原文片段，读取待审资料仍遵守调用方的确认范围。

### 3.15 `register-source`

先登记本次选定的实际材料，再在 `submit` 的角色和逐项引用中引用其确切源版本：

```text
knowledge register-source --source-id selected-note --source-name 合成笔记 --source-file note.md --data-dir TEMP_DATA --json
```

`--source-file` 须为非空 UTF-8 文件，按原始字节保存；`--source-uri` 可记录实际材料定位。知道材料派生自某一已登记源版本时，同时给 `--derived-from-source-id` 与 `--derived-from-source-version`，省略则保持上游未知。父来源必须存在、有效且原文可解析。

返回 `source.source_id`、`source.source_version`、`status` 和审计引用。登记只保存材料，不创建或批准知识。默认幂等包含材料正文、身份、定位和派生关系；需要安全重试可给稳定 `--idempotency-key`。同文但不同 `source_id` 仍是不同材料；已知共同上游可在 `sources` 中回查，不据支持条数推定独立经历数量。

时间可显式提供 `--occurred-at`（事件发生）和 `--mentioned-at`（材料提及）；两者须为带时区的 ISO8601，省略保持未知。`sources` 分别返回 `occurred_at`／`occurred_at_known`、`mentioned_at` 和系统登记的 `imported_at`，不从入库时间或上游猜发生日期。提及时间的显式空串、无时区或不可解析值被拒绝；三种时间分别进入相关源版本和幂等比较。

### 3.16 `recall`

在允许范围内查找有效正式知识，读取确切修订中的原文片段并关联引用。现有 `search-index` 继续只返回元信息；`recall` 是明确请求读取匹配正文的入口。

```text
knowledge recall --query "待批准的修改会顶掉正式内容吗" --partition general --data-dir TEMP_DATA --json
knowledge recall --query "RTX-4060 8GB" --exact RTX-4060 --asset-id selected-device --data-dir TEMP_DATA --json
knowledge recall --query "昨晚接口A故障" --reference-at 2026-10-04T10:00:00+08:00 --timezone +08:00 --data-dir TEMP_DATA --json
```

`--mode` 为 `local-expanded`（默认，本地中文词组扩展）、`literal`（字面）或 `semantic`。当前未配置远程语义通道，请求 `semantic` 明确返回 `effective_mode=literal` 与 `fallback_reason`；不会隐式选择提供方。词组扩展不宣称通用语义能力。

| 参数 | 约束与含义 |
| --- | --- |
| `--query` | 必填，1—512 字符；无支持材料返回 `status=unknown`，不生成自由结论 |
| `--partition` / `--asset-id` | 分区及选定资产范围；`--asset-id` 可重复，最多 50 项。每次调用重新核对范围与当前正式状态 |
| `--exact` | 必须精确出现的字段，可重复，最多 12 项；型号、数字、引号和通配符均按资料处理 |
| `--limit` / `--candidate-limit` | 返回默认 5、最多 50 项；扫描候选默认 100、最多 200 项，候选上限不得小于返回上限 |
| `--cursor` | 按返回的 `next_cursor` 继续；搜索深度或载荷被裁减时明确标记不完整 |
| `--time-field` | `occurred_at`（默认）／`mentioned_at`／`imported_at`，三类时间不互相补值 |
| `--time-start` / `--time-end` | 带时区的绝对半开区间 `[start, end)`；未知的所选时间不能满足已知时间条件 |
| `--reference-at` / `--timezone` | 解释“昨晚”必须显式给基准时刻和时区，返回实际窗口；本实现的窗口为上一当地日 18:00—24:00。缺少上下文返回 `unresolved_time` |
| `--loaded-file` | 已读取定位的 JSON 数组，每项仅 `asset_id`、`revision`、`statement_start`、`statement_end`，最多 50 项；不能借旧回执绕过来源或范围复查 |

响应在 `recall.context.evidence` 返回摘录，每项保留确切 ID／修订、`quote`、正文半开字符区间、`citations`、发布／验证／陈述主体／依据状态及验证范围。摘录来自本次实际读取的正文；引用记录能定位原文，不表示原文一定已独立验证。无答案和时间无法解析各自有 `unknown_reason`。

旧库升级不会补造来源角色、精确引用或验证事实。既有修订若没有精确引用，也没有明确登记的 `self_archive`，增强检索不会据此返回摘录；仍可通过 `search-index` 发现并按确切修订 `read-body`。后续明确更新按完整候选与来源登记规则处理，不以部署授权批量重写旧知识。

`context` 包含查询、明确范围和完整摘录证据。`context_bytes`（同 `loaded_bytes`）实测整份上下文 JSON；`bytes_used` 实测包含 `ok`、契约、`recall`、上下文与统计的整份 CLI JSON。两者预算均为 8192 字节，沿用单项超长明确标记规则。`loaded_references` 给本次定位，未变化且重新核对有效的已加载项通过 `unchanged_references` 回执，避免重复传正文。

当前未发送模型请求：`semantic_attempted=false`、`model_request_bytes=null`、`usage.status=not_called`，输入和输出 token 均为 `null`。预组装上下文的字节数不是模型实测 token 或已发送请求大小。

### 3.17 `match-duplicates`

```text
knowledge match-duplicates --text-file selected-candidate.md --partition general --data-dir TEMP_DATA --json
```

`--text-file` 为选定的 UTF-8 正文，`--partition` 必填；可给 `--source-id` 与 `--source-version`（须成对），明确候选的已登记来源。另支持 `--exclude-asset-id`，以及与 `recall` 相同的范围、模式、条数、候选上限和续查参数。

响应为 `duplicates`，完整上下文及体积字段与 `recall` 相同。`context.evidence` 给出候选、`matched_terms` 与 `identity_relation`。比对时沿已建立的单链和多上游关系，分别取得所选来源和候选摘录所引材料的全部终极来源版本。两侧至少共享一个版本时为 `same_origin`，两侧都有依据且没有交集时为 `different_origin`，未指定所选来源或候选只有正文存档等缺乏来源依据时为 `unknown`。同源只描述登记的来源交集。命令仅提示比对，保留各条目的身份。

问答和去重分别使用固定金标及指标；固定样本为提交 `5221ee7` 的 `tests/fixtures/knowledge_retrieval_gold.json`。功能状态及实际效果以核验记录为准，固定样本通过不宣称覆盖所有中文表达。

### 3.18 长期摘要：配置、刷新与读取

具体用途为用户选定的“本项目当前决定与未决问题”，资料类型只限项目书、任务计划和核验记录。输入须先通过现有授权流程成为正式知识；配置摘要不会自动扫描目录或导入文件。

定义文件示例：

```json
{"question":"本项目当前决定与未决问题","scope":[{"asset_id":"project-book","role":"project_book"},{"asset_id":"task-plan","role":"task_plan"},{"asset_id":"verification-current","role":"verification"}]}
```

```text
knowledge summary-configure --summary-id project-status --definition-file selected-scope.json --data-dir TEMP_DATA --json
knowledge summary-refresh --summary-id project-status --data-dir TEMP_DATA --json
knowledge summary-read --summary-id project-status --data-dir TEMP_DATA --json
```

- `summary-configure` 保存问题和范围版本，不接收手写摘要正文。范围为 1—32 个不重复正式资产；更新配置时给 `--expected-definition-revision`，可以用稳定 `--idempotency-key` 安全重试。响应包装为 `summary_definition`。
- `summary-refresh` 根据所选正式输入自动生成完整的本地摘录，保留完整段落／表格与精确引用；只按明确结构归类，未分类段落给出遗漏提示。响应包装为 `summary_refresh`，状态为 `published`、`pending_review` 或 `unchanged`。总输入不超过 2 MiB，输出沿用正文及引用上限，超限拒绝而不宣称全部处理完成。
- `summary-read` 默认返回当前有效摘要；资料或范围变化时返回 `state=fallback` 及仍有效底层材料的摘录，不自动引用旧结论。指定 `--revision` 才回查带历史标记的旧摘要。读取不调用模型，也不自动推进处理进度。

正文、依据、定义版本和 `processed_data_sequence`／`input_progress` 一致提交，`refreshed_at` 仅表示刷新完成时间。新推断或明确冲突进入待审，`candidate_progress` 与正式摘要进度分开；裁定继续使用原 `review`，发布前再次核对定义和支持输入。失败保持旧正文与旧正式进度；没有相关变化返回 `unchanged`。问题、范围或提取器版本变化重新建立所选范围的基线。

刷新回执的 `formal_definition_revision` 标明正式摘要对应的定义，不能把候选定义当成已处理的正式定义。读取回执用 `body_origin` 区分保存的摘要和当前底层材料摘录；`progress_applies_to_revision` 与 `progress_definition_revision` 明确进度属于哪一份已保存摘要。回退读取不推进该进度。

### 3.19 主题整理与来源追溯（2026-10-16 记忆四，契约仍为 2）

#### `retag`

只改标签（以及可选的标题／摘要），**正文、来源、角色与逐项引用原样保留**：

```text
knowledge retag --asset-id TARGET --tag dsh --tag 项目:pilot-plugin \
  --expected-revision 6 --expected-formal-revision 3 --data-dir TEMP_DATA --json
```

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--asset-id` | 是 | 目标条目 |
| `--tag` | 是 | 可重复；至少一个。整理标签时请给出**完整**目标标签集，不是增量 |
| `--title` / `--summary` | 否 | 省略则沿用正式修订的值 |
| `--expected-revision` | 是 | 当前**最新**修订（版本竞争基准，含待审） |
| `--expected-formal-revision` | 是 | 当前**正式**修订（组装基准） |
| `--allow-blocking-candidates` | 否 | 确认承担「使基于当前正式修订的待审候选无法再批准」的后果后继续 |

- 与 `submit` 的区别：`submit` 会为新修订重新登记一份正文来源，同一段正文会多出一个来源版本号；`retag` 让新修订**沿用正式修订的来源版本**，因此正文只有一份，角色与逐项引用天然保持有效，不需要把旧字符坐标搬到改写过的地方。
- 元信息变更形成**新修订**并留痕（审计动作为 `asset.retag`，与内容改写的 `asset.publish` 区分），旧修订的标签不被就地覆盖，因此整理前的标签永远可回查。
- **默认拒绝存在待审候选的条目**：整理会把正式修订推进到新编号，而批准要求候选的正式基础仍等于当前正式修订，后果是这些候选永久无法批准（只剩驳回）。整理标签与候选裁定并无业务冲突，因此默认报出候选号并拒绝，需先裁定候选或显式加 `--allow-blocking-candidates`。该检查在写入事务内执行，并发写入不能绕过。
- 标签本身不是结论，正文与依据都不动；若需改正文或产生新推断，仍走 `submit` 的待审规则。
- 两个 `expected` 参数任一不符即报 `REVISION_CONFLICT`；**该版本校验位于幂等判定之后**，因此同键同载荷的原样重发返回 `status=reused`（与 `submit`／`link-upstream` 一致），不会误报冲突。

#### `link-upstream`

为汇编材料等多来源派生内容登记**已核实存在派生关系**的上游版本（schema v17）。

```text
knowledge link-upstream --source-id compiled-material --source-version 1 \
  --upstream-file upstreams.json --data-dir TEMP_DATA --json
```

`--upstream-file` 为 JSON 数组。每项必填 `source_id`、`source_version`，可附 `status` 和 `note`。例如 `{"source_id":"record-a","source_version":1,"status":"partial","note":"汇编只引用了第一段"}`。`partial` 表示已经核实其中一部分确实构成派生依据。`status` 只接受 `verified`、`partial`，存入 v17 原有备注字段，示例读回为 `partial：汇编只引用了第一段`。原有只给说明性备注、或省略备注的已知关系仍可登记。

- 未解析线索留在核对材料中。`status=unresolved`、备注开头的独立 `unresolved` 标记（忽略大小写，兼容中英文冒号）、状态与备注冲突均返回 `INVALID_INPUT`（退出码 2）。
- 父来源必须存在、有效且原文可解析。自引用、重复或已登记的父项，以及沿单链或多上游关系能回到当前材料的父项，都会使整个请求失败。此前有效的关系继续有效。
- 与 `--derived-from-source-id` 的区别：那是**单链**上游，表达「这份材料派生自那一个版本」；本命令补足「汇编材料用了多条记录」的表达能力，不必任选一个父项代表全部，也不为每条关联复制正文。
- 撤回已建立的上游后，`affected` 会列出使用派生材料的知识条目与摘要。旧版 v17 已写入且备注明确标记为 `unresolved` 的行保留原值，双向关系查询、撤回传播、摘要依赖与查重均跳过该行。尝试重新登记同一对版本会提示复核历史登记。

#### `source-upstreams`

按**来源版本**读取已声明上游与引用它的下游材料；`direction` 为 `upstream`／`downstream`：

```text
knowledge source-upstreams --source-id src-pilot-compiled-domain --source-version 1 --data-dir TEMP_DATA --json
```

- 与 `sources` 的区别：`sources` 按知识修订列出其引用的材料；汇编材料常常只是来源版本（未成为知识条目），本命令直接按来源版本回答两个方向。
- 未知来源报 `INVALID_INPUT`，不返回空关系冒充「没有上游」。

#### 检索处的相关语义变化（调用方需知）

- `search-index`：`--query` 现在也匹配条目 ID（**按整体相等**，不按子串——子串会把 `--query dsh` 变成罗列全部 `dsh-*` 条目并挤掉真正的内容命中）；`--query` 与 `--tag` 同时给出时取**并集**（原先只按标签过滤，按主题查找会在任一侧缺失时漏项）。
- `recall`：新增 `found` 数组与 `status=found_without_excerpt`／`unknown_reason=no_quotable_excerpt`，把「有条目但无法形成可引用摘录」与「没有条目」分开；每项给 `reason`、`excerpt_available:false` 与 `next_step:read-body`。**`found` 只占用摘录之后的剩余预算**：先按与引入 `found` 之前完全相同的配额装可引用摘录，再装 `found`，因此同一查询的可引用摘录集合不因 `found` 存在而改变；`found` 被裁减时置 `found_truncated=true`（与「还有未返回摘录」的 `truncated` 区分）。
- `match-duplicates`：缺引用登记的旧条目仍作为候选出现；新增 `excerpt_basis`（`citation`／`statement_only`）标明比对依据，候选仍只提示比对，不自动合并。
- **依据已失效的条目**既不出现在 `evidence`，也不出现在 `found`：项目书把回退限定为「存在有效正式候选」，依据失效保持各自语义；其影响面由 `affected` 与按修订 `read-body` 承担。

## 4. 两个 Agent 的分工与约束

- **同一实现**：两边都执行本 CLI；没有任何一边拥有私有代码路径。数据集、状态过滤与体积预算因此天然一致。
- **状态一致性**：待审隔离、停用排除、`is_current` 唯一性由实现保证，不靠 AGENTS 文案约束。
- **实际回执**：双方须各自调用同一正式入口，不能由一边执行两遍再贴两个名称。2026-09-23 迁出 MSIX 私有目录及当时的读回结果见[历史验证第 14 节](verification/INDEXED_KNOWLEDGE_VALIDATION.md#14-共享数据迁出-msix-私有目录2026-09-23)。2026-10-04 已按用户修复与部署授权处理旧运行链的完整性标记，备份恢复后将正式库从 v12 升至 v16；Codex 实际读回通过，DSH 本轮未独立复验。证据见[部署核验](verification/KNOWLEDGE_DEPLOYMENT_20261004.md)。
- **资料范围**：自动测试继续使用独立合成库；正式库只处理用户授权的当前对话或选定材料。此次路径迁移保留既有记录，不读取日程运行库或额外私人镜像。
- **失败处理**：只核对全局 AGENTS 中的固定入口、数据根与本手册命令；仍失败就保留脱敏后的完整命令、stdout／stderr、退出码并停止。权限限制仅申请指定目录的访问，不全盘搜库、试读候选库、自动初始化或改 ACL。

## 5. 失败码

| `error.code` | 退出码 | 含义与调用方行为 |
| --- | --- | --- |
| `INVALID_INPUT` | 2 | 参数、ID、修订、limit、正文文件等不合法；**含参数解析阶段的失败**（枚举取值错误、缺必填参数）。修正后重提 |
| `PERMISSION_DENIED` | 4 | 缺少所需能力（如用 `submit` 去批准待审）；换具备相应能力的入口 |
| `SOURCE_RESTRICTED` | 4 | 选定材料或已知上游处于受限状态；不能作为普通知识依据发布 |
| `REVISION_CONFLICT` | 5 | `--expected-revision` 与当前最新修订不符；先重读再明确重提 |
| `SOURCE_CHANGED` | 5 | 选定来源已撤回、原文缺失或与登记版本不符；保留原版本，核对来源后明确重提 |
| `IDEMPOTENCY_CONFLICT` | 5 | 同键换载荷；换键或改用正确载荷 |
| `STORAGE_FAILED` / `AUDIT_FAILED` | 3 | 数据目录或审计写入故障；需人工检查，不要当作空结果 |
