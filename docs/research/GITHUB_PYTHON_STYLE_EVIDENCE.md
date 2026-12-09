# GitHub Python 规范迭代：来源与取舍

研究日期：2026-09-14。范围是补充本项目 Python 写法与检查依据；对照研究开始时的 [PYTHON_STYLE.md v1](../PYTHON_STYLE.md) 和 [CODING_STANDARDS.md v1.1](../CODING_STANDARDS.md)。以下为证据与采纳建议，实际生效规则以项目规范及 `pyproject.toml` 为准。

## 结论

以 Google 的接口说明和副作用约束为主要来源，Real Python 补充显式写法，wemake 提供少量可检查的规则思路。高星仅用于筛选值得阅读的候选，不代表规则正确性或项目适用性。保留 Python 3.12 兼容、中文说明、100 字符行宽以及 Ruff + mypy + unittest；不整套复制外部规范或增加同职能工具。

## 仓库观测

数据直接读取 GitHub REST API 的仓库与默认分支提交端点。星数是整个仓库的 `stargazers_count`，不是某语言目录、分支或单份规范的星数；尤其 Google 仓库包含多种语言。数字是观测快照。

| 仓库与第一方元数据 | 星数 | 默认分支 | 观测 UTC | 默认分支 HEAD / 提交 UTC |
| --- | ---: | --- | --- | --- |
| [google/styleguide API](https://api.github.com/repos/google/styleguide) | 39,602 | `gh-pages` | 2026-09-14 01:46:50 | [`def053a`](https://github.com/google/styleguide/commit/def053a034a1700234856afcbac4c65ee6795dd7) / 2026-09-13 03:20:25 |
| [realpython/python-guide API](https://api.github.com/repos/realpython/python-guide) | 29,806 | `master` | 2026-09-14 01:46:20 | [`a4d4fa6`](https://github.com/realpython/python-guide/commit/a4d4fa63489b4fcce30c34a9a4aba7599969afe1) / 2026-07-27 05:52:34 |
| [wemake-services/wemake-python-styleguide API](https://api.github.com/repos/wemake-services/wemake-python-styleguide) | 2,903 | `master` | 2026-09-14 01:46:52 | [`cdbfe15`](https://github.com/wemake-services/wemake-python-styleguide/commit/cdbfe15184bebb4bb8e17ea79521d38f57f595a6) / 2026-09-13 14:38:56 |

三个仓库当时均为 `archived=false`、`disabled=false`。`pushed_at` 分别为 2026-09-13 03:20:26Z、2026-07-27 05:52:34Z、2026-09-13 14:38:58Z。HEAD 提交分别是相对链接调整、许可证 URL 修改和 reviewdog 依赖更新，因此“近期有提交”不能推导出 Python 规则近期经过全面复核。提交信息来自各仓库 `GET /repos/{owner}/{repo}/commits/{default_branch}`；以上提交链接固定本次阅读版本。

## 候选取舍

### Google Style Guide

可采用：公开契约的结构化 docstring；属性访问保持便宜且可预期；默认值求值时机；装饰器的定义期副作用；线程通信；可追踪 TODO。对应原文集中在 [固定版本 pyguide.md](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md) 的 §2.12、§2.13、§2.17、§2.18、§3.8、§3.12，具体落点见下表。

不采用：§2.1 的 Pylint 工具要求、§3.2 的 80 字符行宽、§2.2 默认只导入模块的全面约束，以及 §3.19.14 用 `Any` 替换形成循环依赖的模块。本项目已有检查工具、明确导入及严格类型边界；循环依赖应调整职责或类型依赖。也不把其函数长度提醒变成硬性行数门槛。依据：[工具要求](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.1-lint)、[导入](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.2-imports)、[行宽](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s3.2-line-length)、[循环依赖](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s3.19.14-circular-dependencies)。

维护局限：这是 Google 的组织约定，不是 Python 语言标准；默认分支也不是发布版本。文档含服务 Google 工具链和旧 Python 版本的内容，引用应固定提交并逐条适配。

### The Hitchhiker's Guide to Python

可采用：明确参数和返回结构，不用没有真实需要的 `*args` / `**kwargs` 隐藏签名；警惕反射等隐式机制；过滤集合时创建结果，不边遍历边删除原集合。原文：[Code Style 固定版本](https://github.com/realpython/python-guide/blob/a4d4fa63489b4fcce30c34a9a4aba7599969afe1/docs/writing/style.rst) 的 Explicit code、Function arguments、Avoid the magical wand、Filtering a list。本项目已覆盖不少相近原则，补充应只澄清具体陷阱。

不采用：把 `None`、零、空值普遍折叠为真假判断；以 `__` 统一表示弃用变量；额外安装其列举的 Black、autopep8、YAPF 等工具。项目必须保留未知与零的差异，命名及格式继续服从本地规范。相同源码中 Conventions、Create an ignored variable、Auto-Formatting 是直接依据。

维护局限：当前文档仍保留 `dict.has_key()` 等旧版反例和较宽泛的工具介绍，不能据仓库星数将整份指南视为 Python 3.12 的现行工程配置。关于[默认参数和闭包延迟绑定](https://github.com/realpython/python-guide/blob/a4d4fa63489b4fcce30c34a9a4aba7599969afe1/docs/writing/gotchas.rst)的语言陷阱仍可作补充阅读；本次不扩成另一套教学文档。

### wemake-python-styleguide

可采用：`noqa` 指明具体规则；大写命名不能使可变容器成为不可变常量。依据：[WPS400 源码](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/wemake_python_styleguide/violations/best_practices.py#L25)、[WPS407 源码](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/wemake_python_styleguide/violations/best_practices.py#L262)。这两项是规则思想，不要求安装该插件。

不采用：[WPS433](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/wemake_python_styleguide/violations/best_practices.py#L1265) 对函数内导入的全面禁止，因为本项目允许按通道启用情况延迟加载 SDK；不复制[参数、返回次数等复杂度上限](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/wemake_python_styleguide/violations/complexity.py#L293)，也不引入整套 Flake8 插件。

维护局限：[固定版本项目配置](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/pyproject.toml) 声明版本 `1.8.1`，依赖 Flake8；其自身使用 Ruff 不代表其全部 WPS 规则由 Ruff 实现。WPS407 的本次源码已含 Python 3.15+ 的 `frozendict` 建议，不适用于本项目 3.12 兼容代码。仅移植语义，逐项核对语言版本与现有工具支持。

## 建议纳入的八个增量

下表是对现有本地条款的具体补足，不把已存在的“禁止可变默认参数”“使用上下文管理器”“减少嵌套”等重新算作新增。

| 增量 | 本地差距与建议 | 原始依据 |
| --- | --- | --- |
| 公开契约写法 | 现有规范要求说明输入输出，却未规定结构；非平凡公开接口采用 Google 风格 `Args`、`Returns` / `Yields`、`Raises`，说明语义而非复述类型，简单接口可一句话。装饰后的行为才是调用者契约。 | [Google §3.8.3](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s3.8.3-functions-and-methods) |
| 属性中的隐式工作 | 增加 `property` 边界：只做轻量本地计算；网络、文件、数据库 I/O、昂贵计算或状态变更通过命名方法表达。这是本项目对“普通属性预期”的具体化。 | [Google §2.13](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.13-properties) |
| 默认参数求值时机 | 在可变默认值禁令之外，明确不在默认参数捕获当前时间、创建连接或读取运行时配置；在调用时获取或显式注入。 | [Google §2.12](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.12-default-argument-values) |
| 常量与类属性的共享状态 | 现有条款侧重全局项目状态；补充可变类属性也会跨实例共享，大写名字不保证容器不可变。选择不可变结构，明确有意共享对象的所有者。 | [Google §2.5](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.5-global-variables)、[WPS407](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/wemake_python_styleguide/violations/best_practices.py#L262) |
| 隐式机制与装饰器 | 明确自写装饰器的定义期行为及调用期副作用，验证其可观察行为；避免用反射、元类和宽泛参数转发隐藏普通业务控制流，已有标准库机制仍正常使用。 | [Google §2.17](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.17-function-and-method-decorators)、[§2.19](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.19-power-features)、[Real Python 显式代码](https://github.com/realpython/python-guide/blob/a4d4fa63489b4fcce30c34a9a4aba7599969afe1/docs/writing/style.rst#explicit-code) |
| 线程复合操作 | 现有规则明确任务所有者，但未明确“先检查再修改”不能依赖 GIL 或容器操作看似原子；优先队列传递，需要共享修改时明确同步。 | [Google §2.18](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s2.18-threading) |
| 可追踪 TODO | TODO 给出可定位任务或问题链接、待办原因；“以后移除”注明具体触发条件。只写姓名或“稍后优化”不足以跟踪，也不构成启动后续工作的授权。 | [Google §3.12](https://github.com/google/styleguide/blob/def053a034a1700234856afcbac4c65ee6795dd7/pyguide.md#s3.12-todo-comments) |
| 精确 lint 例外 | 现有规范要求局部说明；补充 `noqa` 必须指明规则，并移除失效抑制。前者取自 WPS400，后者是让本项目例外可维护的实施建议，具体 Ruff 支持需另查官方规则。 | [WPS400](https://github.com/wemake-services/wemake-python-styleguide/blob/cdbfe15184bebb4bb8e17ea79521d38f57f595a6/wemake_python_styleguide/violations/best_practices.py#L25) |

## 验证与限制

本次将少量可检查约定映射到现有 Ruff，不增加 WPS/Pylint/Black：

| 配置规则 | 第一方工具依据 | 本项目处理 |
| --- | --- | --- |
| A001、A002、A003 | [变量遮蔽](https://docs.astral.sh/ruff/rules/builtin-variable-shadowing/)、[参数遮蔽](https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/)、[属性遮蔽](https://docs.astral.sh/ruff/rules/builtin-attribute-shadowing/) | 检查覆盖的内建名遮蔽；外部固定接口按局部具体规则豁免 |
| PGH004 | [blanket-noqa](https://docs.astral.sh/ruff/rules/blanket-noqa/) | 禁止不列具体规则码的 noqa |
| RUF100 | [unused-noqa](https://docs.astral.sh/ruff/rules/unused-noqa/) | 识别已无效的忽略标记；原因是否合理仍需审查 |

上述官方规则页已读取；这些是现有语言约定的工具化补充，不是声称三个高星仓库全部要求使用 Ruff。配置已选择规则，当前没有 Ruff 安装/执行证据，只有配置解析与标识核对；实际开发环境验证属于 S1-01.1。

已完整阅读工作树的 AGENTS.md、工程规范、Python 规范及开发流程；联网读取三个仓库的第一方 API、固定提交的原始文件及官方托管文档。API 短暂网络失败的结果未用于表格，失败请求重试后使用成功返回的对应仓库数据。固定链接中的文件路径通过 GitHub tree API 和原始文件请求核对。

研究阶段仅收集证据，没有安装依赖、运行应用或私人数据脚本。后续规范修订和上述配置选择由主任务完成，其核验另行记录。本次未做全 GitHub 排名或完整规范覆盖率调查，也未证明工具检查等于接口语义验收。
