"""通过真实 stdio 子进程验证 MCP 会话、分页与超时行为。"""

import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.core_mcp_transport import LocalMcpSession, McpRemoteError, McpTransportError

CHILD = """
import json
import subprocess
import sys

from pathlib import Path

sys.stdin.reconfigure(encoding="utf-8")

def reply(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

count = 0
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialize":
        reply(id=request["id"], result={"protocolVersion": "2025-06-18"})
        assert json.loads(next(sys.stdin))["method"] == "notifications/initialized"
    elif method == "tools/list":
        if request["params"]:
            assert request["params"] == {"cursor": "next"}
            reply(id=request["id"], result={"tools": [{"name": "b"}]})
        else:
            reply(method="notifications/message", params={"level": "debug", "data": "private"})
            reply(method="ping", id="heartbeat")
            assert json.loads(next(sys.stdin))["result"] == {}
            result = {"tools": [{"name": "a", "description": "x" * 80000}], "nextCursor": "next"}
            reply(id=request["id"], result=result)
    elif method == "tools/call":
        count += 1
        name = request["params"]["name"]
        if name == "withhold":
            with Path(sys.argv[1]).open("a", encoding="utf-8") as file:
                print(count, file=file)
        elif name == "error":
            reply(id=request["id"], error={"code": -32602, "message": "invalid", "data": "field"})
        elif name == "malformed":
            print("private malformed response", flush=True)
        elif name == "spawn":
            worker = (
                "import socket, sys; "
                "s=socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=10); "
                "s.recv(1); s.close()"
            )
            subprocess.Popen(
                [sys.executable, "-c", worker, sys.argv[1]], stdin=subprocess.DEVNULL,
                stdout=sys.stdout, stderr=subprocess.DEVNULL,
            )
            reply(id=request["id"], result={"content": []})
        else:
            print("private diagnostic" * 20000, file=sys.stderr, flush=True)
            reply(id=request["id"], result={
                "content": [], "structuredContent": {
                    "count": count, "arguments": request["params"]["arguments"],
                },
                "isError": name == "failed", "_meta": request["params"].get("_meta"),
            })
"""


class LocalMcpSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_paged_large_catalog_and_consecutive_calls_share_session(self) -> None:
        async with LocalMcpSession([sys.executable, "-c", CHILD]) as session:
            await session.start()
            tools = await session.list_tools()
            self.assertEqual(["a", "b"], [tool["name"] for tool in tools])
            self.assertEqual("x" * 80000, tools[0]["description"])
            first = await session.call_tool("first", {"part": "圆"}, meta={"trace": "request"})
            self.assertEqual(
                first,
                {
                    "content": [],
                    "structuredContent": {"count": 1, "arguments": {"part": "圆"}},
                    "isError": False,
                    "_meta": {"trace": "request"},
                },
            )
            with self.assertRaises(McpRemoteError) as caught:
                await session.call_tool("error", {})
            self.assertEqual((caught.exception.code, caught.exception.data), (-32602, "field"))
            third = await session.call_tool("failed", {})
            self.assertIs(third["isError"], True)
            self.assertEqual(third["structuredContent"], {"count": 3, "arguments": {}})

    async def test_concurrent_calls_receive_their_own_results(self) -> None:
        async with LocalMcpSession([sys.executable, "-c", CHILD]) as session:
            replies = await asyncio.gather(
                *(session.call_tool("read", {}, meta={"index": i}) for i in range(4))
            )
            self.assertEqual([item["_meta"] for item in replies], [{"index": i} for i in range(4)])

    async def test_timeout_closes_session_without_replaying_write(self) -> None:
        with TemporaryDirectory() as folder:
            log = Path(folder, "calls.txt")
            command = [sys.executable, "-c", CHILD, str(log)]
            async with LocalMcpSession(command, timeout=1.0) as session:
                with self.assertRaisesRegex(McpTransportError, "超时"):
                    await session.call_tool("withhold", {})
                with self.assertRaisesRegex(McpTransportError, "已关闭"):
                    await session.call_tool("withhold", {})
                self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["1"])

    async def test_invalid_stdout_is_not_in_transport_error(self) -> None:
        async with LocalMcpSession([sys.executable, "-c", CHILD]) as session:
            with self.assertRaises(McpTransportError) as caught:
                await session.call_tool("malformed", {})
            self.assertNotIn("private", str(caught.exception))
            with self.assertRaisesRegex(McpTransportError, "已关闭"):
                await session.call_tool("next", {})

    async def test_close_reports_child_holding_stdout_within_deadline(self) -> None:
        # 额外进程模拟等待桌面应用：它在测试端释放连接之后关闭继承的 stdout。
        connection: asyncio.Future[asyncio.StreamWriter] = (
            asyncio.get_running_loop().create_future()
        )

        def accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            connection.set_result(writer)

        async with await asyncio.start_server(accept, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with LocalMcpSession([sys.executable, "-c", CHILD, str(port)]) as session:
                await session.call_tool("spawn", {})
                writer = await asyncio.wait_for(connection, 5)
                try:
                    with patch("tools.core_mcp_transport.SHUTDOWN_TIMEOUT", 0.1):
                        with self.assertRaisesRegex(McpTransportError, "进程持有管道"):
                            await asyncio.wait_for(session.close(), 2)
                finally:
                    writer.close()
                    await writer.wait_closed()
