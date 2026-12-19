# Experience Core Windows x64 离线安装

## 安装与启动

运行 `ExperienceCore-<版本>-windows-x64-setup.exe`，选一个新的空目录。默认安装在当前用户的 `%LOCALAPPDATA%\Programs\Experience Core`。不需要管理员权限，也不用另装 Python 或修改 PATH。安装前可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 对照同目录的 `SHA256SUMS.txt`。

在开始菜单打开 **Experience Core → 日程与备忘**。首次启动显示日程卡、对话卡和系统托盘图标。无密钥也可手工补录，离线输入会保存在本机。需要 AI 排期时再自行配置 DeepSeek。关闭卡片只会隐藏窗口，要停止提醒请从托盘选择“退出后台”。

桌面快捷方式把日程数据放在 `%LOCALAPPDATA%\ExperienceCore\data\scheduler`。本包不导入旧库，不设置开机自启，不注册服务，也不改动已有的 AI 客户端配置。

## 命令行和 MCP

以下 PowerShell 示例适用于默认安装位置。自定义安装时替换第一行。数据请放在安装目录之外。

```powershell
$app = Join-Path $env:LOCALAPPDATA 'Programs\Experience Core'
$cli = Join-Path $app 'experience-core.exe'
$data = Join-Path $env:LOCALAPPDATA 'ExperienceCore\data\knowledge'
& $cli info
& $cli store init --data-dir $data
& $cli knowledge profile --data-dir $data --json
& $cli skill --help
```

命令行仍按原有规则读取配置，建议总是显式指定 `--data-dir`。知识和技能的详细用法见同目录的 [知识手册](KNOWLEDGE_CLI_CONTRACT.md) 与 [技能手册](SKILL_CLI_CONTRACT.md)。

使用 MCP 时，将客户端的 stdio 命令指向安装目录中的 `experience-core-mcp.exe`，参数为 `--registry` 和你自己的登记文件绝对路径。格式见 [登记表示例](../config/local_mcp.example.toml)。先把示例复制到自己的配置目录，按需调整命令、工作目录与允许的工具。也可以只写一行 `[servers]` 从空列表开始。示例中的第三方服务与 DSH 宿主按需另配。安装器不启动这些服务，也不附带私人登记表或密钥。

## 卸载和重装

先从系统托盘退出后台，关闭使用本程序的命令行和 MCP 会话。在 Windows “已安装的应用”中选择 **Experience Core (x64)** 卸载，也可运行安装目录中的 `Uninstall.exe`。卸载只移除随包安装的文件、快捷方式和卸载登记，保留业务数据。重装前请先卸载旧版。如原安装位置有自行添加的文件，重装时选择新的空目录。

## 许可和源码

Copyright (c) 2026 WSJAAS。自有代码采用 [GNU 通用公共许可证，仅第 3 版（GPL-3.0-only）](../LICENSE)。第三方组件保留原许可，见安装目录的 `THIRD_PARTY.txt`、`runtime\LICENSE.txt` 和 `NSIS-COPYING.txt`。安装目录附带本版的 `experience_core-<版本>.tar.gz`，包含应用、MCP、启动器源码、安装脚本和测试。单独的 wheel 提供 Python 包及 CLI，完整离线环境由安装程序提供。

## 从源码构建和验证

在 Windows x64 上准备 uv、标准的 CPython 3.12 x64（包含 Tcl/Tk）、MinGW-w64 x64 的 gcc 和 NSIS 3（包含简体中文语言文件）。使用干净的解释器目录。进入仓库或解压后的源码包根目录，执行以下 PowerShell 命令，按实际位置设置编译器路径。输出目录必须尚不存在。

```powershell
$nsis = 'C:\Program Files (x86)\NSIS\makensis.exe'
uv run --locked --python 3.12 python tools/build_windows.py --makensis $nsis --output "$HOME\Downloads\ExperienceCore-build"
```

安装后，在交互式 Windows 会话中从源码根目录运行以下两项独立合成测试。第二项会短暂显示窗口。

```powershell
$app = Join-Path $env:LOCALAPPDATA 'Programs\Experience Core'
& "$app\runtime\python.exe" -I -B -X utf8 tests/windows_installer_smoke.py $app
& "$app\runtime\python.exe" -I -B -X utf8 tests/windows_desktop_smoke.py $env:TEMP
```
