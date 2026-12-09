# 可靠写入与备份恢复：2026-11-06 核验

最终候选：`f69705e23fd9325d27d8ca486afbf7078fb7c14c`，包含六项业务修复提交 `00bb72649c20f0b821bf9a0a58c529a5d8c94c51` 及 Python 3.14 桌面测试环境修正。DSH 实施、Codex 复核；最终统一检查全部通过，首批六项在该隔离候选上为 **verified**，未合并 main 或部署。

## 1. 基线、范围与隔离

- 原 main：`ce7178a4b97b426ae264e32090eab4f9c70b658b`，已有 41 个已跟踪修改、5 个未跟踪文件。
- 隔离分支：`codex/health-reliability-20261106`；工作树为 `<REPO_ROOT>\.worktrees\health-reliability-20261106`。
- 快照基础：`33575d8`，保存原 41 个文件的差异及四份依赖文档。原未跟踪的 `<local-review-script.ps1>` 未复制、未执行；快照与本批修复是不同提交。
- 未迁移正式库、未部署、未推送；未读取私人健康库或运行私人记忆冒烟。原 main 的 HEAD、status 和完整 tracked diff 与开工前一致，见外部证据 `root-preservation-check.json`。
- 原目录相关已跟踪修改未提交，不满足开发流程的合并前提，因此本轮交付隔离候选，没有把既有修改一并提交或声称已合入 main。

审查原始结论见 `<LOCAL_REVIEW_DIR>\Experience-Core-完整审查报告-20261104.txt`。当时的 985 项及 Python 3.12 结果仅作历史，不能替代本次验收。

## 2. 六项修复及复核依据

| 发现 | 实际变化 | 关键回归 |
| --- | --- | --- |
| Q01/R01，P2，同一缺陷只计一次 | 知识／技能公开提交在登记来源前拒绝既有种类不符；写协调器在同一事务内再次校验资产种类 | 双向复用 ID、待审／正式技能、绕过服务的写内核调用；拒绝后来源、修订、current、元信息、审计、幂等记录不变；正常修订及幂等复用仍可用 |
| S01，P2 | ImportService.scan/run 在持久化前要求 WRITE | 仅 READ 的清点、空批次、无待处理项和已完成批次均拒绝且状态不变；合法清点仍可用 |
| S02，P2 | 初始化目录创建边界区分错误路径与存储故障 | 路径指向普通文件返回 INVALID_INPUT／exit 2；权限等故障返回 STORAGE_FAILED／exit 3；原文件不变，中文与空格正常路径可用 |
| S03，P2 | 创建备份时依据一致快照核对已复制普通／受限原文的内容地址与长度，共用恢复验证 | 等长损坏、截断、记录长度不符均失败；普通及受限原文往返恢复；失败保留既有空目标及其他备份 |
| Q03，P3 | knowledge 正文按字节读取并显式 UTF-8 解码 | CRLF 及混合换行保存后读回一致；非法 UTF-8 明确失败且不形成正式状态 |
| R02，P3 | knowledge/skill 入口共用只读 schema／迁移历史一致性预检 | 无关表缺失、迁移历史缺失及版本失配稳定失败，不创建缺失历史表；完整旧版 v12／v15 可读取且不自动升级 |

未重写既有正文、迁移已污染身份或扩成通用事务框架；备份检查不扩大为每次 store status 全量内容扫描。

## 3. DSH 执行与红绿证据

本批沿用 `dsh-worker` 技能及 `dsh-opencode-go / deepseek-v4.1-flash / max` 路由，源代码与回归测试由 DSH 实施。Codex 负责范围、独立差异复核、统一检查和本地候选提交。

| 任务 | DSH session | 结果 |
| --- | --- | --- |
| 写入保护 | `session-03c2c4c8-a836-417f-9638-d75306d85831` | 首轮 `8beed9f5-b19f-4c23-9b81-9973db6e5fb2` 超时，保留落盘结果；续接 `44cfc16d-4e74-4bec-90ff-72eeb6815205` 为 completed／ok:true／exit 0 |
| 目录与备份 | `session-3a11a9bf-625a-4d82-9fca-b11474ba116f` | 首轮完成；连接规范修正续接 `afea57a9-12b7-4786-bf8a-c30128f6a987` 为 completed／ok:true |
| CLI 完整性 | `session-8b773129-6913-482c-8a07-af93d59d601c` | `eaa91e00-a138-466d-bbca-8bb1a2197e9f` 为 completed／ok:true |
| Python 3.14 桌面测试环境 | 同一 CLI session | 初查 `9707712c-0371-45aa-96b1-c13b53bd13ae` 完成；集中续接 `f500fe6d-b7b7-4207-a1a2-a98a354d83ee` 为 completed／ok:true／exit 0 |

