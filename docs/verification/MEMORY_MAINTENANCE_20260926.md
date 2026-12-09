# 共享记忆自检维护与技能裁定验收

日期：2026-09-26。授权范围：用户要求“自检维护然后推进”，并允许并发；沿用共享知识库路线。本轮完成上次验收遗留维护，并推进第 2 项技能裁定 CLI。mneme 筛选迁移和条件式配置收尾仍未实施。

## 代码与检查

- 基础：`codex/indexed-knowledge` 的 `0739ccd`；隔离工作树 `<USER_HOME>/.codex\worktrees\memory-maintenance\人机核心`，分支 `codex/memory-maintenance`。
- 固定代码候选：`bf9f897ae45914defdcfbd9f96ae4a2f0ac7304b`。共用入口原有未提交 `list_pending_skills` 草稿已接续为完整分页实现；既有文档改动保留。
- 新增 `skill list-pending/read-body/review/history`；桌面原有 `publish_skill` 接口复用同一裁定事务，不新增管理页。完整契约见 [SKILL_CLI_CONTRACT.md](../SKILL_CLI_CONTRACT.md)。
- 复用 schema 12、已有裁定表、写协调器、审计与备份；没有新增运行依赖或数据迁移。
- 隔离 `.venv` 按 `scripts/setup-env.ps1` 创建。固定候选执行 `scripts/check.ps1`：Ruff 格式、lint、mypy 全通过；**820 项 unittest 通过，158.582 秒**。最终日志：`<EXPERIENCE_CORE_HOME>\logs\memory-maintenance-final-check-20260926.log`。
- 新增 19 项测试：服务层 13 项，真实 CLI 子进程 6 项。覆盖全部候选分页、完整 JSON 8 KiB 预算、确切正文确认、较早候选批准、来源／范围／验证标记复制、批准与驳回、幂等重试、历史依据、权限和错误映射、回滚与并发。

独立复核发现相反裁定的幂等检查在事务外。同键并发裁定不同候选时，两个场景均复现为两个 `applied`。修复后批准与驳回共用 `asset.review` 键，在现有写事务内判定，第二次异载荷请求冲突；新键仅允许带裁定载荷并具备 REVIEW 的审核发布。原知识与普通发布调用兼容，新增回归已纳入上述 820 项。

## 共用入口读回

通过固定入口 `<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe`，显式指定正式根 `<EXPERIENCE_CORE_HOME>\data\knowledge`：

| 核验 | 实测结果 |
| --- | --- |
| `skill list-pending --limit 20` 完整续查 | 3 页：20、20、1；41 个资产、41 个候选，无重复 |
| 每页完整 JSON 文本字节（不含换行） | 7667、7715、504；与 `bytes_used` 一致，均不超过 8192 |
| 正式 Skill 正文加载／裁定写入 | 0／0；41 份仍为待审 |
| 原 `knowledge profile` | 成功 |

结构化回执：`<EXPERIENCE_CORE_HOME>\logs\skill-cli-readback-20260926.json`。此次正式库读回由 Codex 执行；不冒称 DSH 已独立运行新增命令。

已把候选的 7 个源码／测试文件接入现有源码工作树，并逐文件确认与候选一致。切换前校验现场文件仍与备份一致；首次文件替换包装因 PowerShell 将空备份路径传为空串而失败，尚未替换任何源码，随后改用原生 `Move-Item -LiteralPath` 完成切换并复核。该问题未涉及数据库操作。

原工作树的其他未提交文件均保留。代码已在隔离分支提交；现有共用工作树以未提交增量启用，**没有合入 main 或推送**。全套检查属于固定候选，接入后做同文件比对与上述真实入口读回，没有冒称第二次全套重跑。

## 记录维护与待审更正

- `logs/dsh-closeout-accession-20260924.md` 追加更正口径：原“8 personal、12 general”并非总量；关键词查询不查资产 ID。2026-09-24 的 7 页／70 个知识资产仅是当日历史快照，不能当作今日数量。
- 合成读回提示的四处日期路径由 `20260925` 改为实际的 `20260924`；确认合成数据库仍在。没有重新生成或扩大合成资料范围。
- `LOCAL_USE.md` 等调用文档标明当前状态，并保留历史记录。
- 通过正式知识 CLI 提交 `dsh-closeout-accession-20260924:r2`：`pending_review/unverified`，回执为 applied、requires_review=true。读回正文一致，默认索引仍返回正式 r1。没有代用户裁定；先前导入更正候选也保持原状。
- 任务收尾按关键词查重后，新增 `skill-cli-maintenance-20260926:r1`，忠实记录本轮代码、测试与接入结果，`published/unverified`；来源正文逐字读回一致，不新增个人偏好或完整技能。

## 备份与后续范围

维护前一致性数据备份：`<EXPERIENCE_CORE_HOME>\backups\knowledge\before-memory-maintenance-20260926`；schema 12，115 资产、117 修订、74 个知识资产、41 份技能元信息，属于 2026-09-26 提交更正前的快照。

文件原件保存在 `<EXPERIENCE_CORE_HOME>\backups\integration\20260926-memory-maintenance`；源码及现场文档在 `source-before`，共用手册在 `shared-docs-before-skill-cli`。回退源码应先核对后续修改再恢复对应文件；没有 schema 迁移，不应为了回退代码覆盖本轮之后的知识数据。

用户仍需决定具体 Skill 候选及知识更正的裁定。本轮没有读取或迁移 mneme 正文，没有重新启用 mneme，没有改 DSH 配置或清理临时文件。第 3 项先限定历史材料范围并查重，再安排筛选迁移与归档；第 4 项只处理后续能确认的真实配置问题。没有执行全量私人记忆冒烟、上传或模型调用。本地技能 CLI 通过不代表整套记忆治理、A1 或原 S1 全部完成。
