# S1-02 整包集成核验

2026-09-17。结论：S1-02.1—02.3 达到整包合并门槛，最后的“解除后再次设限无效”问题已关闭。实际合并提交与后续状态由 [任务计划](../TASK_PLAN.md) 维护；本记录不代表原 S1 或 A1 产品已完成。

## 候选与本轮修复

- main 基础：`f120f6ff9e1276db18a9677872d2636093dadfd3`。
- 核验代码候选：`e1669987807876131a0d207c1c9b4e998b3163af`；前一候选为 `dbf5241bd58b72e6dd015484de7e35db62f09be1`。
- 本次新增一个公开用例回归；应用逻辑仅在既有事务中显式恢复 `released=False`，与设限决定历史一并提交。复用受限快照不再复用旧解除状态；接口、依赖及 schema 未因本次修复改变。
- 本记录随后以纯文档提交保存，不循环修改报告中的候选哈希。旧子项验收与历史测试数量保留各自时间语义。

## 实际检查

环境：Windows 11，Python 3.12.14，SQLite 3.53.1，uv 0.12.13，Ruff 0.16.7，mypy 1.19.1。安装版本 `0.1.0.dev0`，本包 schema 7。

| 检查 | 操作 | 实际结果 |
| --- | --- | --- |
| 修复先证伪 | 在修复前运行 `ManualRestrictionTakesEffectTest.test_restrict_again_after_release_restores_active_restriction` | 再次设限后的受限数断言失败：`0 != 1` |
| 修复后回归 | `python -m unittest tests.test_import_batch.ManualRestrictionTakesEffectTest -v` | 4 项通过；设限、解除、再次设限的实际批次分流与历史一致 |
| 独立安装 | `git archive e166998` 导出，新目录执行 `pwsh -NoProfile -File scripts/setup-env.ps1` | exit 0，独立新建 .venv，按锁安装 |
| 完整检查 | 新环境执行 `pwsh -NoProfile -File scripts/check.ps1` | exit 0；46 文件格式/lint/严格类型检查通过 |
| 正式套件 | 上述入口运行 `python -m unittest discover -s tests -t . -v` | 619 项，84.135 秒，OK，0 跳过 |
| 安装后的入口 | console script 执行 version、init、scan/run/show、restrict-source、decide、backup/restore | 全部 exit 0；中文及空格目录可用，分类合计与清点总数一致，模型调用 0 |
| 设限循环 | 普通与合成受限材料各一份；普通材料人工设限 → 解除 → 再次设限 | 普通材料对应结果依次为受限、幂等复用导入、受限；最终两项均受限，持久状态未解除，决定历史顺序正确 |
| 备份恢复 | 恢复到独立新目录，比对备份前后的实际表值及正文 | 17 张表（含迁移记录）值一致；2 份不同原文字节完整可读，原库不变；恢复后重跑完成批次无新增或表值变化 |
| 真实中断续跑 | 子进程实际执行 ImportService，在源提交后、清单更新前输出到达标记并 `os._exit(9)` | 父进程确认 exit 9、源行已提交且清单 pending；同批次续跑 reused=1、applied=0，源仍仅一版；再次执行无变化 |

独立安装使用 `UV_PYTHON` 指向已有解释器，`UV_PYTHON_DOWNLOADS=never` 禁止重复下载解释器，`UV_NO_CACHE=1` 使用临时下载缓存；没有复制旧虚拟环境。Python 补丁版本和 uv 工具自身仍未由项目逐位锁定。

本地完整日志、导出候选、合成数据与探测脚本保留在：

`<REPO_ROOT>\.worktrees\s1-02-import\.worktrees\s1-02-closeout-20260917-095458`

其中 `setup.log`、`check.log`、`probe.log` 分别对应独立安装、完整检查、组合探测；`closeout_probe.py` 是本次探测脚本。红/绿回归日志另在导入工作树的 `logs/s102-rerestrict-red.log`、`logs/s102-rerestrict-green.log`。日志不提交 Git，不含私人材料。

## 规范与需求核对

- 规范：修复使用现有应用入口、仓储方法和事务，没有在 CLI 或来源 Adapter 添加数据库写入；新增测试观察公开行为，不依赖内部调用次数。完整检查通过。
- 需求：此前来源读取、条目身份、清点对账、受限快照/批次关联、解除生效、修订配对与正文指纹问题已有修复，本轮正式套件覆盖相关回归。最后的再次设限缺口由红/绿测试和真实 CLI 循环共同关闭，没有剩余的已确认整包阻塞项。

| 验收责任片段 | 结论及边界 |
| --- | --- |
| V01—V04 | S1-02 导入责任片段 passed：重复/跨批次身份、来源关系、清点、敏感分流及人工纠正；不宣称下游 AI 提取或知识发布已实现 |
| V08/V27 | 本包源版本、旧原文与重点定位责任片段通过；完整资产纠正及语义重点提取留给后续 |
| V29/V30 | 本包真实导入中断、同键续跑、批次及新增 schema 备份恢复片段通过；不覆盖尚未实现的规则/完整分支和日程消费者 |
| V31 | 沿用已交付无云保留行为；本轮完整套件的保留策略及无删除入口回归通过 |
| A01—A12、C01—C04、L01—L07 | 本轮未执行，对应功能或链路尚未启用 |

本轮只使用合成资料，没有全量私人记忆冒烟、模型调用、上传或部署。仍只有本地检查流程，未新增 CI 或远程分支保护。日程/AI 排期、Windows/Android 提醒与同步是后续 A1 工作，不阻断本次导入底座收口。
