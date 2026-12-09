"""人机核心的本机 stdio MCP 入口。按需呈现 FluxDown 原生工具及参数。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from http.client import HTTPException, HTTPMessage
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, TYPE_CHECKING, BinaryIO

if TYPE_CHECKING or __package__:
    from tools.ai_download import DownloadError, FluxDown
else:
    from ai_download import DownloadError, FluxDown

CATALOG_FILE = Path(__file__).with_name("fluxdown_tools.json")
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
ALIASES = {
    "download_add": "添加下载 新建下载 新建任务 下载文件 磁力 种子",
    "download_list": "下载列表 下载状态 下载进度 任务列表 查看下载 下载队列 列出下载",
    "download_get": "下载详情 任务详情 单个任务",
    "download_pause": "暂停下载 暂停任务",
    "download_resume": "继续下载 恢复下载 恢复任务",
    "download_pause_all": "全部暂停 暂停全部 暂停所有",
    "download_resume_all": "全部恢复 恢复全部 恢复所有",
    "download_remove": "删除下载 移除下载 删除任务",
    "queue_list": "队列列表 命名队列 队列设置",
    "rss_list": "订阅列表 订阅状态",
    "rss_add": "添加订阅 新增订阅",
    "rss_remove": "移除订阅 删除订阅",
}
PUBLIC_TOOLS = [
    {
        "name": "discover",
        "description": "查找 FluxDown 下载、任务、队列、RSS 订阅工具。用中文关键词或原名查询参数。",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "invoke",
        "description": "按 discover 返回的原生工具名和参数调用 FluxDown。",
        "inputSchema": {
            "type": "object",
            "properties": {"tool": {"type": "string"}, "arguments": {"type": "object"}},
            "required": ["tool", "arguments"],
            "additionalProperties": False,
        },
    },
]


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def object_value(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RpcError(-32602, "需要 JSON 对象。")
    return dict(value)


def tool_catalog(value: object) -> dict[str, dict[str, object]]:
    if not isinstance(value, list) or not value:
        raise ValueError("FluxDown 工具目录为空或格式错误。")
    items = {}
    for raw in value:
        item = object_value(raw)
        name = item.get("name")
        if (
            not isinstance(name, str)
            or name in items
            or not isinstance(item.get("inputSchema"), dict)
        ):
            raise ValueError("FluxDown 工具目录的名称或参数定义无效。")
        items[name] = item
    return items


def discover(query: str, catalog: dict[str, dict[str, object]]) -> dict[str, object]:
    term = query.strip().casefold()
    if not term:
        raise RpcError(-32602, "请提供关键词或原生工具名。")
    matches = []
    if term in catalog:
        matches = [term]
    else:
        for name, item in catalog.items():
            keywords = ALIASES.get(name, "")
            haystack = (
                f"{name.replace('_', ' ')} {item.get('description', '')} {keywords}".casefold()
            )
            if term in {"fluxdown", "*"} or all(token in haystack for token in term.split()):
                matches.append(name)
        if not matches:
            matches = [
                name
                for name in catalog
                if any(word in term for word in ALIASES.get(name, "").split())
            ]
    if len(matches) == 1:
        value: object = catalog[matches[0]]
    else:
        value = {"matches": matches, "hint": "以原名查询参数。"}
    return {"content": [{"type": "text", "text": encode(value).decode("utf-8")}]}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        return None


class _RelayClient(FluxDown):
    """探活期间跟随发现文件。探活成功后复用经校验的端口和凭据。"""

    endpoint: tuple[str, str] | None = None

    def connection(self) -> tuple[str, str]:
        return self.endpoint if self.endpoint is not None else super().connection()


class Gateway:
    """单个 stdio 会话或目录刷新共用客户端。出错后下次调用重新探活。"""

    def __init__(self, *, timeout: float = 110) -> None:
        self.client = _RelayClient()
        self.client.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )
        self.timeout = timeout
        self.sequence = 0

    def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        self.sequence += 1
        request = {"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params}
        try:
            if self.client.endpoint is None:
                self.client.ensure_running()
                self.client.endpoint = self.client.connection()
            response = self.client.request("/mcp", request, timeout=self.timeout)
        except DownloadError as exc:
            self.client.endpoint = None
            cause = exc.__cause__
            if not isinstance(cause, urllib.error.HTTPError):
                raise RpcError(
                    -32000, "FluxDown 连接失败或超时，调用可能已执行，请先查状态。"
                ) from exc
            # 网关也可能用 HTTP 4xx/5xx 返回结构化 JSON-RPC 错误。
            with cause:
                try:
                    response = json.load(cause)
                except (OSError, HTTPException, ValueError) as invalid:
                    raise RpcError(
                        -32000, "FluxDown HTTP 错误缺少有效 JSON-RPC 响应。"
                    ) from invalid
            if not isinstance(response, dict) or "error" not in response:
                raise RpcError(-32000, "FluxDown HTTP 错误缺少 JSON-RPC 错误对象。") from exc
        except (HTTPException, OSError) as exc:
            self.client.endpoint = None
            raise RpcError(-32000, "FluxDown 连接失败或超时，调用可能已执行，请先查状态。") from exc
        except ValueError as exc:
            self.client.endpoint = None
            raise RpcError(-32000, "FluxDown 响应或发现文件不是有效 JSON。") from exc
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or type(response.get("id")) is not int
            or response["id"] != self.sequence
            or ("result" in response) == ("error" in response)
        ):
            raise RpcError(-32000, "FluxDown 未返回匹配的 JSON-RPC 2.0 执行结果。")
        if "error" in response:
            error = response["error"]
            if (
                not isinstance(error, dict)
                or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
            ):
                raise RpcError(-32000, "FluxDown JSON-RPC 错误对象无效。")
        elif not isinstance(response["result"], dict):
            raise RpcError(-32000, "FluxDown MCP 执行结果不是对象。")
        return response

    async def native_request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        return await asyncio.to_thread(self.request, method, params)


def refresh_catalog(path: Path) -> None:
    gateway = Gateway()
    tools: list[dict[str, object]] = []
    params: dict[str, object] = {}
    cursors: set[str] = set()
    while True:
        reply = gateway.request("tools/list", params)
        if "error" in reply:
            raise ValueError("原生工具目录刷新失败，保留原目录。")
        result = object_value(reply.get("result"))
        tools.extend(tool_catalog(result.get("tools")).values())
        cursor = result.get("nextCursor")
        if cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise ValueError("FluxDown 目录游标无效。")
        cursors.add(cursor)
        params = {"cursor": cursor}
    tool_catalog(tools)
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
    try:
        tmp.write_text(
            json.dumps(tools, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


async def dispatch(
    method: str, params: dict[str, object], catalog: dict[str, dict[str, object]], gateway: Gateway
) -> dict[str, object]:
    if method == "initialize":
        version = params.get("protocolVersion")
        return {
            "result": {
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "experience-core-fluxdown", "version": "1"},
            }
        }
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": PUBLIC_TOOLS}}
    if method != "tools/call":
        raise RpcError(-32601, "不支持的 MCP 方法。")
    name = params.get("name")
    args = object_value(params.get("arguments", {}))
    if name == "discover" and set(args) == {"query"} and isinstance(args["query"], str):
        return {"result": discover(args["query"], catalog)}
    if name == "invoke" and set(args) == {"tool", "arguments"}:
        tool = args["tool"]
        if not isinstance(tool, str) or tool not in catalog:
            raise RpcError(-32602, "工具不在当前目录中，请用 discover 查询。")
        downstream = {**params, "name": tool, "arguments": object_value(args["arguments"])}
        reply = await gateway.native_request("tools/call", downstream)
        return {"error": reply["error"]} if "error" in reply else {"result": reply["result"]}
    raise RpcError(-32602, "工具名称或参数无效。")


def serve(source: BinaryIO, output: BinaryIO) -> None:
    catalog = tool_catalog(json.loads(CATALOG_FILE.read_bytes()))
    gateway = Gateway()
    with asyncio.Runner() as runner:
        _serve(source, output, catalog, gateway, runner)


def _serve(
    source: BinaryIO,
    output: BinaryIO,
    catalog: dict[str, dict[str, object]],
    gateway: Gateway,
    runner: asyncio.Runner,
) -> None:
    for line in source:
        rpc_id: object = None
        try:
            request = object_value(json.loads(line))
            rpc_id = request.get("id")
            method = request.get("method")
            if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
                raise RpcError(-32600, "无效的 JSON-RPC 请求。")
            if "id" not in request:
                continue
            answer = runner.run(
                dispatch(method, object_value(request.get("params", {})), catalog, gateway)
            )
        except (UnicodeError, json.JSONDecodeError):
            answer = {"error": {"code": -32700, "message": "无效的 JSON。"}}
        except RpcError as exc:
            answer = {"error": {"code": exc.code, "message": str(exc)}}
        except OSError:
            answer = {"error": {"code": -32000, "message": "本机 MCP 通道不可用。"}}
        output.write(encode({"jsonrpc": "2.0", "id": rpc_id, **answer}) + b"\n")
        output.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-catalog", action="store_true", help="刷新本机原生工具目录")
    if parser.parse_args().refresh_catalog:
        try:
            refresh_catalog(CATALOG_FILE)
        except (OSError, ValueError, RpcError):
            sys.exit("FluxDown 目录刷新失败，已保留原目录。")
    else:
        serve(sys.stdin.buffer, sys.stdout.buffer)
