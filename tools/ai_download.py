"""本机 AI 共用的 FluxDown CLI 与 stdio MCP 入口，无第三方依赖。"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import BinaryIO, TextIO

STATUSES = {0: "pending", 1: "downloading", 2: "paused", 3: "completed", 4: "error", 5: "preparing"}
TERMINAL_ERRORS = {"error", "failed", "cancelled", "removed"}


class DownloadError(Exception):
    """可向调用者展示的下载入口错误，消息不携带凭据。"""


def as_object(value: object) -> dict[str, object]:
    """验证来自配置文件或远端的 JSON 对象。"""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise DownloadError("预期 JSON 对象，但收到其他结构。")
    return {str(key): item for key, item in value.items()}


def read_object(path: Path) -> dict[str, object]:
    value: object = json.loads(path.read_text(encoding="utf-8-sig"))
    return as_object(value)


def normalize_task(value: object) -> dict[str, object]:
    """兼容原生 API 的整数状态码，保留原值供回查。"""
    task = as_object(value)
    status = task.get("status")
    if type(status) is int:
        task["statusCode"] = status
        task["status"] = STATUSES.get(status, "unknown")
    return task


class FluxDown:
    """读本机发现文件连接现有服务；创建请求失败时交由调用者核对任务。"""

    def __init__(self, *, agent_dir: Path | None = None, executable: Path | None = None) -> None:
        self.agent_dir = agent_dir or Path(
            os.environ.get(
                "AI_DOWNLOAD_AGENT_DIR",
                str(Path(os.environ.get("APPDATA", "")) / "zerx/FluxDown/data/agent"),
            )
        )
        self.executable = executable or Path(
            os.environ.get(
                "AI_DOWNLOAD_FLUXDOWN_EXE",
                str(
                    Path(os.environ.get("LOCALAPPDATA", ""))
                    / "Programs/FluxDown/fluxdown-agent.exe"
                ),
            )
        )
        # 本机控制请求始终直连，避免系统代理截获本地令牌。
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def connection(self) -> tuple[str, str]:
        """每次请求重新读取端口和令牌，跟随软件切换端口或轮换凭据。"""
        try:
            state = read_object(self.agent_dir / "agent-state.json")
            endpoint = read_object(self.agent_dir / "gateway-endpoint.json")
        except (OSError, ValueError) as exc:
            raise DownloadError(
                "无法读取 FluxDown 网关配置，请先启动桌面版并启用 API/MCP。"
            ) from exc
        rpc_url = endpoint.get("rpcUrl")
        if not isinstance(rpc_url, str):
            raise DownloadError("FluxDown 发现文件缺少 rpcUrl。")
        parsed = urllib.parse.urlsplit(rpc_url)
        if (
            parsed.scheme != "ws"
            or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise DownloadError("FluxDown 发现文件必须指向本机 loopback 地址。")
        token = state.get("gatewayUserToken")
        if not isinstance(token, str) or not token:
            raise DownloadError("FluxDown 尚未配置 API 访问令牌。")
        return "http://" + parsed.netloc, token

    def request(
        self,
        route: str,
        body: dict[str, object] | None = None,
        *,
        method: str | None = None,
        timeout: float = 20,
    ) -> object:
        base, token = self.connection()
        payload = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            base + route,
            data=payload,
            method=method,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        try:
            with self.opener.open(request, timeout=timeout) as response:
                data = response.read()
                result: object = json.loads(data) if data else None
                return result
        except urllib.error.HTTPError as exc:
            raise DownloadError(
                f"FluxDown 返回 HTTP {exc.code}；检查 API/MCP 开关和本机配置。"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DownloadError(
                "无法连接 FluxDown；创建请求未自动重发，请先查任务避免重复下载。"
            ) from exc

    def ensure_running(self) -> object:
        try:
            return self.request("/ping", timeout=2)
        except DownloadError:
            if not self.executable.is_file():
                raise DownloadError(
                    "未找到 FluxDown；可用 AI_DOWNLOAD_FLUXDOWN_EXE 指定程序。"
                ) from None
            if os.name != "nt":
                raise DownloadError("此本机入口的自动唤起仅支持 Windows。") from None
            subprocess.Popen(
                [str(self.executable)],
                cwd=self.executable.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            )
            for _ in range(40):
                try:
                    return self.request("/ping", timeout=1)
                except DownloadError:
                    time.sleep(0.25)
            raise DownloadError("FluxDown 启动后仍未就绪，请检查桌面版及本机日志。") from None

    def task(self, task_id: str) -> dict[str, object]:
        return normalize_task(self.request("/api/v1/tasks/" + urllib.parse.quote(task_id, safe="")))

    def tasks(self) -> list[dict[str, object]]:
        result = self.request("/api/v1/tasks")
        if not isinstance(result, list):
            raise DownloadError("FluxDown 任务列表格式不符。")
        return [normalize_task(item) for item in result]

    def wait(self, task_id: str, timeout: float) -> dict[str, object]:
        if not math.isfinite(timeout) or timeout < 0:
            raise DownloadError("等待超时必须是有限的非负秒数。")
        deadline = time.monotonic() + timeout
        while True:
            task = self.task(task_id)
            status = task.get("status")
            if status == "completed":
                filename, directory = task.get("fileName"), task.get("saveDir")
                if not isinstance(filename, str) or not isinstance(directory, str):
                    raise DownloadError("任务已完成，但 API 未提供产物路径，请查看原生任务详情。")
                artifact = Path(directory) / filename
                if not artifact.is_file():
                    raise DownloadError("任务标记已完成，但目标文件不存在。")
                expected = task.get("totalBytes")
                actual = artifact.stat().st_size
                if type(expected) is int and expected > 0 and actual != expected:
                    raise DownloadError("任务标记已完成，但文件大小不匹配。")
                task.update(localFile=str(artifact), localBytes=actual)
                return task
            if isinstance(status, str) and status in TERMINAL_ERRORS:
                return task
            if time.monotonic() >= deadline:
                return {
                    "timedOut": True,
                    "task": task,
                    "message": "等待超时；任务保留，可继续查询或等待。",
                }
            time.sleep(min(1, max(0, deadline - time.monotonic())))


def emit(value: object, output: TextIO = sys.stdout) -> None:
    print(json.dumps(value, ensure_ascii=False), file=output, flush=True)


def serve_mcp(client: FluxDown, source: BinaryIO, output: TextIO) -> None:
    """按 JSON 行转接原生 MCP；端口和令牌只在本机 HTTP 请求中使用。"""
    for raw in source:
        request: dict[str, object] = {}
        try:
            value: object = json.loads(raw)
            request = as_object(value)
            client.ensure_running()
            response = client.request("/mcp", request, timeout=110)
            if "id" in request and response is not None:
                emit(response, output)
        except (ValueError, DownloadError) as exc:
            if request and "id" not in request:
                print("FluxDown notification failed", file=sys.stderr, flush=True)
                continue
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id"),
                    "error": {
                        "code": -32000 if isinstance(exc, DownloadError) else -32700,
                        "message": str(exc)
                        if isinstance(exc, DownloadError)
                        else "Invalid JSON-RPC request",
                    },
                },
                output,
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="本机 AI 共用下载入口：JSON 输出、按需唤起 FluxDown。"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("health", help="检查并按需唤起 FluxDown")
    commands.add_parser("mcp", help="stdio MCP，供本机 AI 配置")
    listing = commands.add_parser("list", help="列出任务")
    listing.add_argument("--status", choices=sorted(set(STATUSES.values())))
    for name in ["get", "pause", "resume", "remove", "wait"]:
        item = commands.add_parser(name)
        item.add_argument("task_id")
        if name == "remove":
            item.add_argument("--delete-files", action="store_true")
        if name == "wait":
            item.add_argument("--timeout", type=float, default=600)
    add = commands.add_parser("add", help="创建任务；--wait 验证完成，下载后不执行文件")
    add.add_argument("url")
    for option in [
        "name",
        "dir",
        "proxy",
        "referer",
        "user-agent",
        "queue",
        "checksum",
        "headers-file",
    ]:
        add.add_argument("--" + option)
    add.add_argument("--segments", type=int, choices=range(129), metavar="0..128")
    add.add_argument("--wait", action="store_true")
    add.add_argument("--timeout", type=float, default=600)
    return parser


def run(args: argparse.Namespace, client: FluxDown) -> object:
    """执行已解析命令，创建失败保持失败，不切换到其他下载引擎。"""
    if args.command == "mcp":
        serve_mcp(client, sys.stdin.buffer, sys.stdout)
        return None
    health = client.ensure_running()
    if args.command == "health":
        return {"ok": True, "endpoint": client.connection()[0], "service": health}
    if args.command == "list":
        return [
            task for task in client.tasks() if not args.status or task.get("status") == args.status
        ]
    if args.command == "get":
        return client.task(args.task_id)
    if args.command == "wait":
        return client.wait(args.task_id, args.timeout)
    if args.command == "add":
        if not math.isfinite(args.timeout) or args.timeout < 0:
            raise DownloadError("等待超时必须是有限的非负秒数。")
        body: dict[str, object] = {"url": args.url}
        for argument, key in {
            "name": "fileName",
            "dir": "saveDir",
            "segments": "segments",
            "proxy": "proxyUrl",
            "referer": "referrer",
            "user_agent": "userAgent",
            "queue": "queueId",
            "checksum": "checksum",
        }.items():
            value: object = getattr(args, argument)
            if value is not None:
                body[key] = str(Path(str(value)).resolve()) if argument == "dir" else value
        if args.headers_file:
            headers = read_object(Path(args.headers_file))
            if not all(isinstance(value, str) for value in headers.values()):
                raise DownloadError("请求头文件必须是 JSON 字符串键值对象。")
            body["headers"] = headers
        result = as_object(client.request("/api/v1/tasks", body))
        if not args.wait:
            return result
        task_id = result.get("taskId")
        if not isinstance(task_id, str):
            raise DownloadError("创建请求已返回，但缺少任务 ID，请先查看任务列表。")
        return client.wait(task_id, args.timeout)
    route = "/api/v1/tasks/" + urllib.parse.quote(args.task_id, safe="")
    if args.command == "remove":
        return client.request(
            route + "?deleteFiles=" + str(args.delete_files).lower(), method="DELETE"
        )
    action = "continue" if args.command == "resume" else "pause"
    return client.request(route + "/" + action, {}, method="PUT")


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = run(args, FluxDown())
        if args.command != "mcp":
            emit(result)
        if isinstance(result, dict):
            if result.get("timedOut"):
                return 3
            status = result.get("status")
            if isinstance(status, str) and status in TERMINAL_ERRORS:
                return 1
        return 0
    except (DownloadError, OSError, ValueError) as exc:
        emit(
            {
                "ok": False,
                "error": str(exc) if isinstance(exc, DownloadError) else type(exc).__name__,
            }
        )
        return 1


if __name__ == "__main__":
    for stream in [sys.stdout, sys.stderr]:
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
