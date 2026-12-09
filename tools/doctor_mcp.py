"""按 Antigravity 的 stdio 登记执行 FluxDown 只读队列体检。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from tools.core_mcp_transport import LocalMcpSession, McpRemoteError, McpTransportError


def configured_session(path: Path, cwd: Path) -> LocalMcpSession:
    settings = json.loads(path.read_bytes())
    servers = settings.get("mcpServers") if isinstance(settings, dict) else None
    if not isinstance(servers, dict):
        raise ValueError("未找到 MCP 服务配置。")
    entry = servers.get("experience_core", servers.get("fluxdown"))
    if not isinstance(entry, dict) or entry.get("disabled"):
        raise ValueError("未登记或未启用核心入口或 FluxDown 入口。")
    command, args, env = entry.get("command"), entry.get("args", []), entry.get("env", {})
    directory = entry.get("cwd", ".")
    if not (
        isinstance(command, str)
        and command
        and isinstance(directory, str)
        and isinstance(args, list)
        and all(isinstance(arg, str) for arg in args)
        and isinstance(env, dict)
        and all(isinstance(v, str) for v in env.values())
    ):
        raise ValueError("MCP 入口的启动命令、参数、目录或环境无效。")
    child_env = os.environ.copy()
    for key, value in env.items():
        child_env[key.upper() if os.name == "nt" else key] = value
    return LocalMcpSession([command, *args], cwd=str(cwd / directory), env=child_env)


async def query_queue(
    session: LocalMcpSession, tools: dict[str, dict[str, object]]
) -> dict[str, object]:
    for direct in ("fluxdown__queue_list", "queue_list"):
        if direct in tools:
            return await session.call_tool(direct, {})

    prefix = "fluxdown__" if "fluxdown__discover" in tools else ""
    discover, invoke = prefix + "discover", prefix + "invoke"
    if discover not in tools or invoke not in tools:
        raise ValueError("当前 MCP 入口没有提供 FluxDown 队列查询工具。")
    schema = tools[discover].get("inputSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    registry = isinstance(properties, dict) and "server" in properties
    criteria: dict[str, object] = {"query": "queue_list"}
    if registry:
        criteria["server"] = "fluxdown"
    reply = await session.call_tool(discover, criteria)
    content = reply.get("content")
    if reply.get("isError") or not isinstance(content, list) or not content:
        raise ValueError("FluxDown 工具发现未返回队列定义。")
    block = content[0]
    if not isinstance(block, dict) or not isinstance(block.get("text"), str):
        raise ValueError("FluxDown 工具发现缺少文本定义。")
    definition = json.loads(block["text"])
    selected = "queue_list"
    if registry:
        if not isinstance(definition, dict) or definition.get("tool") != "fluxdown__queue_list":
            raise ValueError("登记入口未选中 FluxDown 队列查询。")
        selected = definition["tool"]
        definition = definition.get("definition")
    if not (
        isinstance(definition, dict)
        and definition.get("name") == "queue_list"
        and isinstance(definition.get("inputSchema"), dict)
    ):
        raise ValueError("FluxDown 队列查询的原生工具定义无效。")
    return await session.call_tool(invoke, {"tool": selected, "arguments": {}})


async def probe(path: Path, cwd: Path) -> dict[str, object]:
    session = configured_session(path, cwd)
    async with session:
        items = await session.list_tools()
        tools = {str(item["name"]): item for item in items}
        queue = await query_queue(session, tools)
    return {
        "ok": bool(queue.get("content") and not queue.get("isError") and session.exit_code == 0),
        "server": session.server_info,
        "tool_count": len(tools),
        "exit_code": session.exit_code,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        result = asyncio.run(probe(args.config, args.cwd))
    except McpRemoteError as exc:
        result = {"ok": False, "error": f"MCP 服务返回错误（{exc.code}）。"}
    except OSError:
        result = {"ok": False, "error": "无法读取配置或启动本机 MCP 入口。"}
    except (ValueError, McpTransportError) as exc:
        result = {"ok": False, "error": str(exc)}
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
