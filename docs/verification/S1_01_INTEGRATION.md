# S1-01 整包集成核验

2026-09-15。结论：S1-01 可靠底座达到整包合并门槛。合并提交与后续进度由 [任务计划](../TASK_PLAN.md) 维护；本记录不替代 S1 最终验收。

## 范围与候选

- main 基础：`6f88a24df784366597ef83052699ed8437a1ebd6`。
- 集成候选：`2fce03b18702f06c92863238b257b5703747d5fa`，已包含精简规范，基于四个已核验子项；main 是其祖先，无待解决代码冲突。
- `git diff --exit-code ad69788 2fce03b -- src tests scripts tools pyproject.toml uv.lock .python-version .editorconfig .gitignore` 返回 0：本轮没有功能代码、测试或依赖变化。
- 核验工程/迁移/写入/恢复的组合，使用合成资料。批量导入、模型通道、审核页面、云端及私人记忆不在本轮实现范围。

## 实际检查

环境：Windows，Python 3.12.14，SQLite 3.53.1，uv 0.12.13，Ruff 0.16.7，mypy 1.19.1。应用版本 `0.1.0.dev0`，schema 4。

| 检查 | 命令或操作 | 结果 |
| --- | --- | --- |
| 独立安装 | `git archive 2fce03b` 导出；`pwsh -NoProfile -File scripts/setup-env.ps1` | exit 0；新建独立 .venv，按锁安装 |
| 完整检查 | `pwsh -NoProfile -File scripts/check.ps1` | exit 0；Ruff 格式/lint、mypy 全通过，35 个检查文件 |
| 正式测试 | 上述入口执行 `python -m unittest discover -s tests -t . -v` | 381 项，71.870 秒，OK，0 跳过 |
| 安装后的真实入口 | console script 执行 version、init、retention、backup、restore、status、history | 全部 exit 0；中文/空格目录可用 |
| 组合写入与恢复 | 两个源版本，一个资产的正式/待审两修订；备份前保存各表实际值，再恢复到独立目录比较 | 9 张表一致，原目录不变，两份原文可读，正式 current 未被待审抢占 |
| 恢复后的幂等 | 对恢复库重新提交两个登记和两个资产修订的原请求 | 4 次均 REUSED；表值、事件和版本数不变 |
| 无云原文保留 | 一份本次保存、一份保存时间为 2000 年；运行 retention 后再读取 | within_retention 与 retain_no_cloud_copy 各 1；两份正文完整，无删除 |

安装复用既有 Python，通过 `UV_PYTHON` 指向已安装解释器，`UV_PYTHON_DOWNLOADS=never` 禁止重复下载，`UV_NO_CACHE=1` 使用临时下载缓存；不复制旧虚拟环境。安装曾自动重试下载，最终成功。Python 补丁版本及 uv 工具自身仍未由项目逐位锁定。

补充探测首次把 history 参数写成 `--subject-kind`，程序正确以 exit 2 拒绝；将探测脚本改为实际接口 `--kind` 后，在另一新目录通过。未改变应用或正式测试。

本地执行目录：`<REPO_ROOT>\.worktrees\s1-01-storage\.worktrees\s1-01-integration-20260915-205914`。保留导出源码、探测脚本、合成结果及 transcript。父进程 transcript 未捕获子进程的完整检查输出；测试数量与结果据本次工具输出记录于上表，不将 transcript 称为完整测试日志。

## 规范与需求核对

- 规范：复用此前子项审查结论；候选代码未变，当前完整格式、lint、严格类型和导入边界测试通过。精简规范没有删除现有校验或关闭检查。
- 需求：真实 WriteCoordinator 中断回归、WAL 快照、独立清单与值级恢复均在本轮套件中执行；补充探测连接安装入口、写入、恢复、重试与原文保留。未发现本包阻塞项。

| 案例 | 本次证据范围与状态 |
| --- | --- |
| V29 | 已实现源登记和资产发布写入口 passed：真实子进程硬退出、路径到达标记、同键恢复及事务一致性；后续新写用例仍须补相应回归 |
| V30 | 底座责任片段 passed；完整案例仍未完成，批量重复导入、规则/完整分支历史及索引消费者随 S1-02—08 补齐 |
| V31 | passed：无云副本时近期与逾期原文均保留且可读，不以未来驱逐模块为前提 |
| C01—C04、L01—L07 | 本轮未执行，对应链路或后续阶段启用时验证 |

未新增攻防变体、未部署或推送。仍仅有本地检查流程，无 CI/远程分支保护；未验证其他平台或完整 S1 用户闭环。历史子项报告保留当时状态，本记录补充当前整包证据。
