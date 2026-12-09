# 仓库整体与代码规范只读审查（2026-10-17）

只读审查 `main`（`0b22f11`）的工程与规范状态，并对首轮结论做独立交叉验证。首轮报告有误报与漏报，本文件是**修订后**的版本，以本文件为准。

- 范围：`src/`、`tests/`、`tools/`、`scripts/`、`docs/`、根级文档与仓库卫生。不含私人资料、不调用模型、不联网。
- 环境：`.worktrees/knowledge-topology/.venv`，Python 3.12.14、ruff 0.16.7、mypy 1.19.1（与 `uv.lock` 一致）。全部检查用 `--no-cache` / `--no-incremental`，未修改任何被审查文件。
- 复核方式：三条独立子代理线对抗式验证 + 主代理逐条复算；每条结论标【确认】/【修正】/【新增】。

## 1. 门槛实测

| 检查 | 范围 | 结果 |
| --- | --- | --- |
| `ruff check` | `src tests` + 6 个 typed tools | All checks passed |
| `ruff format --check` | 同上 | 110 files already formatted |
| `mypy`（strict） | 同上 | Success: no issues found in 110 source files |
| `unittest` | `tests/` | **976 tests OK**，约 246 s（复核方实测 252.8 s） |

工具层面干净。问题集中在规范文档与代码的脱节、分层校验只做了一半。

## 2. 阻断级

### 2.1 规范引用大面积失效：32 行（首轮报 13 行，含 3 处误报、漏 22 处）

根因明确：`2fce03b docs: streamline standards and acceptance scope` 一次改动 12 份文档（−810 行），把 `CODING_STANDARDS.md` 从 10 节压到 5 节、`PYTHON_STYLE.md` 从 9 节压到 5 节，并整节删除 `Handoff v0.3` 的「11. 架构与契约」，代码注释全部未跟进。

**A. 规范章节越界 18 行**（两文档均只有 1–5 节）：

| 位置 | 引用 |
| --- | --- |
| `application/config.py:4`、`:67` | CODING §9 |
| `domain/versioning.py:4` | CODING §8 |
| `domain/storage.py:115` | CODING §8 |
| `application/storage.py:37` | PYTHON_STYLE §6 |
| `tests/test_cli.py:46` | PYTHON_STYLE §7 |
| `tests/support/temp_dirs.py:7` | CODING §6 |
| `tests/test_application_config.py:5` | CODING §9 |
| `tests/test_backup_restore.py:3` | CODING §6 |
| `tests/test_domain_isolation.py:4` | CODING §10（同句 §2 有效） |
| `tests/test_domain_versioning.py:3` | CODING §8（同句 §2 有效） |
| `tests/test_project_scaffold.py:5` | CODING §9、§10 |
| `tests/test_storage_sqlite.py:3`、`:5` | CODING §6 |
| `tests/test_write_loop.py:3` | CODING §6 |
| `scripts/check.ps1:6`、`:14`、`:44` | CODING §10 |

**B. 引用已删除的 `Handoff §11.x` 共 14 行**（v0.2 与 v0.3 现均无 11.x；v0.3 全篇无「11.」标题）：

`validation.py:21`、`application/writes.py:4`、`:307`、`domain/backup.py:4`、`:23`、`domain/storage.py:148`、`adapters/files/source_reader.py:61`、`:134`、`adapters/sqlite/repository.py:62`、`:304`、`adapters/sqlite/schema.py:177`、`:182`、`tests/test_source_reader.py:229`、`tests/test_storage_sqlite.py:691`。

被删语义尚可在别处找到部分承接：`schema_version` 与 `revision` 独立、幂等、原文保留期 → 现 §7；陈述类型、Codex 产物名 → 现 §3。「最小对象补充」表与 `11.3` 接口语义清单**没有承接**，属语义丢失，不只是编号漂移。

**C. 首轮 3 处误报**（同句的「第 6 节」属 `EXTENSION_CONTRACTS.md`，非规范）：`errors.py:4`、`errors.py:138`、`exitcodes.py:7`，其规范部分实为 §5，有效。

