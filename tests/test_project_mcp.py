"""从独立项目启动核心入口，使用两个具有同名工具的合成 stdio 服务。"""

import asyncio
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from project_mcp import ProjectTools, serve
from tools.core_mcp_transport import LocalMcpSession, McpRemoteError

ENTRY = Path(__file__).resolve().parents[1] / "project_mcp.py"
READ_SCHEMA = {
    "name": "read",
    "description": "读取材料",
    "inputSchema": {"type": "object", "properties": {"part": {"type": "string"}}},
    "annotations": {"readOnlyHint": True},
    "_meta": {"synthetic/schema": "材料"},
}
BACKEND = """
import json
import sys
from pathlib import Path

server = sys.argv[1]
log = Path(server + ".log")
catalog = json.loads(Path("catalog.json").read_text(encoding="utf-8"))
with log.open("a", encoding="utf-8") as file:
    print("start", file=file)
for line in sys.stdin.buffer:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"]}
    elif method == "tools/list":
        result = {"tools": catalog}
    else:
        params = request["params"]
        with log.open("a", encoding="utf-8") as file:
            print(params["name"], file=file)
        if params["name"] == "disconnect":
            break
        result = {
            "content": [{"type": "text", "text": server}],
            "structuredContent": params["arguments"], "isError": True, "_meta": params.get("_meta"),
        }
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


async def discover(session: LocalMcpSession, **criteria: object) -> dict[str, object]:
    result = await session.call_tool("discover", criteria)
    content = result["content"]
    assert isinstance(content, list)
    payload: object = json.loads(content[0]["text"])
    assert isinstance(payload, dict)
    return payload


@contextmanager
def windows_readonly_named_pipe() -> Iterator[tuple[BinaryIO, BinaryIO]]:
    """构造仅含 GENERIC_READ 读端的 Windows 命名管道，复现 Tokio/Codex 子进程 stdin 权限。"""
    if sys.platform != "win32":
        raise RuntimeError("仅支持 Windows 命名管道测试。")
    import ctypes.wintypes as wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = wintypes.HANDLE(-1).value
    assert invalid_handle is not None
    pipe_name = rf"\\.\pipe\experience-core-test-{uuid.uuid4().hex}"
    server = int(
        kernel32.CreateNamedPipeW(
            pipe_name,
            0x00000002,  # PIPE_ACCESS_OUTBOUND
            0x00000000,  # PIPE_TYPE_BYTE | PIPE_WAIT
            1,
            65536,
            65536,
            0,
            None,
        )
    )
    if server == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    client = invalid_handle
    try:
        client = int(
            kernel32.CreateFileW(
                pipe_name,
                0x80000000,  # GENERIC_READ（不含 FILE_WRITE_ATTRIBUTES）
                0,
                None,
                3,  # OPEN_EXISTING
                0,
                None,
            )
        )
        if client == invalid_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        reader_fd = msvcrt.open_osfhandle(client, os.O_RDONLY)
        client = invalid_handle
        try:
            writer_fd = msvcrt.open_osfhandle(server, 0)
            server = invalid_handle
        except BaseException:
            os.close(reader_fd)
            raise
    finally:
        if client != invalid_handle:
            kernel32.CloseHandle(client)
        if server != invalid_handle:
            kernel32.CloseHandle(server)
    with os.fdopen(reader_fd, "rb") as source, os.fdopen(writer_fd, "wb") as writer:
        yield source, writer


class ProjectMcpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="项目 中继 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "新项目"
        self.project.mkdir()
        (self.root / "server.py").write_text(BACKEND, encoding="utf-8")
        extras = ["private", "disconnect", *(f"read{i:02d}" for i in range(15))]
        catalog = [READ_SCHEMA, *({"name": name, "inputSchema": {}} for name in extras)]
        (self.root / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
        sections = [
            f'[servers.{name}]\ndescription="{name}"\ncommand={json.dumps(sys.executable)}\n'
            f'args=["server.py","{name}"]\n'
            for name in ("cad", "other")
        ]
        sections[0] += 'allowed_tools=["read","read00","disconnect"]\n'
        self.registry = self.root / "registry.toml"
        self.registry.write_text("".join(sections), encoding="utf-8")

    def connect(self) -> LocalMcpSession:
        return LocalMcpSession(
            [sys.executable, str(ENTRY), "--registry", str(self.registry)], cwd=str(self.project)
        )

    async def test_nonfinite_input_is_rejected_before_dispatch(self) -> None:
        valid = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"value":0.5}}'
        frames = [
            valid,
            *(valid.replace(b"0.5", n) for n in (b"NaN", b"Infinity", b"-Infinity", b"1e400")),
            valid,
        ]
        output = io.BytesIO()
        with patch.object(ProjectTools, "dispatch", return_value={}) as dispatch:
            await serve({}, io.BytesIO(b"\n".join(frames)), output)
        answers = [json.loads(frame) for frame in output.getvalue().splitlines()]
        self.assertEqual(dispatch.await_count, 2)
        self.assertEqual([frame["id"] for frame in answers], [1, None, None, None, None, 1])
        self.assertEqual([frame["error"]["code"] for frame in answers[1:-1]], [-32700] * 4)
        self.assertEqual(answers[0]["result"], answers[-1]["result"])

    async def test_input_eof_drains_pending_profile_replies(self) -> None:
        release = asyncio.Event()

        async def dispatched(method: str, params: dict[str, object]) -> dict[str, object]:
            if method == "first":
                await release.wait()
            else:
                release.set()
            return {"method": method}

        output = io.BytesIO()
        frames = (
            b'{"jsonrpc":"2.0","id":1,"method":"first"}\n{"jsonrpc":"2.0","id":2,"method":"second"}'
        )
        with patch.object(ProjectTools, "dispatch", side_effect=dispatched):
            await asyncio.wait_for(serve({}, io.BytesIO(frames), output, {}), 5)
        answers = [json.loads(frame) for frame in output.getvalue().splitlines()]
        self.assertEqual(
            {answer["id"]: answer["result"]["method"] for answer in answers},
            {1: "first", 2: "second"},
        )

    async def test_client_output_failure_finishes_while_input_pipe_remains_open(self) -> None:
        class ClosedOutput(io.BytesIO):
            def flush(self) -> None:
                raise BrokenPipeError("client disconnected")

        entered, stopped = asyncio.Event(), asyncio.Event()

        async def dispatched(method: str, params: dict[str, object]) -> dict[str, object]:
            if method == "in_progress":
                entered.set()
                try:
                    await asyncio.Future[None]()
                finally:
                    stopped.set()
            await entered.wait()
            return {}

        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb") as client:
            client.write(
                b'{"jsonrpc":"2.0","id":1,"method":"in_progress"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
            )
            client.flush()
            with (
                patch.object(ProjectTools, "dispatch", side_effect=dispatched),
                self.assertRaisesRegex(OSError, "客户端输出"),
            ):
                await asyncio.wait_for(serve({}, source, ClosedOutput(), {}), 5)
            # 客户端仍持有输入管道，唯一的线程也应当已释放。
            await asyncio.wait_for(asyncio.to_thread(int), 5)
        self.assertTrue(stopped.is_set())

    @unittest.skipUnless(sys.platform == "win32", "Windows 命名管道权限回归")
    async def test_readonly_windows_named_pipe_handles_handshake_and_concurrent_requests(
        self,
    ) -> None:
        first_entered, release = asyncio.Event(), asyncio.Event()
        large_text = "材料规格测试-" * 5000

        async def dispatched(method: str, params: dict[str, object]) -> dict[str, object]:
            if method == "first":
                first_entered.set()
                await release.wait()
            elif method == "second":
                release.set()
            return {"method": method, "size": len(str(params.get("text", "")))}

        output = io.BytesIO()
        with windows_readonly_named_pipe() as (source, client):
            with self.assertRaises(PermissionError):
                os.set_blocking(source.fileno(), True)

            async def feed_client() -> None:
                client.write(
                    b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}\n'
                    b'{"jsonrpc":"2.0","id":2,"method":"first"}\n'
                )
                client.flush()
                await asyncio.wait_for(first_entered.wait(), 5)
                tail_frame = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "large",
                        "params": {"text": large_text},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                await asyncio.to_thread(
                    client.write,
                    b'{"jsonrpc":"2.0","id":3,"method":"second"}\n' + tail_frame,
                )
                await asyncio.to_thread(client.flush)
                client.close()

            with patch.object(ProjectTools, "dispatch", side_effect=dispatched):
                feeder = asyncio.create_task(feed_client())
                try:
                    await asyncio.wait_for(serve({}, source, output, {}), 5)
                    await feeder
                finally:
                    if not feeder.done():
                        feeder.cancel()
                        await asyncio.gather(feeder, return_exceptions=True)

        answers = {
            frame["id"]: frame["result"]
            for frame in (json.loads(line) for line in output.getvalue().splitlines())
        }
        self.assertEqual(
            answers,
            {
                1: {"method": "initialize", "size": 0},
                2: {"method": "first", "size": 0},
                3: {"method": "second", "size": 0},
                4: {"method": "large", "size": len(large_text)},
            },
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows 命名管道权限回归")
    async def test_readonly_windows_named_pipe_releases_reader_when_client_output_fails(
        self,
    ) -> None:
        class ClosedOutput(io.BytesIO):
            def flush(self) -> None:
                raise BrokenPipeError("client disconnected")

        entered, stopped = asyncio.Event(), asyncio.Event()

        async def dispatched(method: str, params: dict[str, object]) -> dict[str, object]:
            if method == "in_progress":
                entered.set()
                try:
                    await asyncio.Future[None]()
                finally:
                    stopped.set()
            await entered.wait()
            return {}

        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        with windows_readonly_named_pipe() as (source, client):
            with self.assertRaises(PermissionError):
                os.set_blocking(source.fileno(), True)
            client.write(
                b'{"jsonrpc":"2.0","id":1,"method":"in_progress"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
            )
            client.flush()
            with (
                patch.object(ProjectTools, "dispatch", side_effect=dispatched),
                self.assertRaisesRegex(OSError, "客户端输出"),
            ):
                await asyncio.wait_for(serve({}, source, ClosedOutput(), {}), 5)
            await asyncio.wait_for(asyncio.to_thread(int), 5)
        self.assertTrue(stopped.is_set())

    @unittest.skipUnless(sys.platform == "win32", "Windows 命名管道权限回归")
    async def test_readonly_windows_named_pipe_cli_handshake(self) -> None:
        with windows_readonly_named_pipe() as (source, client):
            with self.assertRaises(PermissionError):
                os.set_blocking(source.fileno(), True)
            os.set_inheritable(source.fileno(), True)
            with subprocess.Popen(
                [sys.executable, "-X", "utf8", str(ENTRY), "--registry", str(self.registry)],
                cwd=str(self.project),
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as proc:
                source.close()
                frames = [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "codex-sim", "version": "1"},
                        },
                    },
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                ]
                try:
                    for frame in frames:
                        client.write(json.dumps(frame).encode("utf-8") + b"\n")
                    client.flush()
                    client.close()
                    stdout, stderr = await asyncio.to_thread(proc.communicate, timeout=10)
                except BaseException:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)
                    raise
        self.assertEqual(proc.returncode, 0, stderr.decode("utf-8", "replace"))
        self.assertEqual(stderr, b"")
        replies = {
            item["id"]: item["result"]
            for item in (json.loads(line) for line in stdout.splitlines())
        }
        self.assertEqual(replies[1]["serverInfo"], {"name": "experience-core", "version": "1"})
        self.assertEqual([tool["name"] for tool in replies[2]["tools"]], ["discover", "invoke"])

    async def test_single_entry_lazily_routes_same_native_name_with_original_payload(self) -> None:
        async with self.connect() as session:
            self.assertEqual(
                [tool["name"] for tool in await session.list_tools()], ["discover", "invoke"]
            )
            self.assertEqual(await discover(session), {"servers": {"cad": "cad", "other": "other"}})
            self.assertEqual(list(self.root.glob("*.log")), [])
            with self.assertRaises(McpRemoteError):
                await session.call_tool("invoke", {"tool": "cad__read", "arguments": {}})
            self.assertEqual(
                await discover(session, server="cad", query="read0"),
                {"tool": "cad__read00", "definition": {"name": "read00", "inputSchema": {}}},
            )
            with self.assertRaises(McpRemoteError):
                await session.call_tool("invoke", {"tool": "cad__read", "arguments": {}})
            self.assertEqual(
                await discover(session, server="cad", query="private"),
                {"matches": [], "nextOffset": None},
            )
            with self.assertRaises(McpRemoteError):
                await session.call_tool("invoke", {"tool": "cad__private", "arguments": {}})
            for name in ("cad", "other"):
                if name == "cad":
                    self.assertFalse((self.root / "other.log").exists())
                selected = await discover(session, server=name, query="read")
                self.assertEqual(selected, {"tool": f"{name}__read", "definition": READ_SCHEMA})
                arguments = {"part": "试件"}
                meta: dict[str, object] = {"sample/trace": "本地"}
                actual = await session.call_tool(
                    "invoke", {"tool": selected["tool"], "arguments": arguments}, meta=meta
                )
                self.assertEqual(
                    actual,
                    {
                        "content": [{"type": "text", "text": name}],
                        "isError": True,
                        "structuredContent": arguments,
                        "_meta": meta,
                    },
                )
                self.assertEqual(
                    (self.root / f"{name}.log").read_text().splitlines(), ["start", "read"]
                )
            async with self.connect() as fresh:
                with self.assertRaises(McpRemoteError):
                    await fresh.call_tool("invoke", {"tool": "other__read", "arguments": {}})

    async def test_paged_names_do_not_select_or_leak_definitions(self) -> None:
        async with self.connect() as session:
            first = await discover(session, server="other", query="read0")
            self.assertEqual(
                first, {"matches": [f"read{i:02d}" for i in range(10)], "nextOffset": None}
            )
            names = await discover(session, server="other")
            self.assertIsInstance(names["nextOffset"], int)
            tail = await discover(session, server="other", offset=names["nextOffset"])
            head_names, tail_names = names["matches"], tail["matches"]
            assert isinstance(head_names, list) and isinstance(tail_names, list)
            self.assertEqual(
                [*head_names, *tail_names],
                sorted(["read", "private", "disconnect", *(f"read{i:02d}" for i in range(15))]),
            )
            self.assertIsNone(tail["nextOffset"])
            with self.assertRaises(McpRemoteError):
                await session.call_tool("invoke", {"tool": "other__read01", "arguments": {}})

    async def test_broken_transport_requires_rediscovery_and_does_not_replay(self) -> None:
        async with self.connect() as session:
            await discover(session, server="cad", query="disconnect")
            params: dict[str, object] = {"tool": "cad__disconnect", "arguments": {}}
            with self.assertRaises(McpRemoteError) as failed:
                await session.call_tool("invoke", params)
            self.assertEqual(failed.exception.code, -32000)
            with self.assertRaises(McpRemoteError) as unselected:
                await session.call_tool("invoke", params)
            self.assertEqual(unselected.exception.code, -32602)
            await discover(session, server="cad", query="read")
            await session.call_tool("invoke", {"tool": "cad__read", "arguments": {}})
            self.assertEqual(
                (self.root / "cad.log").read_text().splitlines(),
                ["start", "disconnect", "start", "read"],
            )

    async def test_agent_profile_keeps_native_contract_and_loads_only_on_call(self) -> None:
        profiles = self.root / "profiles"
        profiles.mkdir()
        (profiles / "backends.toml").write_text(
            f"[servers.sample]\ncommand={json.dumps(sys.executable)}\n"
            'cwd=".."\nargs=["server.py","cad"]\n',
            encoding="utf-8",
        )
        (profiles / "sample.toml").write_text(
            '[servers.cad]\nbackend="sample"\ndescription="CAD"\nallowed_tools=["read"]\n',
            encoding="utf-8",
        )
        snapshot = profiles / "sample.catalog.json"
        snapshot.write_text(
            json.dumps({"cad": [READ_SCHEMA, {"name": "private", "inputSchema": {}}]})
        )
        command = [
            sys.executable,
            str(ENTRY),
            "--registry",
            str(self.registry),
            "--profile",
            "sample",
        ]
        async with LocalMcpSession(command, cwd=str(self.project)) as session:
            self.assertEqual(await session.list_tools(), [{**READ_SCHEMA, "name": "cad__read"}])
            for name in ("cad__private", "other__read", "invoke", "discover"):
                with self.assertRaises(McpRemoteError):
                    await session.call_tool(name, {})
            self.assertFalse((self.root / "cad.log").exists())
            actual = await session.call_tool("cad__read", {"part": "6061"})
            self.assertEqual(actual["structuredContent"], {"part": "6061"})
        snapshot.write_text(
            json.dumps({"cad": [{**READ_SCHEMA, "annotations": {"readOnlyHint": False}}]})
        )
        async with LocalMcpSession(command, cwd=str(self.project)) as session:
            with self.assertRaises(McpRemoteError) as failed:
                await session.call_tool("cad__read", {})
            self.assertEqual(failed.exception.code, -32602)
        self.assertEqual(
            (self.root / "cad.log").read_text().splitlines(), ["start", "read", "start"]
        )
