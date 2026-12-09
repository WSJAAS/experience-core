# v17 交叉复检修复核验（2026-11-25）

修复分支为 `codex/v17-review-fixes`，基线为 `main` 的 `c80b5c7`。来源、查重与备份修复对应 `e9db6ed`，含部署脚本的代码候选为 `eee4075`。测试使用独立工作树和临时合成库。

## 契约与复现

| 场景 | 修复前复现 | 修复后核验 |
| --- | --- | --- |
| WAL 写锁导致部署迁移失败 | 合成目标源码在副本试升成功，但部署树快进后、库仍为 v16。释放写锁后新版 `knowledge profile` 退出 3，报 `no such table: source_upstream`。 | 只读核对库仍为基线版本后回退代码，并执行 `store status`、`knowledge profile` 和 `knowledge search-index`。写锁回归读回均成功，失败回执记录为 `code_restored_and_verified`。 |
| 数据库版本变化、不可读取及文档同步中断 | 第二份文档复制失败时，第一份已被覆盖。迁移后报告失败或无法读取版本也缺少失败回执。 | 已推进或无法读取版本时保留目标代码，提示用部署前备份恢复到独立目录。文档复制失败时恢复已动过的旧件，代码与数据库继续保持 v17。正常部署生成成功回执。 |
| 未解析线索与成环 | 基线接受未解析备注和两跳、三跳及混合单链的环，部分错误输入返回 0。 | `INVALID_INPUT`／2，拒绝整批。已建立的关系可读，合法菱形可登记。撤回未登记的原记录后，阶段总结仍可召回。 |
| 旧 v17 磁盘数据 | 注入一条符合旧手册的 `UnReSoLvEd：…` 备注。撤回该线索使摘要进入 `fallback`，反查错误列出项目书和摘要，两个方向均返回该线索。 | 原行原值保留。关系查询跳过该行，原摘要继续为 `current` 且可索引，反查排除无关条目。重新登记同一对版本时提示复核。 |
| 多来源查重 | 合成菱形中，所选材料与候选有共同终极来源，遍历的最后一个节点不同。两项断言实得 `different_origin`。 | 所选来源与候选引用按终极来源版本集合求交。同源、无交集及既有独立来源用例通过。 |
| 无效备份／恢复路径及清理失败 | 同一普通文件下，备份进程退出 3，恢复进程退出 1 并打印 traceback。删除失败没有告警。 | 中文、含空格路径的两条 CLI 均退出 2，父文件字节保持完整。注入创建目录权限错误时两向退出 3。清理既有或新建目录失败均写 WARNING，调用者收到原始存储错误。 |

选用方案 A 与 5A。`partial` 表示一部分已核实的派生依据。无法核实的线索保留在核对材料中。兼容读取旧库只识别开头有明确状态标记的备注，自由文本不作推断。v17 已发布迁移定义保持原样。完整输入格式与错误分类见[知识 CLI 调用说明](../KNOWLEDGE_CLI_CONTRACT.md#link-upstream)。

## 环境与复跑

Windows、PowerShell 7.7.0、CPython 3.12.14。工作树根继承低完整性标签，按 `uv.lock` 将独立虚拟环境建在系统临时目录，复用已有的依赖缓存。源码导入位置已核对为修复工作树下的 `src/experience_core`。从该工作树执行：

```powershell
$testEnv = Join-Path $env:TEMP 'experience-v17-review-fixes-20261125'
$testPython = Join-Path $testEnv 'Scripts/python.exe'
& $testPython -m unittest tests.test_deploy_shared_cli
& $testPython -m unittest tests.test_knowledge_topology tests.test_knowledge_retrieval tests.test_knowledge_summary
& $testPython -m unittest tests.test_backup_restore tests.test_reliability_backup_paths
pwsh -NoProfile -File scripts/check.ps1 -VenvPath $testEnv
git diff --check c80b5c7
```

`scripts/check.ps1` 返回 0。Ruff 格式检查覆盖 120 个文件，lint 通过，严格 mypy 在 119 个文件中未报错。完整 unittest 套件 **1066 项全部通过**，耗时 339.105 秒。`git diff --check c80b5c7` 通过。

定向复验通过部署 5 项、来源拓扑 30 项、检索与摘要 41 项、备份与恢复 94 项。统一检查启动后，部署脚本补保留了成功路径的定向索引探针，并在文档同步失败回执记录实读的 schema 版本。最终部署代码在 PowerShell 7.7.0 单独重跑 5 项全部通过。部署测试离线构造两个临时 Git 提交，用实际 v1–v16 迁移和合成旧读取入口重现版本切换。采用真实 WAL 写锁验证基线回退。另外两种版本故障在临时目标 CLI 中注入，分别模拟数据库已推进后报告失败、数据库文件不可读取。该夹具不依赖旧发布提交仍可从仓库取回。

## 正式环境证据及剩余范围

本机已有部署回执 `<EXPERIENCE_CORE_HOME>/logs/deploy-20261125-153849/receipt.json` 生成于 2026-11-25 15:39（UTC+8），记录部署提交 `88f2e6c`、schema 17、原文定位核验通过，以及入口含 `retag` 和 `source-upstreams`。该回执早于本轮修复，未记录正式试点逐条上游的核对结果。此前的七条 `partial` 来自[副本复演](KNOWLEDGE_TOPOLOGY_20261016.md)。

本轮仅交付本地修复分支。合入主线、部署该修复和正式试点逐项只读核验分别待授权。按任务隔离范围，收尾证据保存在本文件，未读写正式知识库。
