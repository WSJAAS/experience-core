"""按 Agent 的原生工具清单发布 MCP 定义，启动参数与允许范围从本机登记表取得。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from tools.core_mcp_registry import LocalServer
from tools.core_mcp_transport import LocalMcpSession


def open_session(server: LocalServer) -> LocalMcpSession:
    return LocalMcpSession(
        server.command,
        cwd=server.cwd,
        env=server.env,
        startup_timeout=server.startup_timeout_sec,
        timeout=server.tool_timeout_sec,
    )


def definitions(items: object, server: LocalServer) -> dict[str, dict[str, object]]:
    if not isinstance(items, list):
        raise ValueError("工具快照需要原生定义数组。")
    result = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("inputSchema"), dict):
            raise ValueError("工具缺少原生参数定义。")
        name = item.get("name")
        if not isinstance(name, str) or not name or name in result:
            raise ValueError("工具名称无效或重复。")
        if server.allowed_tools is None or name in server.allowed_tools:
            result[name] = dict(item)
    return result


def load_catalog(
    path: Path, servers: dict[str, LocalServer]
) -> dict[str, dict[str, dict[str, object]]]:
    snapshot: object = json.loads(path.read_bytes())
    if not isinstance(snapshot, dict) or set(snapshot) != set(servers):
        raise ValueError("工具快照与 Agent 登记的服务不一致，请刷新目录。")
    return {name: definitions(snapshot[name], server) for name, server in servers.items()}


async def refresh_catalog(path: Path, servers: dict[str, LocalServer]) -> None:
    catalog = {}
    for name, server in servers.items():
        async with open_session(server) as session:
            catalog[name] = list(definitions(await session.list_tools(), server).values())
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temp = Path(output.name)
    try:
        temp.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
