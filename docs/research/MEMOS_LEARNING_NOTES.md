# Memos 学习与验证记录（节点一）

2026-09-21。**状态：节点一学习结论已用于路线裁定（Memos 不进入正式数据链路）；报告已按任务书 §节点一 四条完成修正，节点二实施中。** 本记录不构成安装、迁移或全局 AGENTS 修改授权。

范围：按 DSH 共享知识库任务书（`.worktrees/indexed-knowledge/docs/plans/INDEXED_KNOWLEDGE_DSH_HANDOFF.md`，该文件只存在于 `codex/indexed-knowledge` 工作树，未合入 `main`）节点一，对 Memos `v0.31.0` 做源码走读与空库隔离实测，产出复用清单、实测证据、最小改造建议与待审核问题。

> **修正说明（2026-09-21，按任务书 §节点一 四条）**：本报告初版有四处需要修正，已就地改正并保留原判断的可见痕迹——(1) §4.1 的体积口径把两次不同的测量混在一张表里，已改为在同一份响应上重测并分离“传输成本”与“模型消耗”；(2) §4.10 的 WAL 结论从“100% 必丢”收窄为“对应样本中只复制主库会丢失数据”，并区分强制结束与正常关闭；(3) §7.3 的 `is_current=0` 不再当作“待审隔离的结构证明”，改为只陈述实测事实并指明机制的真实依赖；(4) §8 补充实验目录的确切绝对路径。原候选方案保留为**当时的比较记录**，不再充当待裁定任务；路线已由用户裁定为“复用现有底座”，见 §8.5。

沿用索引式知识库成品选型的固定版本与主源链接（`.worktrees/indexed-knowledge/docs/research/INDEXED_KNOWLEDGE_PRODUCTS.md`，同样未合入 `main`），不重复广泛选型。对照[个人记忆规划](../plans/PERSONAL_MEMORY.md)与原方案第 3—5 节，本次新增范围是 personal/general 两区共用和 DSH/Codex 接入。

**证据分级**（全文沿用）：【源码核实】= 读过 v0.31.0 对应源码；【本机实测】= 本机运行 v0.31.0 实测所得；【推断】= 由前两者推导，未直接验证。

---

## 一、结论摘要

**建议：不采用 Memos 作为该共享知识库的唯一事实源；“薄适配”路线在当前证据下不成立，因为它要求把本项目最核心的四项语义重新建在 Memos 之外——而这四项在 Experience Core 现有底座中已经实现。**

判定依据是三项，每项都有本机实测或源码证据：

1. **Memos 原生没有修订历史，也没有“正式／待审”状态。** 更新是就地覆盖，旧正文不可恢复；`state` 只有 `NORMAL`／`ARCHIVED` 两个取值。项目要求的“冲突修订保留原正式版、待审不污染正式检索”**只能靠标签约定在应用层模拟**，Memos 不做保证（见 §3.2、§3.5、§4.5）。
2. **Memos 的列表接口无法只返回索引。** 服务端没有任何 `exclude_content`／`fields`／`read_mask` 开关，列表每条固定带完整正文；本机实测正文占列表响应 **72.7%** 字节。适配器丢弃正文后**进入模型的字节可降约 85%**，但**传输与解析成本照付**（见 §4.1）。
3. **现有 Experience Core 底座已经实现了 Memos 缺失的那四项**：`asset_revision` 修订表、`published_state ∈ {published, pending_review}`、`is_current` 的“每资产至多一个当前修订”数据库不变量、`audit_event` 单调审计。它的 `application/backup.py` 也已经用 SQLite 在线备份 API 处理了 §4.10 那类 WAL 问题，并在代码注释里独立记录了同一类现象（见 §7.1、§4.10）。

   需要如实区分：这套机制的**存储与仓储层是通用的、且已被知识类型测试覆盖**（`tests/` 中大量以 `kind=AssetKind.KNOWLEDGE` 调用 `publish_asset_revision`），但 **`src/application` 目前只把 `CatalogService` 接到技能**（`catalog.py` 的两处调用都是 `AssetKind.SKILL`）。也就是说：**知识侧的修订／待审／审计“机制已具备并有测试”，缺的是应用用例与对外暴露**，不是从零造存储。

   同时按 §7.3 的分层：`ux_asset_revision_one_current` 只保证“**至多**一个 current”，**不保证“待审不能是那一个”**——后者依赖 `WriteCoordinator` 的应用层判断。

换句话说：**采用 Memos 不是“用成品省事”，而是要在一个缺少版本与审核语义的存储上，把本项目已有的底座再造一遍。** 任务书“若需要重写上游存储或管理界面，先比较复用 Experience Core 已有版本、审核、审计底座的成本，不为了采用成品而再造一套底座”，正是指这种情形。

**但 Memos 有真实可复用的部分**，不建议整体否定。可考虑的复用点见 §8.2：原文字节保真的导出格式、中文字面子串检索、MIT + 单二进制 + 约 37 MB 常驻内存的低成本运行。

**建议的下一步（已由用户裁定采纳）**：在**现有底座**上补一块共享知识模块 + 一个 DSH/Codex 都能调用的统一入口，而不是把事实源迁到 Memos。当时的三个候选见 §8.2，成本对比见 §7.4，裁定结果见 §8.5。

---

## 二、版本、来源与本机运行环境

### 固定版本核对【本机实测】

