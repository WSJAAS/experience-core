"""维护按需启动的下游 stdio MCP 工具会话。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Self

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
# asyncio 默认单行 64 KiB，SolidWorks 的一页 schema 已超过该大小。
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
SHUTDOWN_TIMEOUT = 2.0
DEFAULT_ENV = (
    "APPDATA HOMEDRIVE HOMEPATH LOCALAPPDATA PATH PATHEXT PROCESSOR_ARCHITECTURE "
    "SYSTEMDRIVE SYSTEMROOT TEMP TMP USERNAME USERPROFILE".split()
    if os.name == "nt"
    else ["HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER"]
)


def default_environment() -> dict[str, str]:
    """返回运行本地 MCP 所需的系统环境，供登记项叠加自己的变量。"""
    return {name: os.environ[name] for name in DEFAULT_ENV if name in os.environ}


class McpTransportError(RuntimeError):
    """连接、超时或协议格式错误。"""


class McpRemoteError(RuntimeError):
    """下游返回的 JSON-RPC 错误。工具执行结果中的 isError 仍由调用方读取。"""

    def __init__(self, code: int, message: str, data: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class LocalMcpSession:
    """一个已登记命令的串行 stdio 会话。关闭后必须显式创建新会话。

    env 是完整的子进程环境。省略时沿用 MCP SDK 的系统变量白名单。
    timeout 是初始化、单次工具调用或完整目录分页的各自时限（秒）。
    """

    def __init__(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 120.0,
        startup_timeout: float | None = None,
    ) -> None:
        if not command or timeout <= 0:
            raise ValueError("需要启动命令和正数超时。")
        self._command = list(command)
        self._cwd = cwd
        self._env = default_environment() if env is None else dict(env)
        self._timeout = timeout
        self._startup_timeout = timeout if startup_timeout is None else startup_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        self._closed = False
        self.server_info: dict[str, object] | None = None
        self.exit_code: int | None = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def start(self) -> None:
        """创建直接子进程，协商 MCP 版本并发送 initialized。重复调用复用会话。"""
        async with self._operation(self._startup_timeout):
            if self._process is not None:
                return
            self._process = await asyncio.create_subprocess_exec(
                *self._command,
                cwd=self._cwd,
                env=self._env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=MAX_MESSAGE_BYTES,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            try:
                reply = await self._request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOLS[0],
                        "capabilities": {},
                        "clientInfo": {"name": "experience-core", "version": "1"},
                    },
                )
            except McpRemoteError:
                await self._shutdown()
                raise
            if reply.get("protocolVersion") not in PROTOCOLS:
                raise McpTransportError("下游返回了不支持的 MCP 版本。")
            info = reply.get("serverInfo")
            if isinstance(info, dict):
                self.server_info = dict(info)
            await self._write({"method": "notifications/initialized"})

    async def list_tools(self) -> list[dict[str, object]]:
        """在当前会话中获取所有分页的完整工具定义。"""
        async with self._operation():
            tools = []
            seen = set()
            params: dict[str, object] = {}
            while True:
                page = await self._request("tools/list", params)
                entries = page.get("tools")
                if not isinstance(entries, list):
                    raise McpTransportError("下游工具目录缺少 tools 列表。")
                for entry in entries:
                    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                        raise McpTransportError("下游工具定义无效。")
                    tools.append(dict(entry))
                cursor = page.get("nextCursor")
                if cursor is None:
                    return tools
                if not isinstance(cursor, str) or cursor in seen:
                    raise McpTransportError("下游分页游标无效或重复。")
                seen.add(cursor)
                params = {"cursor": cursor}

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        meta: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """一次发送工具调用，保留 content、structuredContent、isError 与扩展字段。"""
        params: dict[str, object] = {"name": name, "arguments": arguments}
        if meta is not None:
            params["_meta"] = meta
        return await self.request("tools/call", params)

    async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        """在本连接转发一个已由上层按目录授权的请求。"""
        async with self._operation():
            return await self._request(method, params)

    @asynccontextmanager
    async def _operation(self, timeout: float | None = None) -> AsyncIterator[None]:
        async with self._lock:
            if self._closed:
                raise McpTransportError("下游会话已关闭。")
            try:
                async with asyncio.timeout(self._timeout if timeout is None else timeout):
                    yield
            except TimeoutError as exc:
                await self._shutdown()
                raise McpTransportError("等待下游超时，已关闭会话；调用结果未知。") from exc
            except (OSError, ValueError) as exc:
                await self._shutdown()
                raise McpTransportError("下游 stdio 连接或消息格式无效。") from exc
            except (McpTransportError, asyncio.CancelledError):
                await self._shutdown()
                raise

    async def _write(self, message: dict[str, object]) -> None:
        if self._process is None or self._process.stdin is None:
            raise McpTransportError("下游会话尚未初始化。")
        data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, allow_nan=False)
        self._process.stdin.write(data.encode("utf-8") + b"\n")
        await self._process.stdin.drain()

    async def _request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        self._next_id += 1
        request_id = self._next_id
        await self._write({"id": request_id, "method": method, "params": params})
        assert self._process is not None and self._process.stdout is not None
        while True:
            line = await self._process.stdout.readline()
            if not line:
                raise McpTransportError("下游连接中断，调用结果未知。")
            msg: object = json.loads(line.decode("utf-8"))
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise McpTransportError("下游消息不符合 JSON-RPC 2.0。")
            if "method" in msg:
                if "id" in msg:
                    response: dict[str, object] = {"id": msg["id"]}
                    if msg["method"] == "ping":
                        response["result"] = {}
                    else:
                        response["error"] = {"code": -32601, "message": "Method not found"}
                    await self._write(response)
                continue
            if type(msg.get("id")) is not int or msg["id"] != request_id:
                raise McpTransportError("下游响应编号与请求不一致。")
            if "error" in msg:
                error = msg["error"]
                if (
                    not isinstance(error, dict)
                    or type(error.get("code")) is not int
                    or not isinstance(error.get("message"), str)
                ):
                    raise McpTransportError("下游 JSON-RPC 错误格式无效。")
                raise McpRemoteError(error["code"], error["message"], error.get("data"))
            result = msg.get("result")
            if not isinstance(result, dict):
                raise McpTransportError("下游响应缺少有效的 result。")
            return dict(result)

    async def close(self) -> None:
        """关闭 stdin 让下游退出，超时后终止登记的子进程。"""
        async with self._lock:
            await self._shutdown()

    async def _shutdown(self) -> None:
        self._closed = True
        process, self._process = self._process, None
        if process is None:
            return
        assert process.stdin is not None
        process.stdin.close()
        try:
            await self._wait_for_exit(process)
        except TimeoutError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                await self._wait_for_exit(process)
            except TimeoutError as exc:
                raise McpTransportError(
                    "下游关闭超时，可能仍有进程持有管道；调用结果未知。"
                ) from exc
        finally:
            self.exit_code = process.returncode

    @staticmethod
    async def _wait_for_exit(process: asyncio.subprocess.Process) -> None:
        # 丢弃关闭阶段的尾部输出，避免子进程因 stdout 写满而无法退出。
        assert process.stdout is not None
        async with asyncio.timeout(SHUTDOWN_TIMEOUT):
            while await process.stdout.read(65536):
                pass
            await process.wait()
