# 参与贡献与自由衍生（Contributing）

**Experience Core** 基于 [MIT 协议](LICENSE) 开源。你可以自由 Fork 本仓库、完成功能更新、提交 Issue / Pull Request、集成到自己的工作流中，或在遵守 MIT 版权与许可声明的前提下自由传播、推荐、分享与二次分发。

## 欢迎的贡献方向

- **共享记忆与检索增强**：中文召回质量、去重判定、摘要与来源追溯改进、多平台兼容（Linux / macOS / Windows）。
- **多端 Agent 接入**：面向更多 CLI / IDE / MCP 宿主的配置示例、适配器与工具按需发现优化。
- **桌面日程与跨端同步**：日程体验打磨、提醒通道扩展、移动端与安全同步实现。
- **文档与测试**：补充使用案例、修正边界条件缺陷与新增回归测试。

## 本地开发与验证

项目运行期零第三方依赖，开发期使用固定版本的 Ruff、mypy 与 Python 标准库 `unittest`：

```powershell
# Windows（PowerShell 7+）
pwsh -NoProfile -File scripts/setup-env.ps1
pwsh -NoProfile -File scripts/check.ps1
```

其他平台可使用 `uv` 或标准虚拟环境运行同类检查：

```bash
uv sync --locked
uv run ruff format --check src tests project_mcp.py
uv run ruff check src tests project_mcp.py
uv run mypy --explicit-package-bases src tests
uv run python -m unittest discover -s tests
```

详细工程约定见 [工程规范](docs/CODING_STANDARDS.md) 与 [Python 语言规范](docs/PYTHON_STYLE.md)。

## 提交前检查清单

1. **严格隐私脱敏**：切勿提交个人真实记忆数据、API Key、凭据、本机用户名/主机名、私人盘符路径或私有备份文件。
2. **保持测试覆盖**：行为修改或缺陷修复请附带合成数据驱动的单元测试/回归测试，默认测试不得依赖外部网络或真实私人数据。
3. **清晰说明验证范围**：在 PR 描述中写明改动目的、实际运行过的检查命令及未覆盖范围。

## Fork、更新与自由推广

- **Fork 与持续更新**：可以直接 Fork 并按需长期维护独立分支，也欢迎将通用改进通过 Pull Request 合回上游。
- **自由分享与推广**：欢迎撰写教程、评测、视频、整合包、模板或推荐给其他开发者与社区使用，无需另行申请授权，只需在衍生分发中保留 `LICENSE` 中的版权与 MIT 许可声明即可。
