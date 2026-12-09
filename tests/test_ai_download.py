"""通过真实本地 HTTP 与 stdio 验证下载入口的关键边界。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tools.ai_download import DownloadError, FluxDown, serve_mcp


@dataclass
class FixtureState:
    task: dict[str, object]
    token: str = "synthetic-first-token"
    creates: int = 0
    methods: list[str] = field(default_factory=list)


class FixtureServer(ThreadingHTTPServer):
    def __init__(self, fixture: FixtureState) -> None:
        super().__init__(("127.0.0.1", 0), FixtureHandler)
        self.fixture = fixture


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, message_format: str, *args: object) -> None:
        pass

    def respond(self, value: object, status: int = 200) -> None:
        payload = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def state(self) -> FixtureState:
        if not isinstance(self.server, FixtureServer):
            raise RuntimeError("Invalid fixture server")
        return self.server.fixture

    def authenticated(self) -> bool:
        if self.headers.get("Authorization") != "Bearer " + self.state().token:
            self.respond({"error": "Unauthorized"}, 401)
            return False
        return True

    def do_GET(self) -> None:
        if not self.authenticated():
            return
        self.state().methods.append("GET " + self.path)
        if self.path == "/ping":
            self.respond({"success": True, "app": "FluxDown synthetic fixture"})
        elif self.path == "/api/v1/tasks":
            self.respond([self.state().task])
        elif self.path == "/api/v1/tasks/example":
            self.respond(self.state().task)
        else:
            self.respond({"error": "Missing"}, 404)

    def do_POST(self) -> None:
        if not self.authenticated():
            return
        self.state().methods.append("POST " + self.path)
        if self.path == "/api/v1/tasks":
            self.state().creates += 1
            self.respond({"error": "Synthetic unavailable"}, 503)
            return
        value: object = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if not isinstance(value, dict):
            self.respond({}, 400)
            return
        if "id" not in value:
            self.send_response(202)
            self.end_headers()
            return
        self.respond({"jsonrpc": "2.0", "id": value["id"], "result": {"method": value["method"]}})

    def do_PUT(self) -> None:
        if not self.authenticated():
            return
        self.state().methods.append("PUT " + self.path)
        if self.path == "/api/v1/tasks/example/pause":
            self.state().task["status"] = 2
        elif self.path == "/api/v1/tasks/example/continue":
            self.state().task["status"] = 1
        else:
            self.respond({}, 405)
            return
        self.respond({"success": True})


class AiDownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="ai-download 中文 ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "软件 包.zip").write_bytes(b"synthetic download")
        self.fixture = FixtureState(
            {
                "taskId": "example",
                "fileName": "软件 包.zip",
                "saveDir": str(self.root),
                "status": 3,
                "totalBytes": len(b"synthetic download"),
            }
        )
        self.server = FixtureServer(self.fixture)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.write_discovery()
        self.client = FluxDown(agent_dir=self.root, executable=self.root / "absent.exe")

    def write_discovery(self) -> None:
        (self.root / "agent-state.json").write_text(
            json.dumps({"gatewayUserToken": self.fixture.token}), encoding="utf-8"
        )
        (self.root / "gateway-endpoint.json").write_text(
            json.dumps({"rpcUrl": f"ws://127.0.0.1:{self.server.server_port}/rpc"}),
            encoding="utf-8",
        )

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        entry = Path(__file__).resolve().parents[1] / "tools/ai_download.py"
        return subprocess.run(
            [sys.executable, str(entry), *arguments],
            env={**os.environ, "AI_DOWNLOAD_AGENT_DIR": str(self.root)},
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )

    def test_wait_checks_integer_completed_status_and_real_file(self) -> None:
        result = self.client.wait("example", 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["statusCode"], 3)
        self.assertEqual(result["localBytes"], len(b"synthetic download"))
        self.assertEqual(self.fixture.task["status"], 3)

    def test_completed_missing_or_truncated_file_is_not_success(self) -> None:
        artifact = self.root / "软件 包.zip"
        artifact.write_bytes(b"truncated")
        with self.assertRaisesRegex(DownloadError, "大小不匹配"):
            self.client.wait("example", 0)
        artifact.unlink()
        with self.assertRaisesRegex(DownloadError, "文件不存在"):
            self.client.wait("example", 0)

    def test_token_rotation_is_read_on_next_request(self) -> None:
        self.assertEqual(self.client.task("example")["status"], "completed")
        self.fixture.token = "synthetic-rotated-token"
        self.write_discovery()
        self.assertEqual(self.client.task("example")["status"], "completed")

    def test_discovery_cannot_send_token_to_external_host(self) -> None:
        (self.root / "gateway-endpoint.json").write_text(
            json.dumps({"rpcUrl": "ws://example.com/rpc"}), encoding="utf-8"
        )
        with self.assertRaisesRegex(DownloadError, "loopback"):
            self.client.task("example")
        self.assertEqual(self.fixture.methods, [])

    def test_stdio_forwards_requests_and_keeps_notifications_silent(self) -> None:
        source = io.BytesIO(
            b'not json\n{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
        )
        output = io.StringIO()
        serve_mcp(self.client, source, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(replies), 3)
        self.assertIn("error", replies[0])
        self.assertEqual(replies[1]["result"]["method"], "initialize")
        self.assertEqual(replies[2]["id"], 2)
        self.assertNotIn(self.fixture.token, output.getvalue())

    def test_cli_timeout_preserves_task_and_has_nonzero_exit(self) -> None:
        self.fixture.task["status"] = 2
        result = self.cli("wait", "example", "--timeout", "0")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["timedOut"])
        self.assertEqual(self.fixture.creates, 0)
        self.assertEqual(self.fixture.task["status"], 2)

    def test_cli_pause_and_resume_use_native_continue_route(self) -> None:
        paused = self.cli("pause", "example")
        self.assertEqual(paused.returncode, 0, paused.stdout + paused.stderr)
        self.assertEqual(self.fixture.task["status"], 2)
        resumed = self.cli("resume", "example")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(self.fixture.task["status"], 1)
        self.assertIn("PUT /api/v1/tasks/example/continue", self.fixture.methods)

    def test_failed_create_is_not_retried_or_reported_as_success(self) -> None:
        result = self.cli("add", "https://example.com/synthetic.zip")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertEqual(self.fixture.creates, 1)
        self.assertNotIn(self.fixture.token, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
