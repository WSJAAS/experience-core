# S1-01.1 工程启动模块核验记录

日期：2026-09-14。范围：工程初始化、依赖固定、测试与检查入口；不含存储、迁移、事务、备份恢复。

- 基线（`main`）：`6f88a24df784366597ef83052699ed8437a1ebd6`
- 初始功能候选：`458a6e48250c22683d92f7ae1351ea28f9000533`
- 中间候选（第一轮审查处置）：`6b23f36`
- 已核验功能候选（代码、测试与配置）：`c2cc12d`（第三轮处置）。其后仅更新本记录，合并时应以 `git log --oneline c2cc12d..HEAD -- src tests scripts pyproject.toml uv.lock` 为空确认
- 环境：Windows、Python 3.12.14（`.python-version` 与 `uv.lock` 约束 3.12 系列，实际安装到 3.12.14；补丁版本未逐位固定）、uv 0.12.13（开发机安装，未固定版本）、Ruff 0.16.7、mypy 1.19.1

本报告只记录本模块的证据，不替代 S1 最终验收，也不表示存储、导入、检索、审核或备份恢复已可用。

## 1. 交付范围

S1-01.1 要求（[任务计划](../TASK_PLAN.md) §3）：实际包与首批测试、工作树独立环境、固定开发工具与依赖复现方案、统一检查入口、规范 §10 的格式/类型/导入检查与非空正式测试、离线可运行的最小本地入口，并明确“没有功能的占位命令不算交付”。

| 要求 | 实际交付 | 状态 |
| --- | --- | --- |
| 实际包与首批测试 | `src/experience_core/`（domain / application 分层）与 `tests/` 5 个测试模块 | met |
| 工作树独立环境 | `scripts/setup-env.ps1`，uv 缓存与解释器均落在本工作树内 | met |
| 固定开发工具与依赖复现 | `pyproject.toml` 固定 Ruff 0.16.7 / mypy 1.19.1，`.python-version` 固定 3.12，`uv.lock` 锁定全部依赖 | met |
| 统一检查入口 | `scripts/check.ps1`：格式、lint、严格类型、正式测试；任一失败返回非零 | met |
| §10 格式/类型/导入检查 | 前三项由 Ruff/mypy 覆盖；domain 导入依赖检查与离线导入测试见第 3 节 | met |
| 非空正式测试 | 92 项，见第 4 节 | met |
| 离线最小本地入口 | `experience-core info` / `experience-core config show`，见第 5 节 | met |

未交付（后续子项）：S1-01.2 数据与迁移、S1-01.3 写入闭环、S1-01.4 备份恢复。

## 2. 依赖与安装方案

- 单一方案：uv 负责环境与锁定，Ruff 负责格式与 lint，mypy 负责类型，unittest 为测试框架；未同时安装同职能工具（`tests/test_project_scaffold.py` 检查不存在 black/flake8/isort/pylint/pytest）。
- 构建后端为 hatchling。构建复现需要三处配合：`[build-system].requires` 固定直接依赖、`build` 依赖组把版本纳入 `uv.lock`（该组默认不装入运行环境）、`tool.uv.build-constraint-dependencies` 把构建后端及其**全部传递依赖**接到隔离构建上。仅前两者不足：隔离构建会重新解析传递依赖，未约束者仍会漂移。
- 未引入运行依赖（`dependencies = []`），本模块只交付工程底座。
- 优先级顺序记录于 README 与检查脚本，不重复维护第二份依赖清单。

决策门槛（[任务计划](../TASK_PLAN.md) §4，S1-01.1/01.2）：安装/锁定方案在本模块以实际安装实验定稿。SQLite 候选、数据目录保留/删除边界属 S1-01.2，本次**未选择**，也未提供任何破坏性清理命令（规范 §4 要求删除语义确定前不提供清理）。

## 3. 可复现性与 domain 依赖边界检查

