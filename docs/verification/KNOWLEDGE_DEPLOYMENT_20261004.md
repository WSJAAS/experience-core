# 共享记忆：连接修复与本机部署核验

2026-10-04（Asia/Singapore）。本记录只覆盖三项共享记忆功能的本机部署及本次连接修复。用户明确要求“修复问题”“完成修复后完成部署”，并单独授权恢复下列三个运行文件的完整性标记。Android、云同步、模型接入、完整 A1／原 S1 和既有待审裁定不在本次交付内。

## 1. 固定候选与修复结果

- 已集成的三项功能：main `a7da9e853557e522491ae55546fc7f727f8e857e`；功能代码候选 `a1e64c9`，历史证据见[集成核验](KNOWLEDGE_EVOLUTION_20261004.md)。
- 本次连接修复代码：`9587d4a2324d9f6b82c805404f4eee06b88e53aa`。开发、测试使用 `codex/knowledge-reliable-update` 独立工作树；子代理按用户要求使用 `gpt-6.1-sol / max`。
- 原共用源码从 `f370fc1` 快进到该候选；已跟踪文件无现场修改，两份未跟踪文档保留。依赖、锁文件和 Python 版本约束无变化。
- `sqlite3.connect` 失败现统一转为项目存储错误；连接建立与配置阶段分别报告，保留 SQLite 错误名称、数值及原始原因。`STORAGE_FAILED`／退出码 3 不变，不再把所有 WAL 打开或锁竞争故障误称为坏数据库。
- 配置失败仍关闭连接；真实坏文件不会被清空或重新初始化。

## 2. 正式环境根因与操作范围

原命令为：

```powershell
$knowledgeCli = '<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe'
$knowledgeData = '<EXPERIENCE_CORE_HOME>\data\knowledge'
& $knowledgeCli knowledge profile --data-dir $knowledgeData --json
```

原退出码 3，误报 `database file is not a usable SQLite database`。一次性诊断捕获 `PRAGMA journal_mode=WAL` 的真实错误 `SQLITE_CANTOPEN (14): unable to open database file`。文件头为 SQLite、schema 12；正式文件和目录的当前用户 ACL 为完整控制，单次 Win32 写入探测仍返回 5（拒绝访问）。PowerShell 在同目录的探测成功，探测文件已移除。

