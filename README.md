# Experience Core（人机核心）

[![GPL-3.0-only](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)
[![Zero Runtime Deps](https://img.shields.io/badge/Runtime%20Dependencies-0%20(Stdlib%20%2B%20SQLite)-2ea44f.svg)](pyproject.toml)
[![Tests](https://img.shields.io/badge/Synthetic%20Unit%20Tests-1%2C103-0f766e.svg)](tests/)

**简体中文** | [English](README.en.md) | **AI Agent 入口**：[`llms.txt`](llms.txt) · [Agent 接入与认知指南](docs/AGENT_INTEGRATION.md)

**Local-first shared memory, knowledge governance, skill review, and on-demand MCP core for humans and multiple AI agents.**

**Experience Core** 是一套本地优先、纯 Python 标准库 + SQLite 构建的**人类与多端 AI Agent 共享记忆核心**。它把跨工具分散的个人偏好、项目决策、经验知识、技能方法与来源证据收敛到同一份可审计、可回滚、有预算控制的本地知识底座中，让不同的 AI 助手（Codex、Claude、DSH、OpenCode、Antigravity 等）按同一份 CLI 契约安全读写，同时内置按需 MCP 工具中继与 Windows 桌面日程/备忘助手原型。

> Experience Core 的自有代码采用 [GPL-3.0-only](LICENSE)。欢迎提交 Issue 和 Pull Request，详见[贡献指南](CONTRIBUTING.md)。

---

## 架构总览

```mermaid
flowchart TB
    agent["AI 客户端"] --> cli["共享命令行 · JSON 契约 v2"]
    human["用户"] --> cli
    human --> desktop["Windows 日程与备忘"]
    cli --> knowledge["知识与技能 · 索引、修订、审核"]
    desktop --> schedule["本地排期与提醒"]
    knowledge --> storage["存储与审计 · SQLite + 原文文件"]
    schedule --> storage
    agent --> relay["MCP 中继 · 按客户端限制工具"]
    relay --> tools["已登记的本机服务"]
```

---

## 为什么做 Experience Core？

- **记忆不锁死在单一厂商**：不同 AI 客户端各自为政、记忆不可迁移。Experience Core 提供统一本地 SQLite 数据根与结构化 JSON CLI（Schema v17 / Contract v2），多端共用同一份事实源。
- **索引先行，严格控预算**：先查有界 `profile`（个人简介）与 `search-index` / `recall`（默认 8 KiB 响应与上下文预算），只对选中的 `asset_id` 与 `revision` 加载正文，避免把整库塞爆上下文窗口。
- **写前治理与真实性边界**：
  - 显式区分 `personal`（个人背景/偏好）与 `general`（项目/通用知识）分区。
  - **忠实无冲突**信息可直接入库；**更正、新推断与 Skill 变更**强制进入待审队列，绝不静默覆盖正式版本。
  - 明确分离「已发布」与「已验证」，支持单/多上游来源链（`source_upstream`）与来源失效影响传播；停用（`retire`）不删历史，随时可追溯或恢复。
- **零运行期第三方依赖，重视数据可靠性**：核心运行仅依赖 Python 3.12+ 标准库与 SQLite（WAL 模式），内置写事务协调、幂等键校验、疑似凭据初筛、一致性快照备份与独立目录恢复校验。

---

## 核心模块一览

| 模块 | 入口 / 位置 | 当前能力与状态 |
| --- | --- | --- |
| **共享记忆与知识 CLI** | `experience-core knowledge` ([契约](docs/KNOWLEDGE_CLI_CONTRACT.md)) | 已可用（Schema v17）：`profile`、`search-index`、`recall`（含中文同义/否定/精确字段/时间窗口）、`match-duplicates`、`read-body`、`formal-text`、`submit`、`review`、`retire`/`restore`、`retag`、按需长期摘要（`summary-*`）与多上游来源追溯（`register-source` / `link-upstream` / `source-upstreams` / `affected` / `invalidate-source`）。 |
| **Skill 技能资产治理** | `experience-core skill` ([契约](docs/SKILL_CLI_CONTRACT.md)) | 已可用：技能待审提交、候选正式基线一致性门禁、审核裁定（批准/拒绝/保留分支）与版本追溯。 |
| **可靠存储与导入底座** | `experience-core store` / `import` | 已可用：只增不改迁移、原子写入与审计日志、幂等去重、疑似密钥分流、一致性快照备份与独立目录完整性恢复。 |
| **跨 Agent 按需 MCP 中继** | [project_mcp.py](project_mcp.py)、[tools/agent_mcp_relay.py](tools/agent_mcp_relay.py)、[tools/dsh_mcp_search.mjs](tools/dsh_mcp_search.mjs) | 已可用：将多个本机 stdio MCP 的大量工具定义折叠为极简按需发现/调用入口，显著降低首轮上下文占用，支持按客户端隔离权限与会话级检索。配置样例见 [config/](config/)。 |
| **仓外发布与拓扑体检** | [scripts/deploy-shared-cli.ps1](scripts/deploy-shared-cli.ps1)、[scripts/doctor.ps1](scripts/doctor.ps1) | 已可用（Windows）：按固定提交构建仓外非 editable 运行链、副本试演迁移、失败自动回滚及只读运行链体检。 |
| **Windows 桌面日程原型** | `experience-core desktop` / [scripts/start-desktop.ps1](scripts/start-desktop.ps1) | Windows 本地试用版：双卡片界面、系统托盘主控、离线手工补录或接入 DeepSeek 自动提取待办与排期提醒。Android 客户端、云同步与健康模块仍处于规划阶段（见 [任务计划](docs/TASK_PLAN.md)）。 |

---

## 快速开始

Windows 用户可直接使用 [Windows x64 离线安装包](docs/WINDOWS_INSTALLER.md)。

### 1. 从源码安装

需要 **Python 3.12+**（核心运行时无需额外第三方包；推荐配合 [uv](https://docs.astral.sh/uv/) 复现锁定开发环境）。

```bash
# 方式 A：标准 pip 可编辑安装（零运行期第三方依赖）
python -m venv .venv
# Windows: .\.venv\Scripts\activate
# macOS / Linux: source .venv/bin/activate
pip install --no-build-isolation -e .

# 方式 B：Windows 一键锁定环境（需已安装 uv 与 PowerShell 7+）
pwsh -NoProfile -File scripts/setup-env.ps1
```

### 2. 体验共享记忆核心（CLI）

以下命令均使用独立的临时目录 `./demo-data/knowledge`，不会触碰任何已有私人数据：

```bash
# 1) 初始化知识库并查看存储状态
experience-core store init --data-dir ./demo-data/knowledge
experience-core store status --data-dir ./demo-data/knowledge

# 2) 将正文写入 UTF-8 文件（避免正文直接进入命令行历史），提交一条忠实无冲突知识
printf '%s\n' "Experience Core 在默认 8 KiB 预算内返回简介与索引，正文按需读取，降低多端 Agent 上下文消耗。" > demo-body.txt

experience-core knowledge submit \
  --data-dir ./demo-data/knowledge --json \
  --asset-id "demo-cli-design" \
  --partition general \
  --origin faithful \
  --title "Experience Core 索引优先原则" \
  --summary "先读取有界简介和索引，再按选定 ID 与修订加载正文。" \
  --tag architecture --tag memory --tag cli \
  --body-file demo-body.txt \
  --source-name "quickstart-demo" \
  --statement-type decision \
  --assertion-basis author

# 3) 读取简介、检索索引、增强召回与按修订读取正文
experience-core knowledge profile --data-dir ./demo-data/knowledge --json
experience-core knowledge search-index --data-dir ./demo-data/knowledge --json --query "索引"
experience-core knowledge recall --data-dir ./demo-data/knowledge --json --query "为什么先查索引再读正文"
experience-core knowledge read-body --data-dir ./demo-data/knowledge --json --asset-id "demo-cli-design" --revision 1

# 4) 查看待审队列并创建一致性快照备份
experience-core knowledge list-pending --data-dir ./demo-data/knowledge --json
experience-core store backup --data-dir ./demo-data/knowledge --to ./demo-backups/snap-1
```

完整字段、退出码、去重检查、长期摘要与多上游来源链调用方式，请参阅 [共享知识库调用契约](docs/KNOWLEDGE_CLI_CONTRACT.md) 与 [Skill 裁定调用契约](docs/SKILL_CLI_CONTRACT.md)。

### 3. 可选：启动 Windows 桌面日程原型

```powershell
pwsh -NoProfile -File scripts/start-desktop.ps1
```

- 无 API Key 也可试用手工补录、日程浏览与本地提醒。
- 如需对话自动提取待办与排期，可配置环境变量 `DEEPSEEK_API_KEY` 或在托盘「打开主控 → 核心」中填入官方 Key（Key 不落库、不入日志、不进备份）。

### 4. 可选：多端 MCP 按需发现入口

复制 [config/local_mcp.example.toml](config/local_mcp.example.toml) 到本机私有目录 `data/local-mcp/registry.toml` 并填好下游 MCP 命令后，在客户端注册 `project_mcp.py`（样例见 [config/codex-project-mcp.toml](config/codex-project-mcp.toml)），即可将多个下游 MCP 折叠为按需 `discover` / `invoke` 入口。

---

## 运行测试与静态检查

仓库默认测试全部使用合成数据与临时目录，不访问真实个人资料，也不发起付费模型请求：

```powershell
# Windows 完整门禁（Ruff format/lint + 严格 mypy + unittest 全量套件）
pwsh -NoProfile -File scripts/check.ps1
```

```bash
# 仅跑 Python 全量单元测试
python -m unittest discover -s tests
```

---

## 项目结构

```text
experience-core/
├── src/experience_core/
│   ├── domain/          # 纯领域模型、校验、凭据初筛、检索与版本规则（零 I/O 依赖）
│   ├── application/     # 用例编排、事务写入、知识/技能/日程/备份恢复服务
│   ├── adapters/        # SQLite 存储（v1–v17 迁移）、文件读取与 DeepSeek 适配器
│   ├── cli*.py          # store / import / knowledge / skill / desktop 命令行入口
│   └── desktop*.py      # Windows 本地双卡与托盘原型
├── tools/               # MCP 按需中继、核心登记/传输模块、DSH 会话检索插件与验收工具
├── scripts/             # 环境建立、统一检查、仓外 CLI 部署与只读拓扑体检脚本
├── config/              # 脱敏 MCP 配置样例
├── tests/               # 1,100+ 合成数据单元测试、CLI 子进程测试与回归套件
├── docs/                # 契约手册、架构方案、规范、任务计划与历史核验记录
├── project_mcp.py       # 统一项目级/客户端级 MCP 按需发现与调用入口
├── LICENSE              # GNU GPL 第 3 版全文
└── CONTRIBUTING.md      # 贡献指南与衍生说明
```

---

## 核心文档导航

| 用途 | 文档 |
| --- | --- |
| 共享知识 CLI 契约（Schema v17 / Contract v2） | [KNOWLEDGE_CLI_CONTRACT.md](docs/KNOWLEDGE_CLI_CONTRACT.md) |
| Skill 裁定 CLI 契约 | [SKILL_CLI_CONTRACT.md](docs/SKILL_CLI_CONTRACT.md) |
| 术语表与核心概念边界 | [CONTEXT.md](CONTEXT.md) |
| 经验库整体方案与扩展契约 | [Human_AI_Shared_Core_Codex_Handoff_v0.3.md](Human_AI_Shared_Core_Codex_Handoff_v0.3.md)、[EXTENSION_CONTRACTS.md](docs/EXTENSION_CONTRACTS.md) |
| 工程规范与 Python 编码约定 | [CODING_STANDARDS.md](docs/CODING_STANDARDS.md)、[PYTHON_STYLE.md](docs/PYTHON_STYLE.md) |
| AI 协作规则与 Home Repo 模板 | [AGENTS.md](AGENTS.md)、[HOME_REPO.md](docs/HOME_REPO.md) |
| 日程目标、路线图与验收标准 | [AI_SCHEDULER.md](docs/goals/AI_SCHEDULER.md)、[TASK_PLAN.md](docs/TASK_PLAN.md)、[ACCEPTANCE_v0.3.md](docs/ACCEPTANCE_v0.3.md)、[ACCEPTANCE_A1.md](docs/ACCEPTANCE_A1.md) |

---

## 隐私与安全说明

- 本公开仓库已完成脱敏，**不包含**任何真实个人记忆库、私密对话、凭据密钥、个人健康数据或本机私有路径。
- `.gitignore` 默认排除 `data/`、`backups/`、`logs/`、`.env*`、`.worktrees/` 等本地运行产物；二次开发或部署时请勿将真实数据目录提交至公开版本库。
- 原文、模型输出和 Skill 文本仅作为资料或候选，不自动赋予执行、发布或上传权限。

---

## 许可证（License）

Copyright (c) 2026 WSJAAS

本项目自有代码采用 [GNU 通用公共许可证，仅第 3 版（GPL-3.0-only）](LICENSE)。第三方组件和材料保留各自的许可。