**干净环境复现**（从候选提交导出，无本地 `.venv`、无 uv 缓存）：

```text
git archive --format=tar HEAD | tar -x -C <clean-dir>
pwsh -File scripts/setup-env.ps1     # -> exit 0，Python 3.12.14
pwsh -File scripts/check.ps1         # -> exit 0，全部正式测试通过
```

结果：干净检出仅凭 `uv.lock` 与 `.python-version` 即可安装并全部通过，安装未使用机器级共享缓存。首次安装需要网络下载依赖，实测可能超过两分钟（一次 120 秒超时后重跑成功）；已有缓存时为秒级检查。脚本使用 `uv sync --locked`：`pyproject.toml` 与 `uv.lock` 失配会明确失败，不会静默沿用旧解析结果（后者会让新增依赖看似已生效）。

**domain 依赖边界**，由 `tests/test_domain_isolation.py` 落实。导入解析本身有独立契约测试（7 类应报 + 6 类不应报），因为漏报与误报都会让边界检查失去意义：

| 检查 | 机制 | 结果 |
| --- | --- | --- |
| 仅允许标准库与本项目导入 | 解析 domain 源文件 AST，按顶层名比对白名单 | passed |
| 禁止导入存储/网络实现 | 显式禁止 `socket`/`http`/`urllib`/`sqlite3`/`ssl`/`subprocess` | passed |
| 禁止依赖实现层 | 按 Python 语义解析导入（绝对、相对、`from PKG import NAME`），只放行 `domain`/`errors`/`validation` | passed |
| 不误报合法包内导入 | `domain` 子包内的 `from ..versioning import ...` 等相对导入视为合法 | passed |
| 离线导入全部子模块 | 新解释器逐个导入 domain 每个模块；拦截 `socket`、禁止模块与实现层（含动态导入） | passed |
| 导入期不写文件 | 拦截 `open`、`io.open`、`os.mkdir/makedirs`、`Path.open/write_text/write_bytes/touch` | passed |
| 覆盖每个模块 | 断言探针导入的模块数等于 domain 源文件数，防止“零导入”通过 | passed |

**反向验证**（确认检查不是恒真），每项注入后对应检查 FAILED，随后全部还原：

| 注入的违规 | 结果 |
| --- | --- |
| `domain/versioning.py` 加 `import sqlite3` | 禁止模块检查 FAILED |
| `domain` 绝对导入 `experience_core.adapters` | 实现层检查 FAILED |
| `domain` 相对导入 `..application` | 实现层检查 FAILED |
| `from experience_core import application` | 实现层检查 FAILED（曾漏报） |
| `from .. import application` | 实现层检查 FAILED（曾漏报） |
| 子模块导入期 `Path(...).write_text()` | 写文件检查 FAILED |
| 导入期 `socket.socket()` | 离线导入检查 FAILED |
| 导入期 `importlib.import_module("sqlite3")` | 禁止模块检查 FAILED（动态导入同样拦截） |

结论：导入依赖检查具备真实判别力，不是形式检查。独立审查与独立验收先后指出该检查最初只比对顶层模块名，会漏掉 `experience_core.adapters` 这类包内依赖与 `from experience_core import application`；按 Python 相对导入与属性语义重写后，漏报与误报均已覆盖，并有导入解析契约测试固定行为。

## 4. 正式测试

实际执行：`python -m unittest discover -s tests -t . -v`，**Ran 92 tests ... OK**。

| 测试模块 | 数量 | 覆盖风险 |
| --- | --- | --- |
| `test_domain_versioning.py` | 14 | 修订号/结构版本号取值校验、不可变与可哈希、递增语义、两类版本不互相冒充 |
| `test_domain_isolation.py` | 18 | 导入解析契约（漏报/误报）、domain 不依赖网络与实现层、导入期不联网不写文件、探针覆盖全部模块 |
| `test_application_config.py` | 24 | 配置四级优先级、缺失/非法/非 UTF-8 配置拒绝、加载无副作用、展示白名单 |
| `test_cli.py` | 13 | 入口输出、退出码、空路径拒绝、错误不被吞、未知异常不伪装成成功、不依赖环境变量 |
| `test_project_scaffold.py` | 23 | 工程布局、锁定文件与构建依赖固定、单工具原则、setup 脚本拒绝锁文件失配、静态检查配置一致 |

