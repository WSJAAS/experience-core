# GPL-3.0-only 与 Windows x64 安装包核验

2026-12-20 在 Windows 11 x64（构建 26200）验证。版本沿用 `0.1.0.dev0`，没有新建版本标签。Experience Core 自有代码使用 [GPL-3.0-only](../../LICENSE)，第三方保留各自许可。安装和复建方法见[使用说明](../WINDOWS_INSTALLER.md)。

## 候选和结果

公开版基线为 `8661889`，代码候选为 `1d97c55`。英文和中文说明、贡献指南、Agent 入口和打包元数据已改为新许可。含旧许可的三张图保留在 v0.1.0 历史目录。当前架构图由 README 中的 Mermaid 源码维护。

使用 PowerShell 7.7.0、uv 0.12.13、CPython 3.12.14 x64、MinGW-w64 GCC 16.1.0 和 NSIS 3.11。开发环境从锁文件安装在独立的用户临时目录。没有修改 Windows 完整性标签。以下是签名前的构建测试。[签名发行文件](#签名发行文件)的校验值另列。

| 检查 | 结果 |
| --- | --- |
| `uv sync --locked`，`scripts/check.ps1 -VenvPath <独立环境>` | 1,103 项 unittest 通过，零跳过，安装版 DSH Cordis 回归通过。unittest 运行 420.277 秒。最终静态复验通过 Ruff 格式、lint 和严格 mypy。 |
| `tools/build_windows.py --makensis <编译器> --output <新目录>` | 按锁文件核对依赖，在离线缓存下从 sdist 构建 wheel，再用内置运行时和两种原生入口编译安装包。 |
| 产物核验 | 源码包 92 个文件，wheel 中 66 个项目模块逐个与源码比对。两包许可均为 `GPL-3.0-only`，许可全文一致。核对 SHA-256 和安装目录中随附的源码。未带运行库数据、日志、用户登记表、私人冒烟脚本或开发虚拟环境。 |
| 干净安装 | 在新虚拟环境使用 `uv pip install --no-index --no-deps <wheel>`，仓库外执行 `info` 和 `store init`，完成 schema 17 初始化。安装程序以普通用户身份静默安装到含中文及空格的独立目录，核对注册项、快捷方式、说明与许可，安装后共 1,660 个文件。 |
| [CLI 和 MCP](../../tests/windows_installer_smoke.py) | 只给子进程保留系统 PATH，合成中文输入提交和按修订读回、备份、恢复后再读回均一致。缺修订返回退出码 2 和 `INVALID_INPUT`。用临时登记表完成 MCP 初始化、列工具和发现合成服务。 |
| [桌面测试](../../tests/windows_desktop_smoke.py) | 安装版解释器在仓库外加载应用。实测双卡显示、离线提交、隐藏、托盘恢复、正常退出、重新打开数据库核对原文和停止事件。另取已安装快捷方式的目标和参数，仅替换为临时库，启动 pythonw，读到 `desktop_tray_started`，结束该测试进程。 |
| 卸载和保留数据 | 重复安装返回 2，运行中卸载返回 3。退出后再次卸载，程序、开始菜单入口和卸载登记消失，放在安装目录内的额外合成数据库仍可读。 |

全套检查启动后，安装器补充了文件锁错误处理并收窄源码清单。最终代码另跑静态检查、24 项工程测试、打包与安装验证。未执行个人记忆全量冒烟、实际模型调用、远端发布或正式运行链切换。本轮仅覆盖 Windows 安装交付，不代表完整 A1 或 S1 验收。

## 签名前的文件校验

```text
3f532306af53cd2cf08544608e8b1f4d2b6f063c9b288374a886ad9e8bbe9121  ExperienceCore-0.1.0.dev0-windows-x64-setup.exe
aad9e7e518659a295ca83208c8845fb081c7488acc6d72c3f3429f8255a8a63a  experience_core-0.1.0.dev0-py3-none-any.whl
da5c0b68545aa02ba4073eff623b8e318071cb44f56eefcca73c6c07e8aa05ec  experience_core-0.1.0.dev0.tar.gz
```

## 签名发行文件

2026-12-20 对上述安装器添加 SHA-256 Authenticode 签名和 DigiCert RFC 3161 时间戳。签名使用项目自签名证书。Windows 默认不信任此证书，可能显示未知发布者。无需将证书导入系统信任库。时间戳服务不认证发布者身份。

签名后用 LIEF 核验签名、签名证书和 PE 内容摘要，确认与原始构建对应。再次从签名包安装，验证桌面、离线输入、CLI、备份恢复和 MCP，并完成卸载。wheel 和源码包未改动。

[下载 GPL 开发版](https://github.com/WSJAAS/experience-core/releases/tag/v0.1.0-dev.0-gpl3)。可用 PowerShell `Get-FileHash -Algorithm SHA256` 核对下列两个文件。其余文件见同一发行页的 `SHA256SUMS.txt`，清单的分离式 CMS 签名为 `SHA256SUMS.txt.p7s`。

```text
c95a232e0626caf3a8adbe6dd3c24f7bd377c2a173665bfbe13459c0bc8ef7ec  ExperienceCore-0.1.0.dev0-windows-x64-setup.exe
5b098c7d8d55e2649c37475be3177919ab687547f965fffd4ae3891c962a5de9  ExperienceCore-WSJAAS.cer
```