进一步核对发现：旧运行链三个可执行文件继承 `Low Mandatory Level`，Python 实际令牌为 `S-1-16-4096`。这与普通用户目录的中完整性写入要求不匹配；运行低完整性可执行文件会降低新进程完整性级别，见 [Microsoft 的完整性控制说明](https://learn.microsoft.com/en-us/windows/win32/secauthz/mandatory-integrity-control)。

用户明确批准后，仅将以下文件恢复为 `Medium`：

1. `<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\experience-core.exe`
2. `<REPO_ROOT>\.worktrees\indexed-knowledge\.venv\Scripts\python.exe`
3. `<REPO_ROOT>\.worktrees\indexed-knowledge\.uv-python\cpython-3.12.14-windows-x86_64-none\python.exe`

事先保存三个文件的安全描述。第一次直接设置被系统拒绝；根据 Windows 对标签操作的 [WRITE_OWNER 要求](https://learn.microsoft.com/en-us/windows/win32/secauthz/security-information)，仅对这三个文件临时授予该权限，写入标签后在 `finally` 恢复原 DACL，逐一比对一致。未更改正式数据目录 ACL、所有者或全局沙箱配置。原 Python 随后实测为 `S-1-16-8192`，存储检查成功。

文件访问恢复后，`profile` 进一步报告 `no such table: source_state`；这是 schema 12 与旧入口已含新版查询之间的版本差异，按后述备份、恢复、试升级顺序处理。

## 3. 回归与实际部署

两个回归均先红后绿：

```powershell
& .\.venv\Scripts\python.exe -m unittest tests.test_sqlite_connection_failures.SqliteConnectionFailureTest.test_unopenable_wal_file_reports_configuration_failure_and_preserves_database -v
& .\.venv\Scripts\python.exe -m unittest tests.test_sqlite_connection_failures.SqliteConnectionFailureTest.test_directory_database_path_reports_open_failure_with_sqlite_cause -v
```

第一条用独立合成 WAL 库的 `-wal` 目录复现配置阶段 `SQLITE_CANTOPEN_ISDIR`，旧实现因误报失败；第二条将数据库路径设为目录，旧实现漏出裸 `OperationalError`。修复后均通过，另覆盖真实 `SQLITE_BUSY`、`SQLITE_NOTADB`、实际 CLI 错误 JSON／退出码和解除故障后的读回。Windows 下保留异常引用后仍可移动数据库，核对失败连接已关闭。

- 定向兼容回归：32 项通过。
- `pwsh -NoProfile -File scripts/check.ps1`：**976 项测试通过，342.012 秒**；Ruff 格式、lint 和 mypy 全部通过，覆盖 110 个 Python 文件。
- 父代理核对两文件差异、原故障与分类结果；本轮没有扩大到未变化功能的反复独立审查。

正式数据操作均使用原固定 CLI。先断言现有数据库存在且非空，再执行升级；没有创建空正式库，也没有用普通文件复制代替 SQLite 一致性备份。

| 步骤 | 实际结果 |
| --- | --- |
| `store backup`，升级前备份 | schema 12；169 个资产、234 个修订、214 份来源原文 |
| `store restore`，恢复到独立新目录 | 计数、内容指纹、原文内容地址及引用核对通过 |
| 在恢复库执行 `store init` | 应用 4 个迁移，schema 12 → 16 |
| 恢复库 `store status`、`knowledge profile` | 引用可解析；契约 2、9 条 personal 简介、5581 字节、未截断 |
| 在原正式库执行 `store init` | 应用同样 4 个迁移，schema 12 → 16 |
| 原正式库读回 | `profile`、项目索引、选定项目记录 r1 正文、来源、引用、检索及 Skill 待审分页退出码均为 0 |
| 升级后再次 `store backup` | schema 16；迁移前 29 张表的计数和原文数共 30 个字段全部一致 |

上表是升级完成、写入本轮选定项目资料与任务收尾记忆之前的基线。源版本仍为 214，审计 489，幂等记录 469；没有因升级改变既有裁定或新增知识修订。

## 4. 使用与证据边界

正式入口和数据根保持不变。知识与 Skill 的当前成功响应都返回契约 2；已更新两份调用手册。Codex 本轮实际调用已完成，DSH 本轮未独立复验，历史 DSH 验收不改写成新构建的回执。

旧修订没有的来源角色、精确引用、验证依据及事件提及时间保持未知。实际选择的旧项目记录 `ec-project-plan-update-20261003:r1` 可从索引发现并完整读取；其缺少精确引用和明确的正文存档角色，增强检索返回 `unknown/no_match`，不伪造摘录依据。语义模式未配置真实提供方时明确返回 `semantic_not_configured`，不发生模型调用，用量未知保持 `null`。

用户已确认的正式摘要问题为“本项目当前决定与未决问题”，输入范围为主项目书、当前任务计划及本记录三个文件的明确快照，角色分别为 `project_book`、`task_plan`、`verification`。不扫描其他目录或私人历史，不开启后台刷新；原文登记、配置、刷新、逐项引用核对及幂等读回的实际结果保存在部署日志的 `project-summary-result.json`。这份派生摘要仍携带来源修订、发布与未验证标记，不是对文档中全部产品目标的验收证明。

## 5. 备份、日志与恢复

| 对象 | 固定位置 |
| --- | --- |
| 升级前一致性恢复点 | `<EXPERIENCE_CORE_HOME>\backups\knowledge\before-evolution-20261004` |
| 恢复与试升级目录 | `<EXPERIENCE_CORE_HOME>\backups\knowledge\restore-check-evolution-20261004` |
| 升级后恢复点 | `<EXPERIENCE_CORE_HOME>\backups\knowledge\after-evolution-20261004` |
| 脱敏操作日志及安全描述快照 | `<EXPERIENCE_CORE_HOME>\logs\knowledge-deployment-20261004` |
| 完整回归输出 | 同一日志目录的 `full-check.log` |

回退先核对升级后新增记录，并通过 `store backup` 保存当前状态；只将备份恢复到独立新目录，验证后明确切换，不原地覆盖正式数据。升级前备份不包含之后的摘要资料或任务收尾记忆，不能直接指回旧库而丢掉增量。解释器重新生成后若标签再次变化，先诊断并按全局规则处理，不自动修改权限。

全量私人记忆冒烟、历史 mneme 迁移、远程模型、部署服务、实际待审裁定均未执行。