覆盖的行为断言对应规范 §10 与 §6：格式/类型/导入检查、依赖可复现、正式测试不为空。**未覆盖**（属后续子项）：原子性、幂等、版本失配、恢复、权限与缓存；这些不得因本次通过而被视为已验证。

## 5. 离线本地入口

`experience-core info` 与 `experience-core config show` 报告版本及按固定优先级解析的有效配置；`config show` 支持 `--data-dir`、`--config-file`。实测（离线，无模型调用、无数据库写入）：

```text
experience-core --version          -> experience-core 0.1.0.dev0
experience-core info               -> 版本 + 有效配置（data_dir 为当前目录下 data/）
experience-core config show --data-dir <path>   -> 使用显式路径（优先级最高）
配置文件 [data]/[logging] + 环境变量 -> 环境变量覆盖配置文件
experience-core config show --config-file nope.toml -> 退出码 2
experience-core config show --config-file <UTF-16 文件> -> 退出码 2（输入错误，不崩溃）
```

退出码：0 成功，2 输入/配置错误；未知异常继续抛出，不转成成功。空白路径参数在参数解析层即被拒绝（`Path("")` 会规范化为 `"."`，若留到配置层检查，空值已被静默吞掉）。入口不是占位命令：它执行真实的配置解析与校验路径，并有 13 项行为测试。

## 6. 实际执行的检查

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 格式 | `python -m ruff format --check src tests` | passed |
| lint | `python -m ruff check src tests` | passed |
| 严格类型 | `python -m mypy src tests` | passed |
| 正式测试 | `python -m unittest discover -s tests -t . -v` | passed，92 项 |
| 统一入口 | `pwsh -File scripts/check.ps1` | passed，exit 0 |
| 统一入口失败路径 | 注入格式/lint/类型错误后重跑 | failed，exit 1，逐项报告失败项 |
| 干净环境复现 | `git archive` 导出 + setup + check | passed，exit 0 |
| 敌意环境变量 | 设置 `EXPERIENCE_CORE_*` 后重跑 CLI 测试 | passed（审查发现原先 4 项失败，已修） |
| 非 UTF-8 配置 | CLI 传 UTF-16 配置文件 | exit 2（审查发现原先是未处理异常，已修） |

覆盖范围：`src` 与 `tests` 全量，属于本次新增及受影响代码，无部分范围例外。

静态检查例外：无。全部 `# type: ignore` 已消除（审查指出原先有 12 处）；`pyproject.toml` 的解析改用运行时收窄访问器，而非用忽略注释掩盖未知类型。初次运行与修复过程中被检查真实拦下的失败（格式、多余的类型忽略、lint `B010`、mypy `arg-type`）均按规则修正，没有通过放宽规则通过。

## 7. 验收 ID 对照

S1-01 主责验收 ID 为 V29、V30、V31，均针对事务回滚、备份恢复与本地保留，属 S1-01.2—01.4：

| ID | 状态 | 说明 |
| --- | --- | --- |
| V29 写入中途失败与重启 | not_implemented | 无存储与事务实现 |
| V30 一致性备份恢复 | not_implemented | 无存储与备份实现 |
| V31 未接通云端的原文保留 | not_implemented | 无原文保存与保留期实现 |

本模块不声明任何验收案例 passed；S1-01.1 是工程前置条件，不等于 V29—V31 通过。

## 8. 限制与未验证项