**D. 另有内容归属错位 7 处**（章节号在范围内，但所述规则不在该节）：`text_store.py:8`、`:118`（§4 → 实际 §2:18）、`application/storage.py:96`、`adapters/sqlite/connection.py:127`、`cli.py:562`（§5 → 实际 §2:19）、`domain/storage.py:4`（§3 → 实际 §2:16/18）、`adapters/sqlite/catalog.py:139`（§1 无「不造第二套机制」原句）、`adapters/sqlite/rowvalues.py:8`（§3 → 近 §2:16）。

`docs/` 内另有 7 处同类（`S1_01_1_SCAFFOLD.md:15/36/89/142/147`、`S1_01_2_STORAGE.md:120`）。验证记录属历史材料，按只增不改处理，可不修。

### 2.2 `check.ps1` 声明与实现不一致【确认】

`check.ps1:44-45` 称 `tools/smoke_codex_memories.py`「只做 lint、不纳入严格类型检查」。实际 `$sourcePaths = @('src','tests')`，`$typedToolPaths` 含 6 个脚本但不含它，三条命令均只传这两组，故 **lint 与 format 都不执行**。实测该文件：

```
7:1    I001  unsorted-imports
110:86 UP017 datetime.UTC
158:42 UP017 datetime.UTC
```

`ruff format --check` 亦失败（1 file would be reformatted）；`mypy` 单文件 12 errors。全仓 ruff 调用点仅 `check.ps1:84-85`，无 CI/hook 兜底。

### 2.3 分层只校验单向，反向边无人管【确认，含首轮漏报】

`test_domain_isolation.py` 只断言 domain 不依赖实现层（AST + 新解释器离线探针，实现扎实）。但：

- **application → adapters：12 个模块、43 条模块级 import**（首轮报 44，含 1 条函数内局部，口径错）。未被导入的 4 个：`__init__.py`、`config.py`、`imports.py`、`desktop_backend.py`。43 条共导入 95 个名字，其中 13 个不是类（5 条 `compute_fingerprint` 实为 `validation` 的再导出，2 条是 `import schema` 模块导入）——「直接依赖具体类」方向成立，表述应改为「具体实现」。
- **adapters → application 反向边 1 处**：`adapters/deepseek.py:11` → `application.schedule.Extraction`。它是 `deepseek.py` 公共 API 的返回类型（`parse_response`/`extract`/`converse`），属真实类型契约耦合，不是可删的无用导入。之所以未炸，是因为两个 `__init__.py` 都是空壳，无聚合导入。
- **`test_domain_isolation.py:39` 的 `_IMPLEMENTATION_LAYERS` 定义后从未使用**（全文件仅 1 处）。看似护栏实则不存在——这是反向边能长期存活的原因之一。
- `pyproject.toml` 也无分层契约：无 import-linter，ruff 未选 TID/ICN。
- 全 `src` **0 处 `TYPE_CHECKING`**：运行时导入是整库风格，不止这 44 处。

`EXTENSION_CONTRACTS.md:19`「适配器由组装入口显式注入」在 application 层并不成立。要么补一条「adapters 不得 import application」的静态测试（先让 `deepseek.py:11` 变红再决定搬 `Extraction` 还是承认例外），要么在规范里明确 application 允许直连 adapters。两种现状并存不可接受。

## 3. 重要

### 3.1 接口参数爆炸与超长函数【确认】

| 位置 | 规模 |
| --- | --- |
| `application/writes.py:271` `publish_asset_revision` | 313 行 / **26 参数** |
| `application/writes.py:822` `_store_asset_revision` | 294 行 / 24 参数 |
| `application/writes.py:151` `WriteCoordinator` | 965 行 |
| `desktop.py:52` `SchedulerWindow` | 1296 行 / 58 方法 |
| `application/knowledge.py:307` `KnowledgeService` | 866 行 |

参数虽为 keyword-only，但 25 个关键字参数意味着调用方可组合出任意非法状态，不变量只能靠函数体内逐步校验兜住。这是发布内核，风险最集中。建议抽 `PublishRequest` 具名结构（正是规范 §3「跨层记录用 dataclass 等具名结构」的适用点）。

### 3.2 重复实现【修正：首轮「逐字相同」不准确】

