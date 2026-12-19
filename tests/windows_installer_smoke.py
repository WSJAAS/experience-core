"""在仓库外用合成数据验证 Windows 安装版 CLI 与 MCP，不连接任何后端。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def run(cwd: Path, *command: Path | str, stdin: str = "", expected_code: int = 0) -> str:
    # 不继承开发环境、个人配置和凭据，确保安装版自行找到 Python、DLL 和模块。
    windows = os.environ["SystemRoot"]
    result = subprocess.run(
        command,
        cwd=cwd,
        env={
            "SystemRoot": windows,
            "PATH": str(Path(windows) / "System32"),
            "TEMP": str(cwd),
            "TMP": str(cwd),
            "LOCALAPPDATA": str(cwd),
        },
        input=stdin,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    if result.returncode != expected_code:
        raise RuntimeError(
            f"{command[:3]} 预期退出码 {expected_code}，实际为 {result.returncode}，"
            f"stdout={result.stdout!r}，stderr={result.stderr!r}"
        )
    return result.stdout


def check_cli(cwd: Path, *program: Path | str) -> None:
    data, backup, restored = cwd / "合成 原库", cwd / "备份 快照", cwd / "恢复 副本"
    source = cwd / "中文 原文.txt"
    message = "离线测试：窗边的薄荷今天长出了两片新叶。"
    source.write_text(message, encoding="utf-8")
    if not run(cwd, *program, "info").startswith("experience-core "):
        raise RuntimeError("安装版未报告程序名与版本")
    run(cwd, *program, "store", "init", "--data-dir", data)
    record = ("--asset-id", "installer-check", "--json")
    submitted = run(
        cwd,
        *program,
        "knowledge",
        "submit",
        *record,
        "--data-dir",
        data,
        "--partition",
        "general",
        "--origin",
        "faithful",
        "--title",
        "观察 笔记",
        "--summary",
        "薄荷生长情况",
        "--source-name",
        "合成材料",
        "--body-file",
        source,
    )
    receipt = json.loads(submitted)["submit"]
    if receipt["action"] != "asset.publish" or receipt["revision"] != 1:
        raise RuntimeError("合成记录未发布为首个修订")

    read = (*program, "knowledge", "read-body", *record, "--data-dir")

    def check_body(directory: Path) -> None:
        body = json.loads(run(cwd, *read, directory, "--revision", "1"))["body"]
        if body["body"] != message or body["revision"] != 1 or body["title"] != "观察 笔记":
            raise RuntimeError(f"{directory.name} 的中文正文、修订或标题不符")

    check_body(data)
    run(cwd, *program, "store", "backup", "--data-dir", data, "--to", backup)
    restore = (*program, "store", "restore", "--data-dir", data, "--from", backup)
    run(cwd, *restore, "--to", restored)
    check_body(restored)
    invalid = run(cwd, *read, data, expected_code=2)
    if json.loads(invalid)["error"]["code"] != "INVALID_INPUT":
        raise RuntimeError("缺少修订号时未报告 INVALID_INPUT")


def check_mcp(cwd: Path, *program: Path | str) -> None:
    registry = cwd / "离线 登记.toml"
    registry.write_text(
        '[servers.demo]\ncommand = "unused.exe"\ndescription = "合成服务"\n', encoding="utf-8"
    )
    protocol = "2025-03-26"
    frames: list[dict[str, object]] = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": protocol}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "discover", "arguments": {}}},
    ]
    stdin = "".join(json.dumps({"jsonrpc": "2.0", **frame}) + "\n" for frame in frames)
    lines = run(cwd, *program, "--registry", registry, stdin=stdin).splitlines()
    replies = {msg["id"]: msg["result"] for msg in map(json.loads, lines)}
    if (
        replies[1]["protocolVersion"] != protocol
        or replies[1]["serverInfo"]["name"] != "experience-core"
    ):
        raise RuntimeError("MCP 握手信息不符")
    if {tool["name"] for tool in replies[2]["tools"]} != {"discover", "invoke"}:
        raise RuntimeError("MCP 工具目录不符")
    if json.loads(replies[3]["content"][0]["text"]) != {"servers": {"demo": "合成服务"}}:
        raise RuntimeError("MCP 未按临时登记表发现合成服务")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("用法：windows_installer_smoke.py <安装根目录>")
    install = Path(sys.argv[1]).resolve()
    with TemporaryDirectory(prefix="离线 安装测试 ") as temp:
        check_cli(Path(temp), install / "experience-core.exe")
        check_mcp(Path(temp), install / "experience-core-mcp.exe")
    print("通过：CLI 中文读写、备份恢复、错误退出码、MCP 握手、工具目录与离线发现")


if __name__ == "__main__":
    main()