- 无 CI、无远程分支保护：检查入口目前由本地命令与流程执行，尚未自动强制。
- 仅验证 Windows + Python 3.12.14；规范允许“先支持 Windows”，未验证其他平台或 3.13+。Python 固定到 3.12 系列而非某个补丁版本；uv 自身版本未固定。
- `experience-core` 入口只覆盖版本与配置；无存储、导入、检索、模型通道与备份命令。
- domain 依赖边界检查覆盖导入依赖与导入期副作用；运行期是否间接触达网络/存储由后续各层的适配器契约测试保证。
- 未运行 `tools/smoke_codex_memories.py`（历史未执行草稿，按 AGENTS.md 与规范 §10 不运行）；未处理任何私人数据，未调用模型。
- 尚未实现原子性、幂等、版本冲突与恢复测试，S1-01 出包门槛未达成。

## 9. 独立审查

规范符合性与需求符合性两项独立审查均已完成，各自独立复现了 63 项测试与检查入口，并核实了候选提交未被并入 `main`、未推送。两项审查都指出：本模块最初提交的 domain 导入依赖检查只比对顶层模块名，会漏掉 `experience_core.adapters` 这类包内实现依赖，属**阻塞**项，因为该项正是 S1-01.1 在规范 §10 的交付内容。

| 审查发现 | 严重度 | 处置 |
| --- | --- | --- |
| 导入检查漏掉包内实现层依赖（`experience_core.adapters`/`application`） | 阻塞 | 已改为按完整模块名判断并覆盖相对导入，新增反向验证 |
| 离线导入探针只导入 `domain/__init__.py`，子模块的导入期副作用未被检查 | 非阻塞 | 探针改为逐个导入全部 domain 模块，并断言模块数 |
| 导入期写文件检查漏掉 `Path.write_text` 等非 `builtins.open` 路径 | 非阻塞 | 已拦截 `io.open`、`os.mkdir/makedirs`、`Path.open/write_text/write_bytes/touch` |
| 动态导入（`importlib.import_module`）绕过静态检查 | nit | 探针加 `meta_path` 拦截，动态导入同样失败 |
| 非 UTF-8 配置文件以未处理 `UnicodeDecodeError` 逃出，破坏退出码 2 契约 | 非阻塞 | 已收窄为 `InvalidInputError`，并补回归测试 |
| CLI 测试受开发机 `EXPERIENCE_CORE_*` 变量影响（4 项失败） | 非阻塞 | `run_cli` 清空环境并支持显式注入，补一项环境变量用例 |
| 报告称“未出现 `# type: ignore`”与事实不符（实有 12 处） | nit | 已消除全部 12 处，改用运行时收窄访问器；报告已更正 |
| 报告称 Python 由 `.python-version`/`uv.lock` 固定到 3.12.14 | 非阻塞 | 已改为“约束 3.12 系列，补丁版本未逐位固定” |
| 完成状态与“下一项”陈述不一致（S1-01 仍为 `ready`） | 非阻塞 | 已改为 `in_progress`，下一项改为 S1-01.2 |
| 验收报告未随候选提交，`TASK_PLAN` 引用悬空 | 阻塞（可追溯性） | 本报告随候选一并提交 |

审查同时确认：无越界到存储/SQLite/备份；SQLite 与保留/删除语义正确留待 S1-01.2，且未提供破坏性清理；无重复依赖清单；脚本未写死个人盘符；配置加载无副作用；展示为白名单；V29—V31 状态准确标为未实现，未声明任何验收通过。

处置后复跑：`scripts/check.ps1` exit 0，68 项测试通过，零静态检查忽略。

### 9.1 独立验收（第二轮）

独立验收又提出 4 项 P2（规范 2、需求 2），均已定向复现后修复：