| 重复 | 实况 |
| --- | --- |
| `utc_now` | `application/storage.py:33` 与 `application/writes.py:96`，**语句相同、docstring 不同**。首轮称「writes 那份无人调用」**错误**：`writes.py:638` 调用本模块那份，且 `tests/test_skill_review.py:108` 以 `mock.patch("...writes.utc_now", ...)` 按该路径打补丁，删掉会抛 `AttributeError` |
| `_path_argument` | `cli.py:83`、`cli_knowledge.py:381`、`cli_skill.py:25` 三份，去 docstring 后 AST 完全相同（`cli_skill.py` 那份无 docstring） |
| `_storage_paths` | `cli.py:226` 与 `cli_knowledge.py:392`，函数体逐字相同，`cli.py` 多一行 docstring |

对 `src` 全部顶层函数做「去 docstring 后 AST 相同」分组，只产出上述 3 组；类体重复 0 组；模块级同名同值常量重复 0 组。`exitcodes.py` 用「唯一定义处」论证退出码不能分散，同样理由适用于这三个辅助函数。

### 3.3 无消费者的公开接口 5 个【确认】

全仓（src/tests/tools/scripts/docs）除定义行零引用：

```
imports_service.py:987   batch_is_resumable
imports_service.py:992   scan_page_size
imports_service.py:997   parse_selection_roots
domain/identity.py:100   EntryIdentity
files/source_reader.py:177  is_supported_source
```

补充：`is_supported_source` 的死是连带的——私有助手 `_classify_suffix` 唯一调用者就是它。更值得记的是 docstring 与实际矛盾：`scan_page_size` 自称「供入口与文档引用同一数值」、`is_supported_source` 自称「供清点如实报告未知格式使用」，但调用方与 docs 都不存在——契约承诺未落地。

口径说明：另有 20 个公开名零跨模块引用（`SkillPendingPage`、`BackupManifest`、`RestoreReport`、`build_parser`、`display_time` 等），但它们在本文件内都有使用，属模块内类型/内部 API，不计死码。

### 3.4 函数体局部导入【确认】

- 有正当理由（避免强制加载）：`cli.py:236`（Tk）、`desktop.py:1351`、`desktop_windows.py:51`（winreg）、`:147`（winsound）。
- 无理由：`application/knowledge.py:813`（顶部已导入该模块其他符号）、`application/schedule.py:101`（`errors` 已在顶部导入）。PYTHON_STYLE §2「不以延迟导入掩盖循环依赖」不适用，因为这里没有循环。

### 3.5 承载硬约束的模块缺直接测试【确认】

`adapters/sqlite/rowvalues.py`（6 个公开函数）与 `application/knowledge_sources.py`（6 个）在测试中零符号引用。它们被 4–5 个上层模块使用，行为有间接覆盖，但「列缺失必须报错」「来源失效判定」这类不变量目前没有直接证伪用例；`missing expected column`、`is not TEXT` 两条错误文本在测试中 0 命中。

## 4. 次要

- **行长**：`src` 码点 >100 共 27 行，最长 202（`application/desktop_preferences.py:118` 单行 INSERT…ON CONFLICT）。`pyproject.toml` 的 `select` 无 E501，故 `line-length=100` 只约束 formatter。**实测 `ruff check --select E501 src tests` 报 36 条**（含 tests 4 条；E501 按显示宽度算，比码点口径多 8 条）。首轮只说了 27/28，漏了 E501 的实测口径。
- **docstring**：89 个公开顶层名无 docstring（27 个模块），集中在 `domain/retrieval.py`(13)、`domain/schedule.py`(10)、`domain/summary.py`(9)；`desktop_theme.py` 是唯一缺 `from __future__ import annotations` 的源文件。
- **仓库卫生**：`git status` 未跟踪 **13 条 = 9 个目录 + 4 个文件**（首轮误记为 8 目录）。目录合计 **614.6 MB / 25,292 文件**：`.memory4-audit2` 233.1、`搜索支持` 220.3（含 `_verify_tavily\.git` 的 28 个文件，首轮漏算）、`.memory4-audit` 157.8、`.mneme-migration` 1.7、`.tmp-memory` 1.6，其余 4 个 <20 KB。`git check-ignore` 对 13 条全部 exit=1（未匹配）。4 个未跟踪文件：`docs/research/HINDSIGHT_20261003.md`(20 KB)、`<local-review-script.ps1>`。
- **文档漂移**：README「当前状态」仍称 schema 12 / 800 项测试 / 未合入 main，实际 schema 16、976 项、TASK_PLAN 已记 merged + 本机部署；README 最后提交 `b572445`（2026-09-22），文件 mtime 2026-10-04 但内容未更新（易误判）。未漂移项：「尚未接入桌面卡片」仍准（9 个 `desktop*.py` 对 knowledge 零命中）。
- **坏链**：`docs/research/MEMOS_LEARNING_NOTES.md:5`（`../plans/INDEXED_KNOWLEDGE_DSH_HANDOFF.md`）与 `:9`（`INDEXED_KNOWLEDGE_PRODUCTS.md`）。docs + 根 md 共 57 文件扫描，仅此 2 条。`docs/TASK_PLAN.md:15/45/69` 含 `<REPO_ROOT>/...` 绝对路径链接，换机不可解析。
- **无 CI**：`DEVELOPMENT_WORKFLOW.md:32` 已如实说明本地流程，属流程风险而非代码问题；18 个工作树并存时回归全靠自觉。

