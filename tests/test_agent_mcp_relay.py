"""通过合成回环网关验证原生协议、单次发送和目录刷新。"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tools import agent_mcp_relay as relay


class RelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.calls: list[dict[str, object]] = []
        self.replies: list[bytes] = []
        self.status = 200
        self.block = False
        self.release = threading.Event()
        self.pings = 0
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, template: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                fixture.assertEqual(self.path, "/ping")
                fixture.pings += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def do_POST(self) -> None:
                fixture.assertEqual(self.path, "/mcp")
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.calls.append(request)
                if fixture.block:
                    fixture.release.wait(5)
                    return
                self.send_response(fixture.status)
                self.end_headers()
                if fixture.replies:
                    self.wfile.write(fixture.replies.pop(0))
                    return
                params = request["params"]
                answer = (
                    {"error": {"code": -32002, "message": "synthetic", "data": {"reason": 1}}}
                    if params.get("name") == "download_remove"
                    else {"result": {"structuredContent": params, "isError": True, "content": []}}
                )
                self.wfile.write(relay.encode({"jsonrpc": "2.0", "id": request["id"], **answer}))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        self.endpoint = self.root / "gateway-endpoint.json"
        self.endpoint.write_bytes(relay.encode({"rpcUrl": f"ws://127.0.0.1:{server.server_port}"}))
        (self.root / "agent-state.json").write_bytes(relay.encode({"gatewayUserToken": "fixture"}))
        self.enterContext(
            patch.dict(
                os.environ,
                AI_DOWNLOAD_AGENT_DIR=str(self.root),
                AI_DOWNLOAD_FLUXDOWN_EXE=str(self.root / "missing.exe"),
            )
        )
        self.catalog = relay.tool_catalog(json.loads(relay.CATALOG_FILE.read_bytes()))

    def test_discover_uses_snapshot_and_exact_schema(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "discover", "arguments": {"query": "queue_list"}},
            },
        ]
        output = io.BytesIO()
        relay.serve(io.BytesIO(b"\n".join(relay.encode(req) for req in requests)), output)
        listed, found = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(
            [item["name"] for item in listed["result"]["tools"]], ["discover", "invoke"]
        )
        self.assertEqual(
            json.loads(found["result"]["content"][0]["text"]), self.catalog["queue_list"]
        )
        for name, expected in self.catalog.items():
            content = relay.discover(name, self.catalog)["content"]
            assert isinstance(content, list)
            self.assertEqual(json.loads(content[0]["text"]), expected)
        self.assertEqual(
            relay.discover("查看下载", self.catalog), relay.discover("download_list", self.catalog)
        )
        content = relay.discover("*", self.catalog)["content"]
        assert isinstance(content, list)
        self.assertEqual(set(json.loads(content[0]["text"])["matches"]), set(self.catalog))
        self.assertEqual(self.pings, 0)

    def test_stdio_forwards_native_result_and_recovers(self) -> None:
        requests = [
            b"invalid",
            relay.encode({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        ]
        for name in ("unknown", "download_add", "download_remove", "queue_list"):
            requests.append(
                relay.encode(
                    {
                        "jsonrpc": "2.0",
                        "id": name,
                        "method": "tools/call",
                        "params": {
                            "name": "invoke",
                            "arguments": {"tool": name, "arguments": {"fileName": "中文"}},
                            "_meta": {"example": 7},
                        },
                    }
                )
            )
        output = io.BytesIO()
        relay.serve(io.BytesIO(b"\n".join(requests)), output)
        invalid, unknown, added, removed, listed = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(invalid["error"]["code"], -32700)
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertEqual(
            added["result"]["structuredContent"],
            {"name": "download_add", "arguments": {"fileName": "中文"}, "_meta": {"example": 7}},
        )
        self.assertTrue(added["result"]["isError"])
        self.assertEqual(
            removed["error"], {"code": -32002, "message": "synthetic", "data": {"reason": 1}}
        )
        self.assertEqual(listed["id"], "queue_list")
        self.assertEqual((len(self.calls), self.pings), (3, 1))

    def test_bad_responses(self) -> None:
        for reply in (
            b"bad",
            b"[]",
            b'{"id":1,"result":{}}',
            b'{"jsonrpc":"2.0","id":7,"result":{}}',
            b'{"jsonrpc":"2.0","id":1}',
        ):
            self.replies.append(reply)
            with self.subTest(reply=reply), self.assertRaises(relay.RpcError) as error:
                relay.Gateway().request("tools/call", {})
            self.assertEqual(error.exception.code, -32000)

    def test_http_error_and_rediscovery_on_next_call(self) -> None:
        gateway = relay.Gateway()
        gateway.request("tools/call", {})
        endpoint = self.endpoint.read_bytes()
        self.endpoint.unlink()
        self.status = 400
        error = {"code": -32005, "message": "fixture", "data": {"reason": 5}}
        self.replies.append(relay.encode({"jsonrpc": "2.0", "id": 2, "error": error}))
        self.assertEqual(gateway.request("tools/call", {})["error"], error)
        with self.assertRaises(relay.RpcError):
            gateway.request("tools/call", {})
        self.assertEqual(len(self.calls), 2)
        self.endpoint.write_bytes(endpoint)
        self.status = 200
        gateway.request("tools/call", {})
        self.assertEqual((len(self.calls), self.pings), (3, 2))

    def test_timeout_once_then_explicit_reconnect(self) -> None:
        self.block = True
        gateway = relay.Gateway(timeout=0.1)
        with self.assertRaisesRegex(relay.RpcError, "可能已执行") as error:
            gateway.request("tools/call", {})
        self.assertEqual(error.exception.code, -32000)
        self.assertEqual(len(self.calls), 1)
        self.release.set()
        self.block = False
        gateway.request("tools/call", {})
        self.assertEqual((len(self.calls), self.pings), (2, 2))

    def test_non_loopback_discovery(self) -> None:
        self.endpoint.write_bytes(relay.encode({"rpcUrl": "ws://example.invalid"}))
        with self.assertRaises(relay.RpcError):
            relay.Gateway().request("tools/call", {})
        self.assertEqual((len(self.calls), self.pings), (0, 0))

    def test_refresh_command_preserves_catalog_on_invalid_response(self) -> None:
        script = Path(relay.__file__)
        for name in (script.name, "ai_download.py"):
            shutil.copyfile(script.with_name(name), self.root / name)
        target = self.root / relay.CATALOG_FILE.name
        target.write_bytes(b"untouched")
        self.replies.append(b"invalid")
        run = subprocess.run(
            [sys.executable, "-X", "utf8", str(self.root / script.name), "--refresh-catalog"],
            cwd=self.root,
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(target.read_bytes(), b"untouched")
        self.assertEqual(len(self.calls), 1)

    def test_catalog_pages_and_failure_preserve_snapshot(self) -> None:
        path = self.root / "catalog.json"

        def page(number: int, name: str, cursor: str | None) -> bytes:
            return relay.encode(
                {
                    "jsonrpc": "2.0",
                    "id": number,
                    "result": {"tools": [{"name": name, "inputSchema": {}}], "nextCursor": cursor},
                }
            )

        self.replies.extend([page(1, "one", "next"), page(2, "two", None)])
        relay.refresh_catalog(path)
        saved = path.read_bytes()
        self.assertEqual([item["name"] for item in json.loads(saved)], ["one", "two"])
        self.assertEqual(self.calls[1]["params"], {"cursor": "next"})
        for last in (
            b"bad",
            page(2, "two", "next"),
            page(2, "two", ""),
            relay.encode({"jsonrpc": "2.0", "id": 2, "error": {"code": -1, "message": "fixture"}}),
        ):
            self.replies.extend([page(1, "one", "next"), last])
            with self.assertRaises((ValueError, relay.RpcError)):
                relay.refresh_catalog(path)
            self.assertEqual(path.read_bytes(), saved)