| 验收发现 | 类别 | 复现结果 | 处置 |
| --- | --- | --- | --- |
| `from experience_core import application` 未被识别 | 规范 | 确认漏报（解析只取顶层名，且只承认已存在的模块） | 按 Python 语义解析：`from PKG import NAME` 仅当 `NAME` 不是 `PKG` 的属性时才视为子模块导入 |
| 合法相对导入可能被误报 | 规范 | 确认误报（`domain` 子包内 `from ..versioning import ...` 被判违规） | 相对导入按所属包还原绝对名；新增导入解析契约测试覆盖两类错误 |
| `--data-dir ""` 被转成当前目录并返回成功 | 需求 | 确认（`Path("")` → `"."`，绕过空值校验，exit 0） | 在命令行参数类型层拒绝空白取值；配置层保留校验作为纵深 |
| 构建依赖未完整锁定（hatchling 未固定、也不在锁文件内） | 需求 | 确认（`uv.lock` 不记录 `[build-system].requires`） | 固定 `hatchling==1.32.0` 并新增 `build` 依赖组把同一版本纳入锁文件 |
| 安装不检查锁文件失配（`--frozen` 静默沿用旧解析） | 需求 | 确认（新增依赖未重锁时 `--frozen` 仍 exit 0，`--locked` exit 1） | `setup-env.ps1` 默认改为 `--locked`；已实测失配时明确失败 |

导入解析契约测试固定了行为：7 类应报（绝对、相对、`from PKG import NAME`）与 6 类不应报（包内相对、共用顶层模块、包属性、标准库）全部通过。

再次处置后复跑：`scripts/check.ps1` exit 0，85 项测试通过；并在导出到独立目录的干净检出中重跑 `setup-env.ps1` + `check.ps1` 通过，且验证锁文件失配时 `setup-env.ps1` 明确失败（exit 1）。

### 9.2 独立验收（第三轮）

第三轮验收确认前一轮的空路径拒绝、包级导入漏检、默认改 `--locked` 已修复，另指出 2 项仍存问题（规范 1、需求 1）并均已定向复现后修复：

| 验收发现 | 类别 | 复现结果 | 处置 |
| --- | --- | --- | --- |
| 合法相对导入在第三方依赖检查中仍被误报 | 规范 | 确认：`_top_level_names` 以空包名解析相对导入，`from .versioning import Revision` 变成裸名 `versioning`，非标准库即被判为外部模块 | 顶层名解析改为传入文件所属包，相对导入归一到 `experience_core`；新增 3 项回归测试 |
| 构建依赖锁定未真正生效（仅约束 hatchling，间接依赖仍独立解析） | 需求 | 确认：隔离构建会重新解析 hatchling 的 5 个传递依赖，`build` 组本身不参与构建解析 | 改用 `tool.uv.build-constraint-dependencies` 固定构建后端**及其全部传递依赖**；新增闭包完整性测试，防止将来漏项 |

关键验证（不只是配置存在）：

- 构建约束确实作用于隔离构建：把传递依赖 `tomlkit` 的约束改为不存在版本后，`uv sync` 构建失败（`requirements are unsatisfiable`）；恢复正确版本后构建通过。这证明约束真正接入了构建解析，而非仅写入配置。
- 约束闭包完整性：从 `uv.lock` 读取 hatchling 的传递依赖，断言每一项都在约束列表中；避免“只固定顶层、传递依赖继续漂移”再次出现。
- 相对导入：`from .versioning import Revision`（包 `experience_core.domain`）与 `from ..validation import x`（包 `experience_core.domain.sub`）现均解析为 `experience_core`，不再产生裸名。

第三轮处置后复跑：`scripts/check.ps1` exit 0，92 项测试通过。

## 10. 核验结论

本模块经三轮独立审查/验收并修复全部已确认缺陷后，满足 S1-01.1 的范围要求；但 S1-01 整体出包门槛未达成（存储、事务、幂等与备份恢复仍属 S1-01.2—01.4），不得据此宣称 V29—V31 通过。合并 `main` 需另行确认干净工作区与最新 `main`，本报告不预填合并结果。
