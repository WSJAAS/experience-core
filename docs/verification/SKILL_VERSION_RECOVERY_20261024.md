# 九份技能版本恢复与防回退核验

2026-10-24。范围：按用户本次明确要求，恢复九份技能，核对本机安装包、共享库正式修订及发现索引，并阻止旧候选覆盖之后发布的修复版。

## 交付与来源

- 基础提交：`0b22f11ef12e8548b42a402c0ab3f2a65739d2c8`。
- 代码候选：`8f1d7323ef9b7839eff3e25fdfd687ed8cff0649`；main 合并及固定入口代码部署：`f73db33d297ad7011937fced44285b5fb3ff37e8`。
- 固定入口仍为 `<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe`；数据根仍为 `<EXPERIENCE_CORE_HOME>\data\knowledge`。
- schema 16、CLI 契约 2，无迁移、无新增运行依赖。
- 证据目录：`<EXPERIENCE_CORE_HOME>\imports\skill-recovery-20261024`。其中 `manifest.json`、`execution.jsonl`、`recovery-receipt.json`、`index-search-receipt.json` 分别记录包清单、逐次 CLI 回执、恢复结果与实际索引检索。
- 原安装包以 2026-09-26 修复清单和 2026-09-27 上线回执为依据；九份正文与当时批准修订相同，40 个文件逐字节指纹一致，本轮未改写安装文件。

## 原问题与修复

九份历史修复在 2026-09-27 发布后，原始 r1 于 2026-10-14 再次获批，成为新的正式修订。旧实现只在审核时读取最新修订作为写入竞争条件，没有检查候选提交时的正式基础。

写协调器现在为 Skill 保存 `formal_base_revision`，批准时在同一写事务核对当前正式修订。基础改变时返回 `REVISION_CONFLICT`，修订、current、裁定、审计与幂等结果均不改变。未登记正式基础的历史候选，仅可在尚无正式版时首次发布；不回填旧候选的基础。较新待审候选本身不使同基础的较早候选失效。

`skill submit` 只持有 READ／WRITE，读取 UTF-8 文件并提交待审候选；批准仍走用户授权的 `skill review`。重复原审核请求只复用原回执，不切回旧 current。CLI 与桌面发布继续共用裁定用例。

## 数据恢复结果

以下均已按确切修订读回，正文与本机文件相同、正式标记为 current。方法的验证标记保持 unverified，文件一致性检查不等同于本轮执行这些技能的业务操作。

| 技能 | 历史修复正式版 | 回退版 | 本次正式版 | 索引正式修订 |
| --- | --- | --- | --- | --- |
| code-review | r3 | r4 | r6 | r3 |
| git-guardrails-claude-code | r4 | r5 | r7 | r3 |
| implement | r3 | r4 | r6 | r3 |
| resolving-merge-conflicts | r3 | r4 | r6 | r3 |
| rime-adaptive-ime | r3 | r4 | r6 | r3 |
| scaffold-exercises | r3 | r4 | r6 | r3 |
| setup-pre-commit | r3 | r4 | r6 | r3 |
| setup-ts-deep-modules | r3 | r4 | r6 | r3 |
| wizard | r3 | r4 | r6 | r3 |

索引正文新增当前修订、安装路径、内容快照和包清单，完整保留初次导入记录并标为历史；标题／摘要／标签与正文同修订发布。实际分页检索返回九条 r3 索引，均为 current；技能待审队列为 0。旧修订与裁定历史全部保留。

## 检查

- **passed，原问题复现**：修复前运行两个服务回归和一个真实 CLI 回归，均失败；CLI 实际把旧 r1 发布成 r4，未返回预期的版本冲突。
- **passed，静态检查**：Ruff format、Ruff lint、mypy 均通过，覆盖统一入口中的 110 个文件。
- **passed，完整回归**：982 项，981 通过、1 项因独立环境未安装项目元数据而跳过；独立虚拟环境使用锁定开发／构建依赖，测试以 `PYTHONPATH=src` 加载本工作树。日志为证据目录的 `full-check.log`。
- **passed，部署补验**：在已安装的固定入口环境补跑元数据一致性检查及服务／真实 CLI 防回退回归，3 项均通过，补齐上述环境跳过项。
- **passed，恢复检查**：9 份 Skill 正式正文、9 份索引正文与检索元数据读回一致；40 个安装包文件与快照、历史上线包一致。
- **passed，版本与故障语义**：回归覆盖过时候选拒绝、同基础候选、重新提交、审核重试不回退，以及原有并发裁定、审计故障回滚和权限边界。
- **not_run，范围外**：全量私人记忆冒烟、真实 Rime 部署、Git hook 安装、其他项目 pre-commit 均未运行。

复现／全检命令（在独立工作树）：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
& .\.venv\Scripts\python.exe -m unittest tests.test_skill_review.SkillReviewTest.test_old_candidate_cannot_replace_published_repair tests.test_skill_review.SkillReviewTest.test_candidates_keep_their_formal_base_until_review tests.test_skill_cli_subprocess.SkillCliSubprocessTest.test_cli_blocks_old_candidate_after_repair_is_published -v
pwsh -NoProfile -File scripts/check.ps1
```

## 备份与现场保留

正式库写入前备份：`<EXPERIENCE_CORE_HOME>\backups\knowledge\before-skill-recovery-20261024`，schema 16，472 个资产、809 个修订、611 个原文文件。完整备份回执在证据目录；九份原正式内容与索引另存于 `before/`。

根目录原有未提交改动保留。合并中仅临时保存相交文件并恢复，保存引用记录于证据目录；未将这些现场改动纳入候选或测试结论。源码已合并并在原 CLI 入口生效，代码部署后补充本记录及调用文档不改变源码。