## 5. 复核确认无问题的部分

- 0 处裸 `except`、0 处 `type: ignore`、0 处 `noqa`、0 处 `eval/exec`、0 处 `shell=True`、0 处 `os.system`；`src` 内无 `print` 泄漏到非入口模块；无硬编码盘符（仅文档与测试示例）。
- `12` 处 `except Exception` 均有明确注释说明为何必须兜住（回滚后重抛、UI 事件循环不吞主流程、清理失败不掩盖原始错误），符合「缩小 try 范围、保留原因」的要求。
- 数据库表与备份核对清单：schema 38 张表（含 `schema_migrations` 由迁移自身管理），`_COUNTED_TABLES` 36 张，差 1 张为刻意的元数据表；`test_backup_restore.py:810-841` 做了「实际表集 ⊆ 核对表」与「核对表无陈旧名」双向断言，把曾经漏表（v5 的 4 张导入表）的坑变成永久回归。
- `paths.py` 对 Windows 扩展长度路径 / junction / `C:foo` 的处理是按真实故障写的；`validation.py` 把 `compute_fingerprint` 放顶层以免 domain 反向依赖，理由写在 docstring 里。
- `exitcodes.py` 单点定义 + `cli.__all__` 原名转出，两个入口不会各有一套退出码。

## 6. 建议的修复顺序

1. 修引用（约半天）：按现行 5 节重写 A 类 18 行；`§11.x` 14 行改为指向现 §3/§7 或直接删引用并补一句规则出处。先统一口径，其余审查才有依据。
2. 修 `check.ps1`（约半小时）：`smoke_codex_memories.py` 纳入 lint 路径并 `--fix` 三项，或把注释改成「完全不检查」并说明理由。
3. 补反向分层测试（约 1 小时）：仿 `test_domain_isolation` 加「adapters 不得 import application」，先让 `deepseek.py:11` 变红；顺手删掉或启用 `_IMPLEMENTATION_LAYERS`。
4. 抽 `PublishRequest`（1–2 天）：26 参数收敛成具名结构，收益最大。
5. 清重复与死码（约半天）：合并 `_path_argument`/`_storage_paths`；`utc_now` 若要合并必须同时改 `test_skill_review.py:108` 的 mock 路径；删或补测 5 个无消费者符号。
6. 仓库卫生（约半小时）：`.gitignore` 加 `.memory4-audit*/`、`.tmp-*/`、`.mneme-migration/`、`/.acl-recovery/`、`/搜索支持/`；`review-approve-*.ps1` 移入 `tools/` 并去硬编码路径。
7. 文档同步（约 1 小时）：README 状态段对齐 schema 16 / 976 tests；修 2 条坏链；TASK_PLAN 绝对路径改相对。

前 3 项是规范自洽性问题，成本低、判别力高。

## 7. 本次审查的边界

- 只读：未修改任何被审查文件，未 commit/push。`unittest` 运行生成/刷新了 `__pycache__/*.pyc`（已被 `.gitignore:5` 忽略），`git status --untracked-files=no` 为空。
- 未验证：真实 DeepSeek 联测、桌面窗口人工操作、Android 与同步链路。本文件不构成 A1 验收。
- 首轮报告的错误已在本文件更正；以本文件为准。