| 项 | 值 |
| --- | --- |
| 版本 | `v0.31.0`（`memos.exe --version` 输出 `0.31.0`） |
| 官方包 | [memos_0.31.0_windows_amd64.zip](https://github.com/usememos/memos/releases/download/v0.31.0/memos_0.31.0_windows_amd64.zip) |
| 压缩包大小 | 22,181,849 字节（21.2 MiB），与选型研究记录的 GitHub API 值一致 |
| 压缩包 SHA-256 | `648974A02D4FFE1E038FCDD81562E8EF64C7C38BCEE920F5E7750DD07A8D7723` |
| 解压后 `memos.exe` | 68,137,472 字节（单文件，无附带目录） |
| 数据库 schema 版本 | `0.31.8`（启动日志 `database initialized successfully schemaVersion=0.31.8`） |
| 许可证 | MIT（选型研究已核实，本次未复核） |

源码走读【源码核实】全部读自 tag `v0.31.0`（commit `2b2192d4e153bd04f1d325b60fd880cf00d68b01`，2026-09-19 发布），**不是 main 分支**；经 `raw.githubusercontent.com/usememos/memos/v0.31.0/...` 读取。

### 本机运行方式【本机实测】

- **实验根目录（确切绝对路径）**：`<USER_HOME>\AppData\Local\Temp\dsh-Qz9qBL\memos-node1\`
  - 该路径带 DSH 的**会话级临时目录**前缀（`dsh-Qz9qBL`），所以直接找 `%TEMP%\memos-node1` 会找不到——Codex 复核时正是如此。`%TEMP%` 本身即 `<USER_HOME>\AppData\Local\Temp\dsh-Qz9qBL`（本会话进程的 TEMP）。
  - 目录内容：`app\memos.exe`（二进制）、`dl\`（原始 zip）、`data\`、`clean-data\`、`wal-growth\`（60→68 条，§4.1 与 §4.10 的样本库）、`import-target2\`、各 `bk-*` 备份对照目录、`export_x\`（解压后的导出包）、`logs\`。
  - 关键脚本：`req.mjs`（通用请求器）、`exp.mjs`／`exp2.mjs`／`exp3.mjs`／`exp4.mjs`（四组功能试验）、`cost.mjs`（列表体积）、**`measure41.mjs`（§4.1 修正后的重测脚本）**、`backup.ps1`／`backup2.ps1`／`walgrowth.ps1`／`final.ps1`（备份与重启对照）、`online-backup.py`（在线备份）、`snippet.mjs`（摘要截断）、`ts.mjs`（时间戳）、`count.mjs`（计数探针）、`inspect-existing.mjs`（只读核对现有底座库）。
  - 关键结果文件：`state.json`（该库的 PAT 与用户名）、`export.zip`／`roundtrip-export.zip`、`logs\*.log`。
  - **核实状态**：上述资料在本次修正时**仍然存在**（会话临时目录未被清理），已用 `measure41.mjs` 重跑 §4.1 得到修正后的数字。
- 独立临时数据目录，**不在仓库内，未触碰任何现有数据**；回环地址 `127.0.0.1:18321`；隐藏窗口运行；实验结束后**已确认无遗留 `memos` 进程、18321 端口无占用**。
- 常驻内存：`WorkingSet` 36.7—41.3 MB（多次采样），`PrivateMemory` 63.2—66.7 MB。
- 网络：本机 `curl`／`Invoke-WebRequest` 因 schannel `SEC_E_NO_CREDENTIALS` 无法访问 GitHub，改用 Node.js `fetch`（走本机 `http_proxy=127.0.0.1:7897`）下载与测试；这是本机环境限制，与 Memos 无关。

### 数据目录实际布局【本机实测】

空库首次启动即在数据目录生成三个文件，**没有 `-journal`**：

```
memos_prod.db        4,096 字节
memos_prod.db-shm   32,768 字节
memos_prod.db-wal  173,072 字节   （空库即有内容）
```

实测 `PRAGMA journal_mode` 返回 `wal`。这与源码一致：`store/db/sqlite/sqlite.go` 把 `_pragma=journal_mode(WAL)` **硬编码**在 DSN 里，无 CLI 开关可关【源码核实】。

### 合成资料

全部为虚构中文资料（主题：通勤偏好、项目代号、Git 技巧、咖啡因上限、周报习惯、SQLite 备份、会议偏好等），带 `#knowledge/personal`、`#knowledge/general`、`#来源/虚构样本X`、`#state/pending`、`#state/approved` 标签。**未导入任何真实个人记录、未迁移任何已有知识、未调用任何模型服务。**

---

## 三、数据流七段走读（源码判断）

### 1. 写入

- 建条目：`POST /api/v1/memos`，body 直接是 `Memo`；实际可写字段为 `content`、`visibility`（默认 `PRIVATE`）、`space`、`create_time`／`update_time`、`attachments`／`relations`／`location`【源码核实】。
- **`tags` 是 `OUTPUT_ONLY`，不能在请求里写**：标签只能写进 `content` 的 `#tag`，由服务端解析【源码核实】。
- **`CreateMemo` 不读 `pinned`**：置顶必须额外发一次 PATCH【源码核实】。
- **没有 memo 批量接口**：只能循环单条调用，或走 `ImportMemos` 分块上传【源码核实】。

### 2. 标签／分区

- **没有 `tag` 表，也没有 `memo_tag` 表**。标签是 `memo.payload` 这个 JSON 文本列里 `$.tags` 的字符串数组；`memo.tags` 列在 v0.24 迁移中已被 `DROP`【源码核实】。本机只读查库确认：26 张表里没有 `tag`／`memo_tag`。
- 标签**完全由正文派生**，没有独立于正文的标签编辑入口；正文一改，`payload` 整体重算【源码核实】。
- 层级靠**写入祖先**实现：`#knowledge/personal` 会展开为 `["knowledge", "knowledge/personal"]`；这是精确成员匹配，**不是前缀匹配**【源码核实】。
- **标签匹配区分大小写**（`COLLATE BINARY`），与 `content.contains` 的行为相反【源码核实】。

### 3. 查询

- `ListMemos` 请求只有六个字段：`page_size`、`page_token`、`state`、`order_by`、`filter`、`show_deleted`。**没有 `exclude_content`、`fields`、`read_mask`**【源码核实】。
- `filter` 是 CEL 表达式，支持 `content.contains/startsWith/endsWith`、`in`、`&&`／`||`／`!`、`tags.exists`／`all`／`exists_one`、`sets.*`、时间戳比较等【源码核实】。
- `content.contains("中文")` 在 SQLite 上编译为：
  ```sql
  memos_unicode_lower(`memo`.`content`) LIKE memos_unicode_lower(?) ESCAPE '\'
  -- 参数: %中文%
  ```
  `%`、`_`、`\` 被转义为字面量；用注册进 SQLite 的 Go 函数做 Unicode 折叠，因此**不区分大小写**。【源码核实】
- **没有 FTS 表，`content` 也没有索引**：所有正文检索都是 `memo` 全表扫描 + 逐行 LIKE，且**不按相关性排序**【源码核实】。
- 分页：`page_size` 默认 50、上限 1000；`page_token` 是 base64 的 `{limit, offset}`，**带 token 时请求里的 `page_size` 被忽略**【源码核实】。

### 4. 单条读取

- `GET /api/v1/memos/{id}`，返回含 `content` 的完整 `Memo`。归档条目作者本人（及管理员）仍可直读正文【源码核实】。

### 5. 修改／归档

- 更新用 **`PATCH`**（不是 PUT）：`PATCH /api/v1/memos/{id}`，**`updateMask` 走 query**；允许的 path 有 `content`、`pinned`、`state`、`create_time`、`update_time`、`space`、`visibility`、`location`、`attachments`、`relations`；`display_time` 明确报错【源码核实】。
- **更新是就地覆盖**：`UPDATE memo SET content=? WHERE id=?`，旧正文不落任何历史行。存储层只有乐观并发检查（比较调用方持有的 content 字符串，冲突返回 `ErrMemoMutationConflict`），**不保存被覆盖的版本**【源码核实】。
- 归档没有独立端点，是 `updateMask=state` + `body {"state":"ARCHIVED"}`。默认列表排除归档；`state=ARCHIVED` 列表仅作者可见【源码核实】。
- 删除是**物理删除**（`DELETE FROM memo`），级联清理 reaction／relation／attachment【源码核实】。

### 6. 导出／恢复

- v0.31.0 **新增**导出与导入：`GET /api/v1/{user}:exportMemos`（返回裸 ZIP）、`POST /api/v1/{user}:importMemos`（分块上传协议）【源码核实】。
- 导出 ZIP 布局：`manifest.json` + `memos/<uid>.json`（元数据）+ `memos/<uid>.md`（**正文按原始字节，无 front matter、无重写链接**）+ `attachments/...`【源码核实，本机实测见 §4.8】。
- 导出**只含本人创建的 memo**，不含用户／设置／令牌／Space 本身；官方格式文档把 “Preserving revision history”“Instance backup” 明确列为 Non-goals【源码核实】。**导出不是实例级备份。**
- schema 迁移**不可逆**：`migrator.go` 在库内 schema 版本高于二进制版本时直接报错拒绝降级【源码核实】。这是“固定 v0.31.0”的硬理由。

### 7. MCP 入口

- `/mcp` 使用 **Streamable HTTP**，`stateless` + `JSONResponse`【源码核实】。
- **36 个工具**（`catalog.go` 里编译期硬编码的 allowlist），含 `memo_list_memos`／`memo_create_memo`／`memo_get_memo`／`memo_update_memo`／`memo_delete_memo`、附件、reaction、relation、space 全套，以及只读的 `auth_get_current_user`【源码核实，本机实测工具清单一致】。
- 工具调用**在进程内转发到同一个 REST 路由**，所以权限、过滤、分页语义与 REST 完全一致【源码核实】。
- **没有“只返回索引／摘要”的工具，也没有可请求“不返回正文”的参数**；`memo_list_memos` 走的就是 `ListMemos`，每条带完整正文【源码核实 + 本机实测】。
- **没有工具裁剪或白名单配置**：allowlist 是编译期常量，`profile.Profile` 里没有 MCP 相关项，也不存在 `MEMOS_MCP_*` 环境变量【源码核实】。

---

## 四、本机实测结果

以下全部为【本机实测】，使用虚构资料。脚本与日志保留在 `%TEMP%\memos-node1\`（临时目录，未入库）。

### 4.1 列表正文问题（对应“列表正文如何在进入模型前裁剪”）

**修正说明**：初版把两次不同测量的数字放进同一张表（`77,750 / 100,340` ≈ 77.5%，却写成 74.5%）。那一版的“总量 100,340”与“正文 77,750”并非来自同一次响应填充。现已用 `measure41.mjs` 在**同一份 `pageSize=1000` 响应**上重测，并把两个本就不同的量分开陈述：

- **量 A（传输／解析成本）**＝HTTP 响应体字节，适配器无法避免；
- **量 B（模型消耗）**＝适配器投影为索引后真正进入上下文的字节。

样本：本机合成库 `wal-growth`，68 条，`pageSize=1000` 单次响应，`nextPageToken` 为空（无后续页）。

| 观测 | 结果 |
| --- | --- |
| **量 A**：响应体总字节 | **111,763** |
| 其中 `content` 正文字节 | **81,267（72.7%）** |
| 其中 `snippet` 字节 | 1,620（1.4%） |
| 其余字段字节 ≈ | 28,876 |
| **量 B**：索引投影总字节 | **17,186** |
| 量 B 相对量 A 缩小 | **84.6%** |

只取 5 条（默认预算）时：原生响应 5,197 字节（其中正文 2,604），索引投影 1,569 字节。

最长条目 `memos/UYY5feYH2MCXYcMMQNuqfz`：`content` 1,532 字节，`snippet` 仅 13 字节。

**结论**：服务端**确实**把全文下发。适配器丢弃正文后，**进入模型的字节数确实大幅下降（本次 84.6%）**，所以“列表正文在进入模型前裁剪”是有效的；但**量 A 的传输与解析成本与被裁剪多少无关，仍然照付**。两个量必须分开记账，不能用模型侧的缩减率去描述传输成本。

【上一版数字的处置】初版表中的 `100,340`／`77,750`／`74.5%` 与 `pageSize=5 时 74.2%` 等行来自早先一次 `cost.mjs` 运行，与同表其它行不同源；**已作废，以上表为准**。原 `cost.mjs` 在本机仍可复现同类量级（条目数后来增至 68，故具体数字随库增长而变化，这是意料之中的）。

### 4.2 中文检索（对应“中文字面检索不冒充语义检索”）

| 查询 | 命中 | 说明 |
| --- | --- | --- |
| 两字中文 `拿铁` | 1 | 可用 |
| 两字中文 `通勤` | 3 | 可用 |
| 四字中文 `虚构样本` | 10 | 可用 |
| 单字 `通` | 4 | 可用 |
| 拉丁 `sqlite` | 2 | **与 `SQLITE` 同结果 → 不区分大小写** |
| 含 LIKE 元字符 `%` | 0 | 元字符被正确转义为字面量 |
| `通勤 地铁`（跨标点） | 0 | 子串必须连续，不跨标点 |

**结论**：两字中文子串检索**原生可用**，`contains` 是字面 `LIKE`，确非分词或语义检索。

### 4.3 两区与状态过滤（对应“简介如何关联有效记忆／冲突修订保留正式版”）

| 过滤表达式 | 命中 |
| --- | --- |
| `"knowledge/personal" in tags` | 6 |
| `"knowledge/general" in tags` | 4 |
| `"knowledge" in tags`（父标签） | 10 |
| `"state/pending" in tags` | 1 |
| `"state/approved" in tags` | 1 |
| `"来源/虚构样本A" in tags` | 5 |
| `"knowledge/personal" in tags && !("state/pending" in tags)` | **5**（正确排除了待审候选） |
| `content.contains("通勤") && "knowledge/personal" in tags` | 3 |
| `sets.contains(tags, ["knowledge/personal","state/approved"])` | 1 |
| `tag in ["knowledge/general"]` | 13（含后续新建条目） |
| `tag == "knowledge/general"` | **400** `field "tag" does not support comparison` |

**结论**：personal／general 两区、来源标签、待审状态**都能用标签约定表达，过滤也确实生效**。这是一条真实可用的路径，但它是**约定而非保证**——Memos 不认识 `state/pending` 的含义，任何绕过约定的写入（包括在 Memos 原生界面直接编辑正文）都会破坏它。`tag == "x"` 写法在 v0.31.0 被拒，必须用 `"x" in tags` 或 `tag in [...]`。

### 4.4 分页

| 观测 | 结果 |
| --- | --- |
| `pageSize=3` 连续翻页 | 3、3、3、1 条，累计 10 条，**去重后仍 10 条（无重复）** |
| 末页 `nextPageToken` | 空字符串 |
| `pageSize=5000` | 返回全部 10 条（上限被收敛，未报错） |
| `pageSize=-1` | 200，按默认 50 条返回 |

**结论**：分页**原生可用**，`nextPageToken` 续查语义正确。

### 4.5 正文读取、修改与归档

| 试验 | 结果 |
| --- | --- |
| `PATCH` 不带 `updateMask` | **400** `invalid update path: name` |
| `PATCH ?updateMask=content` | 200，正文就地替换 |
| 更新后按**旧**正文检索 `ALPHA-111` | **0** |
| 更新后按**新**正文检索 `BETA-222` | 1 |
| 同一标题条目数 | 仍为 1（未分叉） |
| 归档（`updateMask=state`） | 200，`state=ARCHIVED` |
| 归档后默认列表 | 不含该条 |
| 归档后 `state=ARCHIVED` 列表 | 含该条（仅作者） |
| 归档后按 ID 直读正文 | 仍可读，正文完整 |
| 归档后关键词检索 | **不命中**（默认列表排除） |
| 恢复 `state=NORMAL` 后检索 | 重新命中 |
| 设置 `state=PENDING` | **400** `"PENDING" is not a valid value` |
| 设置 `state=REVIEW` | **400** 同上 |
| `DELETE` 后直读 | **404**（物理删除） |
| `showDeleted=true` 能否找回 | **否** |

**结论**：
- 归档是**软隐藏**且正文保留，可作“停用”使用；但它是**唯一**的软状态，**不能充当“待审”**。
- **修订会覆盖且不留历史**，这是“保留原正式版”的硬缺口。
- 前一次实验中 `PATCH` 返回 400 并**未**改变数据——说明失败是安全的（fail-closed），这点对可靠性有利。

### 4.6 标签解析细节

| 输入正文中的标签 | 解析结果 |
| --- | --- |
| `#项目 #项目 #Project #project` | `["项目","Project","project"]`（**完全重复的会去重，大小写不同视为不同标签**） |
| 正文中间出现 `#核心` | 被识别为标签（不要求行首） |
| 同行 `#一号 #二号` | 两个标签都识别 |
| `#知识/个人/偏好` | `["知识","知识/个人","知识/个人/偏好"]`（自动补祖先） |
| `#标签-连字符 #标签_下划线 #tag/子标签` | 全部识别 |
| **全角 `＃`** | **不识别**（`tags` 为空） |

### 4.7 标题与摘要提取（对“简介／索引”很关键）

| 输入 | `property.title` | `snippet` 长度 |
| --- | --- | --- |
| 有 `# H1` | 正确提取 | — |
| 只有 `## H2` | **空** | — |
| 无任何标题 | **空** | — |
| 中文长正文、**含空格** | — | 55 字符，正常截断 |
| 英文长正文 | — | 64 字符，正常截断 |
| **中文长正文、无空格（典型中文散文）** | — | **仅 7 字符**，内容为 `"标题甲 ..."` |

**这是一项重要发现**：`snippet` 由 `GenerateSnippet(content, 64)` 生成，截断函数在最后一个空白处断开。**典型中文没有词间空格，于是 64 字预算内找不到断点，摘要退化为“标题 + 省略号”**。本机对 150—530 字的中文正文反复复现，`snippet` 长度稳定在 7 或 13 字符。

**推论**：若把 Memos 的 `snippet` 当作索引层“短摘要”直接使用，**中文知识库的摘要基本不可用**；适配器必须自己从正文生成摘要。`property.title` 也要求正文首块必须是 H1，需靠约定保证。

### 4.8 导出／恢复（对应“导出恢复”）

- 导出：`GET /api/v1/{user}:exportMemos` 返回 200，`content-type: application/vnd.usememos.export+zip`，实测 17,698 字节（26 条）。解压结构确认为 `manifest.json` + `memos/<uid>.json` + `memos/<uid>.md`。
- `manifest.json` 内容：`{"format":"memos-export","formatVersion":"1.0","generator":{"name":"memos","version":"0.31.0"},"exportTime":"...","scope":{"kind":"USER",...},"counts":{"memos":26,"attachments":0}}`。
- 正文保真：`memos/<uid>.md` 与 API 返回的 `content` 一致，**未被重写**。
- **导出包含归档条目**（`state: "ARCHIVED"` 出现在 JSON 中）。
- **往返验证**：把 60 条的库导出（38,088 字节），在**全新空目录**起一个实例并导入 → `{"created":60,"updated":0,"skipped":0,"failed":0,"warnings":[],"failures":[]}`，导入后条目数 60，**`tags`、`state`、`createTime` 均保留**。
- 导入协议要点（实测踩坑记录）：首次调用必须传 `spec`（`{"spec":{"totalSize":N},"writeOffset":0}`）才返回 `uploadId`；只传 `upload` 会被拒 `spec or upload_id is required`；`validateOnly` 需要带 `uploadId` 才产出 plan（本机在 committedSize=0 时未返回 plan，需在数据提交后调用）。分块上限实测 `maxChunkSize=2,097,152`。

**结论**：导出／导入**原生可用且正文保真**，是 Memos 最有价值的可复用能力之一。

### 4.9 MCP 入口

| 试验 | 结果 |
| --- | --- |
| `POST /mcp` `initialize` | 200，`serverInfo {name:"memos", version:"0.31.0"}`，无 session 头（stateless） |
| `tools/list`（**匿名**） | **200**，可列出全部工具；`ttlMs: 86400000` |
| 工具总数 | **36**，与源码 allowlist 一致 |
| 匿名 `tools/call memo_list_memos` | 200，但结果为 `isError:true`，文本 `401 Unauthorized: authentication required` |
| 带 PAT `tools/call` | 200，正常返回数据 |
| 伪造 PAT | 同上返回 `401 Unauthorized` |
| `memo_list_memos pageSize=3` | 200，**响应含完整正文**（`"content"` 字段带长文本） |
| `memo_get_memo` | 参数名是 **`memo`**（不是 `name`），传错报 `missing required argument "memo"` |
| 是否有“只返回索引”的工具 | **没有** |

**结论**：`/mcp` 连通、鉴权有效（fail-closed）、工具可用。但**工具目录是固定的 36 个，无法裁剪成“只暴露索引查询”**，也无法约束模型必须“先索引后正文”。MCP 层不强制鉴权，但底层 REST 会拒——所以匿名拿不到数据。

### 4.10 备份与重启（对应“导出恢复”与备份可靠性）

背景：数据目录里 `memos_prod.db` 一直是 4,096 字节，而 `-wal` 持续增长。

**样本范围声明**：以下结论**仅由本机这一组样本**得出（Windows、`--driver sqlite`、v0.31.0、WAL 模式、本次进程的启停方式）。它证明的是“在这些样本里，只复制主库会丢失数据”，**不外推为“任何情况下只复制主库都 100% 必丢”**——那需要另外证明 WAL 永不被 checkpoint。

| 试验 | 结果 |
| --- | --- |
| 写入 60 条、`-wal` 达 1.9 MB 后 | `memos_prod.db` 仍是 4,096 字节 |
| **强制结束**进程后（`Stop-Process -Force`） | `-wal` **没有**被合并回主库，仍是 1.9 MB |
| 重启同一目录 | **数据完好**（60 条），WAL 由 SQLite 自动恢复 |
| 热备份：只复制 `memos_prod.db`（进程运行中） | 该样本中**全部数据丢失** → 恢复后 401，启动日志显示 `initializing new database with latest schema`（当成空库重建） |
| 冷备份：**强制结束**后只复制 `memos_prod.db` | 该样本中**同样全部丢失** |
| 热备份：复制 `.db` + `.db-wal`（不含 `-shm`） | 60 条完好 |
| 热备份：复制整个数据目录（三件套） | 60 条完好 |
| 冷备份：复制整个数据目录（三件套） | 60 条完好 |
| 运行中在线备份（SQLite backup API，**只读连接**） | 68 条**全部**捕获，快照 278,528 字节 |

**正常关闭与强制结束要分开看**：本机实验中**没有**观察到正常关闭触发 WAL checkpoint 合并——但该次“正常关闭”并未真正走完优雅关闭路径（`taskkill` 不带 `/F` 对无控制台的 `memos.exe` 返回 `Access denied`，最终仍是强制结束）。因此“正常关闭是否 checkout WAL”在本记录中属**未验证**，不能据本实验断言正常关闭也会丢数据。

**结论**：
1. 在本次样本中，数据长期留在 `-wal` 而不回主库；因此“备份 `memos_prod.db`”这一直觉做法**在这些样本里会丢失已提交数据**，且用强制结束也不能挽救（结束本身不合并 WAL）。
2. **运行中逐文件复制整个数据目录并不保证一致性**：`.db`、`-wal`、`-shm` 三者在复制过程中可能不同步，本次“三件套复制成功”只说明该样本这一次可用，不能当作一致性保证。
3. 因此正式备份应当使用 **SQLite 在线备份 API**（读事务取一致快照），或**停机后再**复制整目录。本机已验证在线备份可用且只读源库。
4. 值得注意：**现有 Experience Core 的 `application/backup.py` 已经用在线备份 API 处理这个问题**，其模块注释独立记录了同类现象（“直接复制 `.db` 文件会丢数据（核验记录 §4.1 用运行中的连接复现：25 行已提交数据只剩 0 行）”）。本次在 Memos 上复现的是同一类现象，属于**独立佐证**，而非同一证据的重复引用。

---

## 五、失败项与未验证项

### 5.1 明确失败／不可用

| 项 | 状态 |
| --- | --- |
| 服务端抑制列表正文 | **不存在此能力**（无 `exclude_content`／`fields`／`read_mask`） |
| 修订历史 | **不存在**（就地覆盖，旧版不可恢复） |
| “待审／正式／停用”三态 | **只有两态**（`NORMAL`／`ARCHIVED`），`PENDING`／`REVIEW` 被拒 400 |
| 来源／来源版本字段 | **不存在**（只能用正文约定或标签承载） |
| 简介实体 | **不存在**（`property.title` 依赖 H1；摘要对中文长文退化） |
| memo 批量写／删接口 | **不存在** |
| MCP 工具裁剪 | **不存在**（36 个固定工具） |
| 实例级备份 | **不存在**（导出明确不含用户／设置／令牌） |
| schema 降级 | **被拒**（不可逆） |
| `tag == "x"` 写法 | 400 被拒，须用 `"x" in tags` |
| 全角 `＃` 标签 | 不被识别 |
| 独立标签写 API | 不存在（必须写正文） |
| `CreateMemo` 置顶 | 不生效，需额外 PATCH |

### 5.2 未验证／未覆盖

- **未在 Memos 中做过任何模型调用或自动提取试验**（任务书要求不启动项目模型、嵌入服务或批量提取）。因此“自动积累”的真实表现未测。
- ~~未验证 Memos 原生 Web 界面直接编辑是否会绕过标签约定~~ —— **已无需验证**：路线裁定 Memos 不进入正式数据链路（任务书 §节点一）。
- 未验证并发写下的冲突行为（多客户端同时 PATCH 同一 memo）。
- 未验证 `show_deleted` 的实际语义（源码显示 `ListMemos` 未读取该字段，本机也未见效果，但未穷尽）。
- 未验证 MySQL／Postgres 后端（本项目只用 SQLite）。
- 未验证大库规模下的检索性能（本机最大 68 条，全表扫描的代价无法外推）。
- 未验证中文分词的召回质量（本机只测了字面子串，未做召回率测量）。
- 未复核 Memos 的 MIT 许可证原文（沿用选型研究结论）。
- **未验证正常关闭是否会 checkpoint WAL**：本机的“正常关闭”尝试被拒（`taskkill` 无 `/F` 对无控制台进程返回 `Access denied`），最终仍强制结束，因此 §4.10 只陈述“强制结束不合并 WAL”。
- 未在真实 Memos 实例上做 DSH／Codex 的实际连接回执；该路线的客户端配置事实见 §8.3，**不构成接通证据**。

**关于子代理结论的采纳**：子代理 C（现有底座与双 Agent 接入盘点）的结论已由我逐条独立复核并采纳，其中两条修正了本记录初稿——`AssetKind.KNOWLEDGE` 在 `src` 内无写入方（仅测试使用），以及 Codex 侧不接受字面 `bearer_token`。其“检索／简介／分区／停用删除”等缺口判断，我已对照源码确认。

---

## 六、最小补缺三分法

按任务书第 25 行的分类，把项目所需能力逐项归位。

### A. 原生可用（不必改代码）

| 能力 | 依据 |
| --- | --- |
| 唯一存储与稳定 ID | `memos/{uid}`，`uid` 唯一【源码核实】 |
| 中文两字子串检索 | 本机实测 `拿铁`→1、`通勤`→3 |
| 大小写不敏感子串检索 | 本机实测 `sqlite`＝`SQLITE` |
| 标签与层级分区过滤 | 本机实测两区、来源、状态、组合过滤均生效 |
| 分页与续查 | 本机实测 3+3+3+1 无重复 |
| 按 ID 读正文 | 本机实测 |
| 归档作停用（正文保留、默认排除） | 本机实测 |
| 导出／导入（正文保真） | 本机实测 60/60 往返成功 |
| MCP 入口与鉴权 | 本机实测 36 工具、fail-closed |
| 回环私用、无外网依赖 | 不传 `--instance-url` 即 PRIVATE 模式【源码核实】 |

### B. 约定即可（写进规范就能用，但无强制）

| 能力 | 约定方式 | 风险 |
| --- | --- | --- |
| personal／general 分区 | `#knowledge/personal`、`#knowledge/general` | 写错标签即丢失分区 |
| 来源与来源版本 | `#来源/...` 标签 + 正文约定 | 无字段、无约束；本机已验证可过滤，但不可靠 |
| 待审隔离 | `#state/pending` + 查询必带 `!("state/pending" in tags)` | **任何漏带该条件的查询都会把待审内容当正式内容**；本机已验证带条件时正确、不带时确实混入 |
| 标题 | 正文首块必须是 H1 | Memos 不强制；H2 或无标题时 `title` 为空 |
| 索引条数默认 5 | 客户端传 `pageSize=5` | 服务端默认 50 |
| 简介 | 用固定 ID 的专用条目承载 | 无聚合能力，需适配器维护 |

### C. 必须代码适配（Memos 不做保证）

| 能力 | 为什么必须自己做 |
| --- | --- |
| **修订历史／保留原正式版** | 存储层就地覆盖，无历史表；旧正文物理消失（本机实测旧串检索 0 命中） |
| **正式／待审状态机与发布事务** | 只有 `NORMAL`／`ARCHIVED`；跨 memo 的“审核通过才切换当前版本”无事务支持 |
| **列表正文裁剪** | 服务端无开关；只能客户端丢弃（成本照付） |
| **索引摘要生成** | `snippet` 对典型中文长文退化为 7 字符（本机实测） |
| **来源版本追溯** | 无字段，只能自定义 |
| **一致性备份** | 必须用在线备份 API 或整目录复制（本机实测只复制 `.db` 会全丢） |
| **双写防护** | Memos 不会阻止 Experience Core 也写同一份知识 |
| **MCP 工具裁剪／索引优先纪律** | 36 个固定工具，无法裁剪，只能靠提示词与适配层约束 |

**归类结果**：项目在《个人记忆规划》与任务书节点二里点名的核心要求——**修订与维护、冲突待审、简介、来源版本、索引优先**——**五项全部落在 C 类**。A 类提供的是通用笔记能力，B 类靠约定能勉强覆盖分区与标签。

---

## 七、与现有 Experience Core 底座的对照

这是本记录对“是否值得采用”最关键的一节。任务书要求：若需要重写上游存储或管理界面，**先比较复用 Experience Core 已有版本、审核、审计底座的成本**。

### 7.1 现有底座已经实现了什么【代码核实】

`src/experience_core/adapters/sqlite/schema.py`（迁移至 v10）：

| 现有结构 | 对应 Memos 的缺口 |
| --- | --- |
| `asset(asset_id, kind ∈ {knowledge, skill})` + `asset_revision(asset_id, revision, statement, scope, ...)` | Memos **没有**修订实体 |
| `asset_revision.published_state ∈ {published, pending_review}` | Memos **只有** `NORMAL`／`ARCHIVED` |
| `asset_revision.verification_state ∈ {unverified, verified}` | Memos **没有**验证状态 |
| `is_current` + 部分唯一索引 `ux_asset_revision_one_current`（每资产至多一个当前修订，**数据库不变量**） | Memos 无“当前版本”概念 |
| `audit_event` + 单调 `sequence`（`ux_audit_event_sequence`） | Memos **没有**审计表 |
| `branch(state ∈ {open, approved, rejected, retained}, proposed_statement)` | Memos **没有**冲突分支 |
| `idempotency_record`（主体+操作+范围+请求指纹） | Memos **没有**幂等记录 |
| `source(source_id, source_version, content_fingerprint, sensitivity)` + `source_text`（原文按内容寻址，**不存进数据库**） | Memos 无来源版本；正文存 DB 的 TEXT 列 |
| `asset_revision_source`（多来源） | Memos 只靠标签 |
| `tag` / `memo_tag` / `skill_tag`（**真实的关系表**，不是 JSON） | Memos 标签在 JSON 列里且**无索引** |
| `restricted_source` / `screening_decision`（受限原文受控暂存 + 人工裁定留痕） | Memos 无此概念 |
| `import_batch` / `import_batch_item` / `aggregate_entry`（可续跑清点、条目身份与去重） | Memos 无 |

应用层：

- `application/catalog.py` 的 `CatalogService` 提供 **`tags()` / `skills(query, tag)` / `memos(query, tag)` / `read_memo(source_id, version)` / `read_skill(asset_id, revision)`**——**这正是“先查索引、再按 ID 读正文”的现成接口形态**：`list_memos` 返回的 `MemoSummary` 只有 `source_id`、`version`、`title`、`tags`、`recorded_at`，**正文不在列表结果里**，需要另调 `read_memo`。
- `publish_skill()` 要求 `Capability.REVIEW` 才能从待审转为已发布——**审核门已经存在**【代码核实】。
- `domain/versioning.py` 的 `Revision`（只增不减）与 `SchemaVersion` 明确分离；`domain/storage.py` 的 `PublishedState`／`VerificationState`／`BranchState`／`StatementType` 同时用于数据库 `CHECK` 约束。
- **但 `CatalogService` 目前只服务技能**：`catalog.py` 两处 `publish_asset_revision` 调用都是 `AssetKind.SKILL`。`asset_revision` 的待审／正式机制**在存储层是通用的**（`tests/test_write_loop.py`、`tests/test_backup_restore.py` 里大量以 `kind=AssetKind.KNOWLEDGE` 调用并断言），但**没有面向知识的应用用例**。因此“知识已入库／知识侧审核已跑通”**不成立**。
- `CatalogService.read_memo` 读的是 `source` 表里 `origin_uri NOT LIKE 'skill:%'` 的**普通来源**（即导入的备忘材料），与 `asset`／`asset_revision` 是两条线。技能正文与备忘正文目前**共用 `source` 表**，靠 `origin_uri` 前缀区分——将来拆库时这条耦合需要一并拆开。


### 7.2 现有底座的缺口【代码核实】

| 缺口 | 说明 |
| --- | --- |
| **没有对外接口** | 只有 CLI（argparse 子命令 `info`/`desktop`/`config`/`store`/`import`）；全仓库 **grep `mcp` 无命中**，也没有 HTTP／REST 服务端（只有出站的 `adapters/deepseek.py` urllib 调用） |
| **知识侧应用用例未接** | `AssetKind.KNOWLEDGE` 只出现在 `domain/storage.py` 的枚举与 DDL 的 `CHECK` 里；`src/application` 中 `publish_asset_revision` 的两处调用**都是 `AssetKind.SKILL`**。存储与仓储层通用且已被知识类型测试覆盖，但**没有面向知识的发布／待审用例** |
| **分支只有仓储，没有用例** | `branch` 表与 `AssetRepository.add_branch`／`get_branch_proposal` 只有仓储定义与测试调用，**`src` 内无 propose／approve／reject 用例**。唯一在用的审核路径是 `CatalogService.publish_skill`（技能） |
| **知识检索基本没有** | `CatalogRepository.list_memos`／`list_skills` 只有 `LIKE '%q%'` 子串匹配 + `LIMIT 100`；无 FTS5、无向量、**无分页 token**。返回的 `MemoSummary` 只有 `source_id`／`version`／`title`／`tags`／`imported_at`，**不含 `published_state` 与来源引用** |
| **没有“简介”层** | 未见简介实体或聚合逻辑；只有 `docs/plans/PERSONAL_MEMORY.md`【仅文档约定，且自标“尚未实现”】 |
| **没有显式的 personal／general 分区** | `asset.kind` 只有 `knowledge`／`skill`；两区尚未落地 |
| **停用／删除语义未定** | 无 soft-delete 列；`domain/storage.py` 明写删除语义未定、不提供破坏性清理。唯一“释放”是 `restricted_source.released` |
| **脱敏日志偏弱** | `domain/screening.py` 只做受限分流且不回显命中文本；`cli.py` 仅 `logging.getLogger` + 级别配置，**无 FileHandler／脱敏 formatter**；`audit_event.detail` 只存 `published_state=...` 这类摘要 |

**重要限定**：上表第 1—2 行的缺口是**接线与用例层面**的，不是存储能力缺失。§7.4 的成本对比据此判断——现有的“已具备”指**存储／仓储／约束／测试**，不含“面向知识且对外可调用的用例”。


### 7.3 本机真实数据核对【只读实测】

对 `<REPO_ROOT>\.worktrees\scheduler-mvp\data\scheduler\experience_core.db`（303,104 字节，只读打开，**未做任何写入**）：

- 26 张表，schema v10，10 条迁移记录。
- `asset` 1 行（`kind=skill`）；`asset_revision` 1 行，`published_state=pending_review`、`verification_state=unverified`；**`is_current=1` 的修订为 0 行**。
- `audit_event` 11 行，`idempotency_record` 11 行。
- `source` 10 行（全部 `normal`），`source_text` 10 行；正文本体在 `data/scheduler/text/memos/` 下按内容寻址存放。
- 日程数据：`schedule_input` 12 行、`schedule_entry` 4 行、`schedule_event` 61 行。
- 标签字典 4 条（用户交互／桌面／日程／后台）。

**关于 `is_current=0` 的准确读法（修正）**：这只是**一份特定库在某一时刻**的观测事实——该库唯一的资产是一个待审技能，因此确实没有 current 修订。

它**不能**用来证明“待审隔离是结构保证的”。准确的机制归属是分层的：

| 保证层次 | 由谁提供 | 强度 |
| --- | --- | --- |
| “每个资产至多一个 current 修订” | 部分唯一索引 `ux_asset_revision_one_current` | **数据库不变量**（结构保证） |
| “待审修订不得成为 current” | `WriteCoordinator._store_asset_revision` 里 `is_current = (published_state is PUBLISHED)` 这一行判断 | **应用层判断**，由回归测试覆盖 |

也就是说：**唯一索引保证的是“至多一个”，不是“待审不能是那一个”**。后者靠 `WriteCoordinator` 的代码路径成立，若将来出现第二条写入路径绕过它，索引不会拦截。本记录不再把实库的零行观测当作结构证明。

同时，**机制存在不等于知识闭环完成**：本次修正时 `src/application` 仍只把该机制接到技能（`AssetKind.SKILL`），知识侧的应用用例与对外暴露是节点二的工作。

**结论**：本机数据可用、结构完整、已含真实技能与日程记录。**这正是任务书要求保护、不能被任何方案默认迁移或覆盖的资产**；本次节点二实现使用独立的合成库，不读写该库。

### 7.4 成本对比

| 维度 | 采用 Memos | 复用现有底座 |
| --- | --- | --- |
| 修订历史 | **要从零自建**（Memos 不做） | 存储／仓储已具备（知识侧应用用例待接） |
| 待审／正式隔离 | **要从零自建**（标签约定 + 应用层强制） | 存储／仓储已具备（`published_state` + `is_current` 唯一索引，且有知识类型测试） |
| 审计 | **要从零自建** | 已具备（单调序号 + 键集分页历史） |
| 来源与版本追溯 | **要从零自建**（无字段） | 存储已具备（`source` 多版本 + `content_fingerprint`）；**对外暴露待新建** |
| 原文保真与定位 | 需适配（正文在 DB，导出另存） | 已具备（内容寻址 + `source_text` 定位） |
| 一致性备份 | **要从零自建**（实测 `.db` 复制丢全量） | 已具备（在线备份 API + 计数/指纹核对） |
| 幂等与重试 | **要从零自建** | 已具备（`idempotency_record`） |
| 权限门 | 需适配（PAT + 实例模式） | 已具备（`WriteContext` / `Capability`，含 `REVIEW`） |
| 迁移框架 | 依赖上游（且**不可降级**） | 已具备（`schema_migrations` + 校验和） |
| 双 Agent 入口 | MCP 现成（但 36 工具不可裁剪） | **需新建**（无 HTTP／MCP） |
| 知识侧审核／发布用例 | 需自建 | **需新建**（机制已有，用例未接） |
| 简介层 | 需自建（`snippet` 对中文长文失效） | **需新建** |
| 管理界面 | 现成且成熟 | 有桌面卡片，但非知识管理界面 |
| 检索 | 中文字面子串可用，无 FTS／索引 | 已有 LIKE 查询，规模同样受限 |
| 迁移成本 | 需迁移 + 双写防护 | 无迁移 |
| 新增依赖 | Go 二进制 + MCP 配置 | **零新增运行依赖**（Python 标准库；`dependencies = []`）——前提是入口用 CLI／标准库，**若改用 MCP SDK 则不成立**，见下 |

**关键不对称**：采用 Memos 省下的是“管理界面 + MCP 入口”；付出的是把**修订历史、待审隔离、审计、来源版本、一致性备份、幂等**六项重新实现一遍——而这六项在现有底座的**存储／仓储层已经存在并有测试**（其中知识侧的应用用例与对外暴露同样要新建）。两条路都需要新建“索引查询接口、简介层、入口服务、停用／删除语义”，这部分**不构成选择 Memos 的理由**。

**两处推论更正（按任务书）**：

1. ~~“没有 MCP 就不能让双 Agent 共用”~~ —— **该推论不成立**。MCP 只是众多可选传输之一；两个 Agent 都能调用**同一个 CLI**就可以共用同一知识库，并且共享的是同一份实现与同一套状态过滤，符合任务书“两边访问同一库、遵循同一状态与预算”。因此“双 Agent 接入”这一行在“复用现有底座”列不应记为需新建一整套服务——**只需新建一个双方都能调用的统一入口；本轮已裁定该入口为 CLI＋结构化 JSON 输出**。
2. ~~“引入 MCP SDK 仍属零新增依赖”~~ —— **该推论不成立**。`dependencies = []` 说的是当前项目没有第三方运行依赖；一旦引入 MCP SDK（如 Python 的 `mcp` 包），就会新增第三方依赖并需要相应锁定与构建约束。CLI 路线才真正保持零新增依赖。


---

## 八、拟改动范围与建议

### 8.1 当时的明确建议（已被用户裁定采纳）

**不建议采用 Memos 作为唯一事实源；不建议“薄适配”。**

- “直接采用”不成立：节点二核心要求（索引优先、简介、修订维护、来源可追溯、双 Agent 一致状态）中，**Memos 原生只满足“索引优先”的一半**（列表可查但带全文，裁剪只能客户端做）。
- “薄适配”不成立：把修订／待审／来源／标签约定补齐，工作量与“再造一套底座”同量级，且**建在一套不理解这些语义的存储之上，可靠性低于现有底座**。
- “局部重构”是可行方向，但**重构对象应当是 Experience Core 自己的接口层，而不是 Memos**。

**裁定结果**：用户采纳上述判断，批准“复用现有底座＋统一 CLI＋结构化输出”。

### 8.2 当时比较的三个候选（保留为历史记录，不再待裁定）

**用户已裁定：复用现有底座，首个共享入口采用统一 CLI＋结构化 JSON 输出，不采用 Memos。** 下表是当时用于比较的材料，保留可见以说明结论从何而来；其中的推荐与“待用户裁定”措辞不再生效。Memos 的原生界面编辑试验因此**无需补做**（任务书 §节点一）。

| 方案 | 内容 | 优点 | 成本／风险 |
| --- | --- | --- | --- |
| **方案一（当时推荐，即已裁定路线）**：现有底座 + 共享索引模块 + 统一入口 | 复用 `CatalogService` 已有形态，补 personal／general 分区、简介层、分页与“默认 5 条”预算；对外由**统一 CLI** 暴露索引／正文／提交／裁定／停用等动作，DSH 与 Codex 共用 | 零新增运行依赖（标准库）；修订／审核／审计／来源／备份全部沿用已验证实现；不迁移本机数据 | 需要自己写索引与知识应用层；无现成知识管理界面 |
| **方案二：Memos 作正文源 + 现有底座作索引/版本层** | Memos 存正文（导出格式保真），索引、修订、状态仍在 Experience Core；适配器负责同步 | 可复用 Memos 界面 | **双写／单写一致性风险最高**；任务书明确要求“不双写同一正文”，此方案直接冲突。另外技能正文与备忘正文目前共用 `source` 表（靠 `origin_uri LIKE 'skill:%'` 区分），拆库时这条耦合要一并拆开 |
| **方案三：暂不引入外部成品，仅补最小索引能力** | 只做分区 + 简介 + 索引查询 + 分页，先让 DSH/Codex 能查，暂不做对外入口 | 范围最小、最快可用 | 不解决双 Agent 接入；后续仍需入口层 |

**如果当时保留 Memos**，按证据唯一站得住的形态是方案二的变体：Memos 仅作“原文与原文导出的载体”，明确声明它不承担修订、审核、来源版本与状态。该变体未获采用，其未决风险（原生界面编辑绕过约定）**已无需验证**。

### 8.3 节点二需要新建的东西（按已裁定路线）

1. 一个**共享知识模块**（Module），承担分区、简介、索引字段、状态过滤与体积预算规则。
2. 一个**双方可调用的统一入口**：**CLI＋结构化 JSON 输出**，DSH 与 Codex 调用同一实现、访问同一库。本轮**不新增 MCP／HTTP 服务或代理链**；若 CLI 遇到实际接入阻塞，提交证据后集中讨论替代入口。

   两侧的 MCP 能力事实（保留供将来需要时参考，**本轮不使用**）：
   - **DSH 侧**：`@deepseek-ai/dsh-mcp-client` 已随 DSH 安装，支持 `transport: streamable-http` + `url` + `headers`，工具名形如 `mcp__<serverName>__<rawName>`。但它**尚未接线**：既不在任何 profile 的 `bundles` 列表里，`cordis.patch.yml`（web／headless）与四个 preset 的 `agent.cordis.yml` 中**都没有 mcp 行**。接入需手工 `insert` 一条 loader 条目；该插件 `inject: ["tools"]`，作为 agent-preset 行必须放进带 `isolate` realm 的 group（`agent.cordis.yml` 头部注释）【代码核实】。
   - **Codex 侧**：`config.toml` 已有 stdio 型 `[mcp_servers.node_repl]`；另有来自插件 `.mcp.json` 的若干条，并有 HTTP 型样例 `plugins\cache\openai-curated\github\1dc19589\.mcp.json`。可用字段：`url`、`bearer_token_env_var`、`http_headers`、`env_http_headers`、`startup_timeout_sec`、`tool_timeout_sec`、`enabled`、`required`。**字面 `bearer_token` 会被拒绝**，`Authorization` 只能经环境变量注入；**DSH 侧可直接写 `headers`**。两侧字段名来自二进制字符串与实际配置文件，**未做真实连接回执测试**。
   - **这些配置事实不构成“已接通”证据**；任务书也明确“未验证的客户端配置不当作接通证据”。

3. personal／general 分区与简介层的落点（现有 `asset.kind` 只有 `knowledge`／`skill`，需要扩展）。同时补上**知识侧的应用用例**：待审／发布机制在存储层通用且已有知识类型测试，但 `src/application` 目前只接到技能，`branch` 的 propose／approve／reject 也只有仓储没有用例。
4. 需要新建的还有：**有界索引查询接口**（确保正文不进模型）、**来源与修订对 Agent 的可读暴露**、**停用语义**（现有底座无 soft-delete 列）、以及**知识正文检索**（现有只有 `LIKE` + `LIMIT 100`）。
5. 规范差异（两份全局 `AGENTS.md` 的共用规则 + 一份按需读取的调用说明）——**提交草案，待用户审核后应用**；本轮批准不含直接应用。

### 8.4 节点一实际改动

- **仅新增／更新一份研究记录**：`docs/research/MEMOS_LEARNING_NOTES.md`（本文件）。
- **未修改**：全局 `AGENTS.md`（`<USER_HOME>/.dsh\AGENTS.md` 与 `<USER_HOME>/.codex\AGENTS.md` 均未触碰）、任何源码、任何配置、`docs/TASK_PLAN.md`。
- **未导入**：无真实知识迁移，无私人聊天导入，无模型调用。
- 工作树 Git 状态：HEAD 仍是 `43ac81613a64b37571b06c0460cb7d35d3d26030`（`codex/indexed-knowledge`）；研究／规划文件为未跟踪状态，**均已保留**。本工作树**不能整树合入 main**（含已验收未合并的日程代码，任务书 §工作位置）。
- 进度记录：`docs/TASK_PLAN.md` 第 7 行引用的 `logs/dsh-memos-learning-20260921/`（`final.stdout.log` 为 0 字节、`runtime.stderr.log` 5,753 字节）是**早期一次性运行的历史记录**，不代表这次学习成果；worktree 内 `data/memos-learning-20260921/` 为空目录。本次实验物证在 §2 给出的会话临时路径下，**未入库、不清理**（按任务书“不清理实验资料”）。

### 8.5 路线裁定结果（2026-09-21）

用户批准节点二：**复用现有底座，以统一 CLI＋结构化输出完成个人记忆／通用知识分区、简介、索引和读写维护闭环；不采用 Memos。** Memos 不进入正式数据链路，也不作为正文副本接入。本学习报告的职责到此为止——它证明的是“为什么走这条路”，实现与验证见节点二交付物。

---

## 九、待用户审核的问题（节点一）

以下问题**已随路线裁定关闭**，保留以便追溯裁定依据：

1. ~~是否接受“不采用 Memos 作唯一事实源”~~ —— **已裁定：不采用**。
2. personal／general 分区的落点与简介层形态 —— **转入节点二设计**（已裁定用显式分区字段，简介由正式 personal 条目有界聚合）。
3. ~~是否需要补做 Memos 原生界面编辑验证~~ —— **已无需验证**。
4. 入口形态 —— **已裁定：统一 CLI＋结构化 JSON 输出**；MCP／HTTP 不在本轮范围。
5. ~~实验残留是否清理~~ —— **按任务书不清理**。

节点二实施中遇到的问题在其交付物中集中交接，不在此重复提问。

---

## 附录 A：复现要点

**实验根目录**：`<USER_HOME>\AppData\Local\Temp\dsh-Qz9qBL\memos-node1\`（§2 已列脚本与结果文件）。

```powershell
# 1. 下载（本机 curl/schannel 不通，用 Node fetch 走 http_proxy）
#    https://github.com/usememos/memos/releases/download/v0.31.0/memos_0.31.0_windows_amd64.zip
#    SHA-256 = 648974A02D4FFE1E038FCDD81562E8EF64C7C38BCEE920F5E7750DD07A8D7723

# 2. 启动（独立目录、回环、隐藏窗口）
memos.exe --addr 127.0.0.1 --port 18321 --data <临时目录> --driver sqlite --log-level info

# 3. 空库初始化：POST /api/v1/users  {"username":..., "password":...}  → 首位用户自动 ADMIN
#    登录：POST /api/v1/auth/signin  {"passwordCredentials":{"username":...,"password":...}}
#    建 PAT：POST /api/v1/{username}/personalAccessTokens  {"description":...,"expiresInDays":1}
#    之后所有请求带 Authorization: Bearer <token>

# 4. 更新必须带 updateMask（query），否则 400
#    PATCH /api/v1/memos/{uid}?updateMask=content   body {"content": "..."}
#    PATCH /api/v1/memos/{uid}?updateMask=state     body {"state":"ARCHIVED"}

# 5. 过滤示例（用 "x" in tags，不要用 tag == "x"）
#    GET /api/v1/memos?filter=<urlencoded CEL>&pageSize=5
#    分区：  "knowledge/personal" in tags
#    正式：  "knowledge/personal" in tags && !("state/pending" in tags)

# 6. §4.1 体积重测（把传输成本与模型消耗分开记账）
node measure41.mjs <实验根目录> 18321

# 7. 备份：用 SQLite 在线备份 API（只复制 memos_prod.db 在本次样本中会丢数据）
python online-backup.py <数据目录> <备份目标目录>
```

## 附录 B：证据清单

**源码（全部 @v0.31.0，经 raw.githubusercontent.com 读取）** —— 存储与数据模型（子代理 A）：`store/migration/sqlite/LATEST.sql`、`store/migration/sqlite/0.24/00__memo.sql`、`store/db/sqlite/sqlite.go`、`store/db/sqlite/memo.go`、`store/db/sqlite/memo_attachment.go`、`store/db/sqlite/memo_access.go`、`store/db/sqlite/functions.go`、`store/migrator.go`、`store/common.go`、`filter/schema.go`、`filter/render.go`、`filter/README.md`、`core/memopayload/runner.go`、`core/access/memo.go`、`markdown/markdown.go`、`cmd/memos/main.go`、`internal/profile/profile.go`、`proto/store/memo.proto`、`server/api/v1/user_service_memo_export.go`、`server/api/v1/user_service_memo_import.go`、`docs/design/memos-export-format.md`。

**源码（API／MCP）** ——（子代理 B）：`proto/api/v1/memo_service.proto`、`proto/api/v1/auth_service.proto`、`proto/api/v1/user_service.proto`、`proto/api/v1/common.proto`、`server/api/v1/common.go`、`server/api/v1/memo_service.go`、`server/api/v1/memo_service_converter.go`、`server/api/v1/memo_create_helpers.go`、`server/api/v1/user_service.go`、`server/api/v1/v1.go`、`server/mcp/service.go`、`server/mcp/catalog.go`、`server/mcp/adapter.go`、`server/mcp/origin.go`、`server/auth/extract.go`、`server/cors.go`。

**本机实测**：数据目录布局、列表字节占比、中文与标签过滤、分页、更新／归档／删除、标签解析、标题与摘要提取、导出结构与往返导入、MCP 36 工具与鉴权、WAL 备份七组对照、SQLite 在线备份、`updateTime` 行为。

**现有底座**：`src/experience_core/adapters/sqlite/schema.py`、`adapters/sqlite/catalog.py`、`adapters/sqlite/repository.py`、`application/catalog.py`、`application/backup.py`、`application/writes.py`、`domain/storage.py`、`domain/versioning.py`、`domain/screening.py`、`cli.py`；对照检查 `tests/test_write_loop.py`、`tests/test_storage_sqlite.py`、`tests/test_backup_restore.py`（确认 `AssetKind.KNOWLEDGE` 仅被测试使用）；实库只读核对见 §7.3。

**双 Agent 接入**：`<USER_HOME>/.dsh\profiles\web\cordis.patch.yml`、`profiles\web\package.json`（bundles 列表无 mcp-client）、`.agent-presets\<agent-preset>\agent.cordis.yml`、`@deepseek-ai/dsh-mcp-client` 的 `lib/types/index.d.ts` 与 README；`<USER_HOME>/.codex\config.toml`、`plugins\cache\openai-curated\github\1dc19589\.mcp.json`（HTTP 型 MCP 样例）、`codex.exe` 二进制键。

---

**节点一结束；路线已裁定为“复用现有底座＋统一 CLI＋结构化输出、不采用 Memos”。** 本记录未修改全局 AGENTS，未改动现有日程程序，未导入真实资料。节点二的实现、验证记录、调用说明与规范差异草案见对应交付物。