- 写入保护原红态为 11 项中 8 失败；后续真实公开入口去掉预登记来源后，在 Python 3.14 重现 3 个来源副作用失败，再修复为 11 项全绿。未用预登记幂等记录遮蔽副作用。
- 目录／备份原红态为 10 项中 6 failures、2 errors，最终新增回归为 13 项。
- CLI 原红态为 8 项中 7 failures，最终新增回归为 8 项。
- 六项业务缺陷新增正式回归 32 项，桌面环境修正另加 1 项真实窗口主动刷新／关闭子进程回归。历史红态、各组目标回归与完整测试有重叠，不相加为总验收数量。被超时截断的检查没有计入完成结果。

## 4. 最终环境与统一检查

用户明确不再需要 3.12 验证，本批最终环境为 **Python 3.14.7**。通过 `uv sync --locked --python ...Python314\python.exe` 创建独立环境；实际 import 指向本修复工作树。没有修改项目最低 Python 版本、锁文件或配置的静态目标版本。

```powershell
pwsh -NoProfile -File scripts/check.ps1 -VenvPath <LOCAL_REPAIR_EVIDENCE_DIR>\python314-venv
```

检查进程的 Ruff 缓存设在当前工作树，TEMP/TMP 设在本批外部证据目录的 `test-tmp`。脚本只对历史 `smoke_codex_memories.py` 做规定的静态检查，没有执行该脚本。

| 检查 | 结果 |
| --- | --- |
| Ruff format --check | 116 files already formatted，退出 0 |
| Ruff lint | All checks passed，退出 0 |
| mypy | 115 source files，无问题，退出 0 |
| 完整 unittest | 1018 项，256.239 秒，OK，无失败／跳过 |
| 统一脚本退出码 | 最终 0；首轮 1 的失败记录单独保留 |
| git diff --check | 通过 |

首轮异常单独记录：`tests.test_desktop.DesktopTest.test_composer_reserves_space_before_chat_history` 可独立重现 `-1073741819 / access violation`，堆栈停在 Tk `update_idletasks`。最小化后，不需要项目窗口或主题代码：清空 `os.environ` 后的裸 Tk 同样崩溃；正常环境的完整窗口创建、主动刷新和关闭均成功。仅在清空环境时保留 `SystemRoot`，原失败单测便通过。当前运行的 Tcl patchlevel 为 9.0.4。诊断指向测试夹具误删 Windows 必需环境，不能通过删除产品刷新调用或跳过桌面测试处理。复现与单变量对照保留于 `python314-desktop-repro.log`、`python314-desktop-systemroot-probe.log`。

最终修正只改三个桌面测试模块和一个小型公共夹具：仅隔离桌面实际读取的 `DEEPSEEK_API_KEY`、`DEEPSEEK_MODEL`，保留 Windows/Tk 进程环境。产品 `dispose/update_idletasks` 保持原样。桌面、后台宿主、卡片共 26 项在 3.14 下通过；新增子进程回归使用相同夹具并断言完整窗口主动 update 后真实关闭的退出状态。

## 5. 剩余范围与健康接续

原审查另九项仍保留：S04 超时分类、S05 工具 sys.path、S06 profile 零值／重复分区、S07 log_level 生效、S08 日程日志 READ、S09 主题文档、Q02 真实 argv 参数诊断、R03 标签分隔符、R04 历史迁移正文指纹。本批不等于原 15 项全部关闭，也不等于 A1、原 S1 或正式部署完成。

用户确认相关修复后优先推进运动健康首版；个人健康数据源适配、私人需求细节与本地证据目录保留于本机私有环境，不纳入公开代码仓库。健康模块当前仍为 `planned`。