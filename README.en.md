# Experience Core

[![GPL-3.0-only](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)
[![Zero Runtime Deps](https://img.shields.io/badge/Runtime%20Dependencies-0%20(Stdlib%20%2B%20SQLite)-2ea44f.svg)](pyproject.toml)
[![Tests](https://img.shields.io/badge/Synthetic%20Unit%20Tests-1%2C103-0f766e.svg)](tests/)

[简体中文](README.md) | **English** | **For AI Agents**: [`llms.txt`](llms.txt) · [Agent Integration Guide](docs/AGENT_INTEGRATION.md)

**Local-first shared memory, knowledge governance, skill review, and on-demand MCP core for humans and multiple AI agents.**

**Experience Core** is a local-first memory and knowledge core built purely with the **Python 3.12+ standard library and SQLite (zero third-party runtime dependencies)**. Instead of letting preferences, project decisions, lessons learned, skills, and source provenance scatter across isolated AI tools, Experience Core consolidates them into a single auditable, rollback-safe, budget-bounded SQLite data root shared across multiple agents (Codex, Claude, DSH, OpenCode, Antigravity, etc.) via a structured JSON CLI contract—alongside an on-demand local MCP tool relay and an optional Windows desktop scheduler prototype.

> Experience Core's own code is licensed under [GPL-3.0-only](LICENSE). Issues and pull requests are welcome. See the [contribution guide](CONTRIBUTING.md).

---

## Architecture Overview

```mermaid
flowchart TB
    agent["AI clients"] --> cli["Shared CLI · JSON contract v2"]
    human["User"] --> cli
    human --> desktop["Windows scheduler and notes"]
    cli --> knowledge["Knowledge and skills · index, revisions, review"]
    desktop --> schedule["Local scheduling and reminders"]
    knowledge --> storage["Storage and audit · SQLite + source files"]
    schedule --> storage
    agent --> relay["MCP relay · per-client permissions"]
    relay --> tools["Registered local services"]
```

---

## Why Experience Core?

- **No vendor lock-in for agent memory**: Different AI clients trap memory inside separate silos. Experience Core gives every agent one local SQLite source of truth and a structured JSON CLI (**Schema v17 / Contract v2**).
- **Index-first, strict context budget**: Agents read bounded `profile` summaries and `search-index` / `recall` results (default **8 KiB** budget) first, then load full bodies only for selected `(asset_id, revision)` pairs—keeping context windows clean.
- **Write-before-governance & truthfulness boundaries**:
  - Clean separation between `personal` (user background/preferences) and `general` (project/domain knowledge) partitions.
  - **Faithful, conflict-free** knowledge publishes directly; **corrections, new inferences, and Skill changes** always enter a pending review queue and never silently overwrite formal state.
  - Explicit separation of **published** vs. **verified** status, multi-upstream provenance (`source_upstream`) with invalidation impact propagation (`affected`), and non-destructive `retire`/`restore` history.
- **Zero third-party runtime dependencies & durability first**: Pure Python 3.12+ stdlib + SQLite WAL with transactional write coordination, idempotency keys, suspected-credential screening, consistent snapshot backups, and isolated-directory restore verification.

---

## Core Modules

| Module | Entrypoint / Location | Current Capabilities & Status |
| --- | --- | --- |
| **Shared Memory & Knowledge CLI** | `experience-core knowledge` ([Contract](docs/KNOWLEDGE_CLI_CONTRACT.md)) | **Ready (Schema v17)**: `profile`, `search-index`, `recall` (synonyms, negation, exact fields, time windows), `match-duplicates`, `read-body`, `formal-text`, `submit`, `review`, `retire`/`restore`, `retag`, on-demand summaries (`summary-*`), and multi-upstream provenance (`register-source`, `link-upstream`, `source-upstreams`, `affected`, `invalidate-source`). |
| **Skill Governance CLI** | `experience-core skill` ([Contract](docs/SKILL_CLI_CONTRACT.md)) | **Ready**: Pending skill submission, formal-baseline consistency gate, approve/reject/branch review rulings, and revision history. |
| **Durable Storage & Import Base** | `experience-core store` / `import` | **Ready**: Append-only v1–v17 migrations, atomic writes with audit trail, idempotency checks, suspected-secret quarantine, consistent snapshot backup, and isolated restore integrity verification. |
| **On-Demand MCP Tool Relay** | [project_mcp.py](project_mcp.py), [tools/agent_mcp_relay.py](tools/agent_mcp_relay.py), [tools/dsh_mcp_search.mjs](tools/dsh_mcp_search.mjs) | **Ready**: Collapses large local stdio MCP tool catalogs into lightweight `discover` / `invoke` entrypoints to cut first-turn token overhead, with per-client allowlist isolation. Example configs in [config/](config/). |
| **Out-of-Tree Deploy & Doctor** | [scripts/deploy-shared-cli.ps1](scripts/deploy-shared-cli.ps1), [scripts/doctor.ps1](scripts/doctor.ps1) | **Ready (Windows)**: Commit-pinned non-editable CLI builds, replica migration rehearsal, automatic rollback on failure, and read-only topology checks. |
| **Windows Desktop Scheduler Prototype** | `experience-core desktop` / [scripts/start-desktop.ps1](scripts/start-desktop.ps1) | **Prototype (Windows)**: Dual-card UI, system-tray host, offline manual entry, or optional DeepSeek API extraction and local reminders. Android client, cloud sync, and health modules remain planned (see [TASK_PLAN.md](docs/TASK_PLAN.md)). |

---

## Quick Start

Windows users can use the [Windows x64 offline installer](docs/WINDOWS_INSTALLER.md).

### 1. Install from Source

Requires **Python 3.12+** (zero third-party runtime packages; [uv](https://docs.astral.sh/uv/) is recommended for reproducing pinned dev tools).

```bash
# Option A: Standard editable install via pip (0 runtime deps)
python -m venv .venv
# Windows: .\.venv\Scripts\activate
# macOS / Linux: source .venv/bin/activate
pip install --no-build-isolation -e .

# Option B: One-command locked Windows dev setup (uv + PowerShell 7+)
pwsh -NoProfile -File scripts/setup-env.ps1
```

### 2. Try the Shared Memory Core (CLI)

All commands below operate on an isolated demo folder (`./demo-data/knowledge`) and never touch personal data:

```bash
# 1) Initialize a fresh knowledge store and inspect status
experience-core store init --data-dir ./demo-data/knowledge
experience-core store status --data-dir ./demo-data/knowledge

# 2) Write the body to a UTF-8 file (keeps body text out of shell history) and submit a faithful entry
printf '%s\n' "Experience Core returns bounded profiles and index hits within an 8 KiB budget and loads full bodies on demand." > demo-body.txt

experience-core knowledge submit \
  --data-dir ./demo-data/knowledge --json \
  --asset-id "demo-cli-design" \
  --partition general \
  --origin faithful \
  --title "Index-first retrieval principle" \
  --summary "Query bounded profiles and indices first; load full text only for selected IDs and revisions." \
  --tag architecture --tag memory --tag cli \
  --body-file demo-body.txt \
  --source-name "quickstart-demo" \
  --statement-type decision \
  --assertion-basis author

# 3) Query profile, index, recall, and exact revision body
experience-core knowledge profile --data-dir ./demo-data/knowledge --json
experience-core knowledge search-index --data-dir ./demo-data/knowledge --json --query "index"
experience-core knowledge recall --data-dir ./demo-data/knowledge --json --query "why query index before body"
experience-core knowledge read-body --data-dir ./demo-data/knowledge --json --asset-id "demo-cli-design" --revision 1

# 4) Inspect the pending review queue and create a consistent snapshot backup
experience-core knowledge list-pending --data-dir ./demo-data/knowledge --json
experience-core store backup --data-dir ./demo-data/knowledge --to ./demo-backups/snap-1
```

See [docs/KNOWLEDGE_CLI_CONTRACT.md](docs/KNOWLEDGE_CLI_CONTRACT.md) and [docs/SKILL_CLI_CONTRACT.md](docs/SKILL_CLI_CONTRACT.md) for complete JSON schemas, exit codes, deduplication, summaries, and multi-upstream provenance commands.

### 3. Optional: On-Demand MCP Relay Across Agents

Copy [config/local_mcp.example.toml](config/local_mcp.example.toml) to your local private directory `data/local-mcp/registry.toml`, register your downstream stdio MCP commands, and point your AI client to `project_mcp.py` (see [config/codex-project-mcp.toml](config/codex-project-mcp.toml)). Your client then sees a minimal `discover` / `invoke` surface instead of hundreds of upfront tool schemas.

### 4. Optional: Windows Desktop Scheduler Prototype

```powershell
pwsh -NoProfile -File scripts/start-desktop.ps1
```

Works offline without an API key via manual entry and local reminders. For natural-language extraction, configure `DEEPSEEK_API_KEY` or enter it via the tray settings (keys are never stored in SQLite, logs, or backups).

---

## Testing & Static Checks

All default tests run on synthetic fixtures and temporary directories—zero personal data, zero paid API calls:

```bash
# Run the full Python unit test suite (1,103 tests)
python -m unittest discover -s tests
```

```powershell
# Full Windows quality gate (Ruff format/lint + strict mypy + unittest)
pwsh -NoProfile -File scripts/check.ps1
```

---

## Project Layout

```text
experience-core/
├── src/experience_core/
│   ├── domain/          # Pure domain rules, secret screening, ranking & invariants (zero I/O)
│   ├── application/     # Use cases, WriteCoordinator, knowledge/skill/schedule/backup services
│   ├── adapters/        # SQLite storage (v1–v17 migrations), file store & optional DeepSeek client
│   ├── cli*.py          # store / import / knowledge / skill / desktop CLI entrypoints
│   └── desktop*.py      # Windows dual-card & tray prototype
├── tools/               # On-demand MCP relay, registry/transport helpers & acceptance tools
├── scripts/             # Setup, quality gate, out-of-tree CLI deployment & read-only doctor
├── config/              # Sanitized MCP configuration examples
├── tests/               # 1,103 synthetic unit tests, CLI subprocess & regression suites
├── docs/                # Contracts, architecture docs, standards, task plan & assets
├── project_mcp.py       # Unified client/project MCP discover & invoke gateway
├── LICENSE              # Full text of GNU GPL version 3
└── CONTRIBUTING.md      # Contribution guide
```

---

## Documentation Index

*(Detailed design & contract docs are currently maintained primarily in Chinese alongside structured JSON/CLI examples.)*

| Topic | Documents |
| --- | --- |
| Knowledge CLI Contract (Schema v17 / Contract v2) | [KNOWLEDGE_CLI_CONTRACT.md](docs/KNOWLEDGE_CLI_CONTRACT.md) |
| Skill Review CLI Contract | [SKILL_CLI_CONTRACT.md](docs/SKILL_CLI_CONTRACT.md) |
| Domain Glossary & Boundaries | [CONTEXT.md](CONTEXT.md) |
| Architecture Spec & Extension Contracts | [Human_AI_Shared_Core_Codex_Handoff_v0.3.md](Human_AI_Shared_Core_Codex_Handoff_v0.3.md), [EXTENSION_CONTRACTS.md](docs/EXTENSION_CONTRACTS.md) |
| Engineering & Python Style Standards | [CODING_STANDARDS.md](docs/CODING_STANDARDS.md), [PYTHON_STYLE.md](docs/PYTHON_STYLE.md) |
| AI Collaboration Rules & Home Repo Pattern | [AGENTS.md](AGENTS.md), [HOME_REPO.md](docs/HOME_REPO.md) |
| Roadmap & Acceptance Criteria | [AI_SCHEDULER.md](docs/goals/AI_SCHEDULER.md), [TASK_PLAN.md](docs/TASK_PLAN.md), [ACCEPTANCE_v0.3.md](docs/ACCEPTANCE_v0.3.md), [ACCEPTANCE_A1.md](docs/ACCEPTANCE_A1.md) |

---

## Privacy & Security

- This public repository is **privacy-sanitized**: it contains no real personal memory databases, private conversations, credentials, personal health records, or local machine paths.
- `.gitignore` excludes `data/`, `backups/`, `logs/`, `.env*`, and `.worktrees/` by default.
- Raw sources, model outputs, and Skill documents are strictly treated as data or review candidates—never as implicit permissions to execute, publish, or upload.

---

## License

Copyright (c) 2026 WSJAAS

Experience Core's own code is licensed under the [GNU General Public License, version 3 only (GPL-3.0-only)](LICENSE). Third-party components and materials retain their original licenses.
