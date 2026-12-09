"""让项目通过一个 stdio MCP 入口按需发现和调用本机工具。"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import re
import stat
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing
from functools import cache
from pathlib import Path
from typing import BinaryIO

if sys.platform == "win32":
    import ctypes
    import ctypes.wintypes as wintypes
    import msvcrt

from tools.agent_mcp_relay import RpcError, encode, object_value
from tools.core_mcp_profile import definitions, load_catalog, open_session, refresh_catalog
from tools.core_mcp_registry import LocalServer, load_registry
from tools.core_mcp_resources import ResourceCatalog
from tools.core_mcp_transport import PROTOCOLS, LocalMcpSession, McpRemoteError, McpTransportError

DEFAULT_REGISTRY = Path(__file__).resolve().parent / "data" / "local-mcp" / "registry.toml"
PAGE_SIZE = 12
PUBLIC_TOOLS = [
    {
        "name": "discover",
        "description": "空参数列出本机服务。按 server 和 query（原名或关键词）查工具。单项返回完整定义，多项返回名称和下一页 offset。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "query": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "invoke",
        "description": "用 discover 选中的限定工具名及其原生参数调用本机服务。",
        "inputSchema": {
            "type": "object",
            "properties": {"tool": {"type": "string"}, "arguments": {"type": "object"}},
            "required": ["tool", "arguments"],
            "additionalProperties": False,
        },
    },
]


def as_content(value: object) -> dict[str, object]:
    return {"content": [{"type": "text", "text": encode(value).decode("utf-8")}]}


class ProjectTools:
    def __init__(
        self,
        registry: dict[str, LocalServer],
        resources: AsyncExitStack,
        native: dict[str, dict[str, dict[str, object]]] | None = None,
        instructions: str = "",
        assets: ResourceCatalog | None = None,
    ) -> None:
        self.registry = registry
        self.resources = resources
        self.backend_locks = {name: asyncio.Lock() for name in registry}
        self.sessions: dict[str, LocalMcpSession] = {}
        self.catalogs: dict[str, dict[str, dict[str, object]]] = {}
        self.selected: dict[str, tuple[str, str]] = {}
        self.native = native
        self.instructions = instructions
        self.assets = assets
        self.routes = {
            f"{server}__{name}": (server, name)
            for server, tools in (native or {}).items()
            for name in tools
        }

    async def catalog(self, server: str) -> dict[str, dict[str, object]]:
        if server not in self.catalogs:
            config = self.registry[server]
            session = open_session(config)
            async with AsyncExitStack() as starting:
                await starting.enter_async_context(session)
                try:
                    catalog = definitions(await session.list_tools(), config)
                except ValueError as exc:
                    raise McpTransportError(str(exc)) from exc
                self.resources.push_async_callback(starting.pop_all().aclose)
            self.sessions[server] = session
            self.catalogs[server] = catalog
        return self.catalogs[server]

    async def discover(self, args: dict[str, object]) -> dict[str, object]:
        if not args:
            return as_content(
                {
                    "servers": {
                        name: item.description for name, item in sorted(self.registry.items())
                    }
                }
            )
        server = args.get("server")
        query = args.get("query", "")
        offset = args.get("offset", 0)
        if (
            args.keys() - {"server", "query", "offset"}
            or not isinstance(server, str)
            or server not in self.registry
            or not isinstance(query, str)
            or type(offset) is not int
            or offset < 0
        ):
            raise RpcError(-32602, "请使用已登记的 server、文本 query 和非负整数 offset。")
        catalog = await self.catalog(server)
        term = query.strip().casefold()
        terms = term.replace("_", " ").split()
        matches = []
        for name, definition in sorted(catalog.items()):
            if term == name.casefold():
                matches = [name]
                break
            keywords = self.registry[server].keywords.get(name, "")
            haystack = f"{name} {definition.get('description', '')} {keywords}".replace(
                "_", " "
            ).casefold()
            if all(word in haystack for word in terms):
                matches.append(name)
        if len(matches) == 1 and offset == 0 and term:
            name = matches[0]
            qualified = f"{server}__{name}"
            self.selected[qualified] = (server, name)
            return as_content({"tool": qualified, "definition": catalog[name]})
        end = offset + PAGE_SIZE
        return as_content(
            {"matches": matches[offset:end], "nextOffset": end if end < len(matches) else None}
        )

    async def dispatch(self, method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "initialize":
            version = params.get("protocolVersion")
            return {
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}, **(self.assets.capabilities if self.assets else {})},
                "serverInfo": {"name": "experience-core", "version": "1"},
                **({"instructions": self.instructions} if self.instructions else {}),
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            if self.native is not None:
                return {
                    "tools": [
                        {**self.native[server][name], "name": alias}
                        for alias, (server, name) in self.routes.items()
                    ]
                }
            return {"tools": PUBLIC_TOOLS}
        if self.assets is not None and method.startswith(("resources/", "prompts/")):
            return await self.assets.dispatch(method, params, self.asset_request)
        if method != "tools/call":
            raise RpcError(-32601, "不支持的 MCP 方法。")
        name = params.get("name")
        args = object_value(params.get("arguments", {}))
        if self.native is not None:
            if not isinstance(name, str) or name not in self.routes:
                raise RpcError(-32602, "当前 Agent 未登记此工具。")
            server, native = self.routes[name]
            return await self.call(server, native, args, params)
        if name == "discover":
            return await self.discover(args)
        if name != "invoke" or set(args) != {"tool", "arguments"}:
            raise RpcError(-32602, "请按 discover 或 invoke 的定义调用。")
        tool = args["tool"]
        if not isinstance(tool, str) or tool not in self.selected:
            raise RpcError(-32602, "请先通过 discover 在本连接选中工具。")
        server, native = self.selected[tool]
        arguments = object_value(args["arguments"])
        return await self.call(server, native, arguments, params)

    async def call(
        self, server: str, native: str, arguments: dict[str, object], params: dict[str, object]
    ) -> dict[str, object]:
        meta = object_value(params["_meta"]) if "_meta" in params else None
        downstream: dict[str, object] = {"name": native, "arguments": arguments}
        if meta is not None:
            downstream["_meta"] = meta
        return await self.asset_request(server, "tools/call", downstream)

    async def asset_request(
        self, server: str, method: str, params: dict[str, object]
    ) -> dict[str, object]:
        async with self.backend_locks[server]:
            catalog = await self.catalog(server)
            if self.native is not None and method == "tools/call":
                name = str(params["name"])
                if catalog.get(name) != self.native[server][name]:
                    raise RpcError(-32602, "原生定义已经变化，请刷新此 Agent 的目录并重新连接。")
            try:
                return await self.sessions[server].request(method, params)
            except (McpTransportError, asyncio.CancelledError):
                # 此次调用可能已经执行。下次重新连接，不重放请求。
                self.sessions.pop(server)
                self.catalogs.pop(server)
                self.selected = {k: v for k, v in self.selected.items() if v[0] != server}
                raise


class _ClientOutputError(OSError):
    """当前 stdio 客户端已无法接收回复。"""


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("JSON 数值超出有限范围。")
    return value


if sys.platform == "win32":
    _WIN32_PIPE_EOF_ERRORS = frozenset({109, 233})  # ERROR_BROKEN_PIPE / ERROR_PIPE_NOT_CONNECTED

    @cache
    def _win32_kernel32() -> ctypes.WinDLL:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.PeekNamedPipe.restype = wintypes.BOOL
        return kernel32

    def _win32_pipe_available(fd: int) -> int | None:
        """用仅需 GENERIC_READ 的 PeekNamedPipe 探测管道可读字节数；对端关闭且无余量时返回 None。"""
        available = wintypes.DWORD(0)
        ok = bool(
            _win32_kernel32().PeekNamedPipe(
                msvcrt.get_osfhandle(fd),
                None,
                0,
                None,
                ctypes.byref(available),
                None,
            )
        )
        if ok:
            return int(available.value)
        error = ctypes.get_last_error()
        if error in _WIN32_PIPE_EOF_ERRORS:
            return None
        raise ctypes.WinError(error)


async def _pipe_chunks(fd: int, active: set[asyncio.Task[None]]) -> AsyncGenerator[bytes, None]:
    if sys.platform == "win32":
        while True:
            if active:
                # Windows 只读命名管道（如 Tokio/Codex 子进程 stdin）缺少 FILE_WRITE_ATTRIBUTES，
                # os.set_blocking 会触发 WinError 5；改用仅需 GENERIC_READ 的 PeekNamedPipe 探测可读量。
                available = _win32_pipe_available(fd)
                if available is None:
                    return
                if available == 0:
                    await asyncio.wait(active, timeout=0.05, return_when=asyncio.FIRST_COMPLETED)
                    continue
                chunk = os.read(fd, min(available, 65536))
            else:
                chunk = await asyncio.to_thread(os.read, fd, 65536)
            if not chunk:
                return
            yield chunk
    else:
        blocking = os.get_blocking(fd)
        current_blocking = blocking
        try:
            while True:
                want_blocking = not active
                if want_blocking != current_blocking:
                    os.set_blocking(fd, want_blocking)
                    current_blocking = want_blocking
                if active:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        await asyncio.wait(
                            active, timeout=0.05, return_when=asyncio.FIRST_COMPLETED
                        )
                        continue
                else:
                    chunk = await asyncio.to_thread(os.read, fd, 65536)
                if not chunk:
                    return
                yield chunk
        finally:
            if current_blocking != blocking:
                os.set_blocking(fd, blocking)


async def _request_lines(
    source: BinaryIO, active: set[asyncio.Task[None]]
) -> AsyncGenerator[bytes, None]:
    try:
        fd = source.fileno()
    except io.UnsupportedOperation:
        fd = -1
    if fd < 0 or not stat.S_ISFIFO(os.fstat(fd).st_mode):
        while line := await asyncio.to_thread(source.readline):
            yield line
        return

    # 无在途回复时阻塞等输入；有回复时必须能在客户端输出关闭后取消读取。
    partial = bytearray()
    async with aclosing(_pipe_chunks(fd, active)) as chunks:
        async for chunk in chunks:
            *lines, tail = chunk.split(b"\n")
            for line in lines:
                partial.extend(line)
                yield bytes(partial)
                partial.clear()
            partial.extend(tail)
            if active:
                await asyncio.sleep(0)
    if partial:
        yield bytes(partial)


async def serve(
    registry: dict[str, LocalServer],
    source: BinaryIO,
    output: BinaryIO,
    native: dict[str, dict[str, dict[str, object]]] | None = None,
    instructions: str = "",
    assets: ResourceCatalog | None = None,
) -> None:
    async with AsyncExitStack() as resources:
        tools = ProjectTools(registry, resources, native, instructions, assets)

        async def respond(line: bytes) -> None:
            rpc_id: object = None
            try:
                try:
                    request = object_value(
                        json.loads(line, parse_constant=_finite_number, parse_float=_finite_number)
                    )
                except (UnicodeError, ValueError) as exc:
                    raise RpcError(-32700, "无效的 JSON。") from exc
                method = request.get("method")
                rpc_id = request.get("id")
                if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
                    raise RpcError(-32600, "无效的 JSON-RPC 请求。")
                if "id" not in request:
                    return
                params = object_value(request.get("params", {}))
                answer: dict[str, object] = {"result": await tools.dispatch(method, params)}
            except McpRemoteError as exc:
                error: dict[str, object] = {"code": exc.code, "message": str(exc)}
                if exc.data is not None:
                    error["data"] = exc.data
                answer = {"error": error}
            except RpcError as exc:
                answer = {"error": {"code": exc.code, "message": str(exc)}}
            except McpTransportError as exc:
                answer = {"error": {"code": -32000, "message": str(exc)}}
            frame = encode({"jsonrpc": "2.0", "id": rpc_id, **answer}) + b"\n"
            try:
                output.write(frame)
                output.flush()
            except OSError as exc:
                raise _ClientOutputError("客户端输出已中断。") from exc

        active: set[asyncio.Task[None]] = set()
        try:
            async with (
                asyncio.TaskGroup() as pending,
                aclosing(_request_lines(source, active)) as lines,
            ):
                async for line in lines:
                    if native is None:
                        await respond(line)
                    else:
                        # 各后端独立处理，长时间 CAD 或图像操作不阻塞其他服务。
                        task = pending.create_task(respond(line))
                        active.add(task)
                        task.add_done_callback(active.discard)
        except* _ClientOutputError:
            raise _ClientOutputError("客户端输出已中断。") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--profile", help="读取核心 profiles 目录中该 Agent 的原生工具权限和目录")
    parser.add_argument(
        "--refresh-catalog", action="store_true", help="重新取该 profile 的原生工具定义"
    )
    args = parser.parse_args()
    native = None
    instructions = ""
    assets = None
    try:
        path = args.registry
        if args.profile:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", args.profile):
                raise ValueError("Agent profile 名称无效。")
            path = path.parent / "profiles" / (args.profile + ".toml")
        shared = path.parent / "backends.toml"
        servers = load_registry(path, backends=shared if args.profile and shared.exists() else None)
        if args.profile:
            catalog = path.with_suffix(".catalog.json")
            if args.refresh_catalog:
                asyncio.run(refresh_catalog(catalog, servers))
                sys.exit(0)
            native = load_catalog(catalog, servers)
            assets = ResourceCatalog.load(path.with_suffix(".resources.json"), servers)
            guide = path.with_suffix(".instructions.json")
            if guide.is_file():
                notes = object_value(json.loads(guide.read_bytes()))
                if notes.keys() - servers.keys() or not all(
                    isinstance(value, str) for value in notes.values()
                ):
                    raise ValueError("服务说明与登记表不一致。")
                instructions = "\n\n".join(f"[{key}] {value}" for key, value in notes.items())
        elif args.refresh_catalog:
            parser.error("--refresh-catalog 需要 --profile")
    except (OSError, ValueError, RpcError, McpTransportError, McpRemoteError) as error:
        parser.exit(2, f"无法读取本机 MCP 登记：{error}\n")
    try:
        asyncio.run(
            serve(servers, sys.stdin.buffer, sys.stdout.buffer, native, instructions, assets)
        )
    except _ClientOutputError as exc:
        # Python 退出时会再次刷新 stdout；它已无法交付的数据由上述错误报告。
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        parser.exit(1, f"{exc}\n")
    except McpTransportError as exc:
        parser.exit(1, f"关闭本机 MCP 服务失败：{exc}\n")
