"""使用临时 MCP 配置核对 FluxDown 体检的实际启动命令与调用契约。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 先发主动通知，再回带编号的结果，与工具目录的分页一起经过真实 stdio。
FIXTURE = """
import json, os, sys

mode = sys.argv[1]
name = "fluxdown__discover" if mode == "profile" else "discover"
invoke = "fluxdown__invoke" if mode == "profile" else "invoke"
def send(value):
    print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    method = req["method"]
    if method == "initialize":
        result = {"protocolVersion": req["params"]["protocolVersion"],
                  "serverInfo": {"name": "test-doctor", "version": "1"}}
    elif method == "tools/list":
        schema = {"type": "object", "properties": {"query": {"type": "string"}}}
        tools = [{"name": name, "inputSchema": schema}, {"name": invoke, "inputSchema": {}}]
        if mode == "direct":
            tools = [{"name": "queue_list", "inputSchema": {}}]
        result = ({"tools": tools} if req["params"].get("cursor") == "next"
                  else {"tools": [], "nextCursor": "next"})
    else:
        params = req["params"]
        if params["name"] == name:
            assert params["arguments"] == {"query": "queue_list"}
            result = {"content": [{"type": "text", "text": json.dumps(
                    {"name": "queue_list", "inputSchema": {"type": "object"}})}]}
        else:
            assert (params == {"name": "queue_list", "arguments": {}} or
                    params == {"name": invoke, "arguments": {"tool": "queue_list", "arguments": {}}})
            result = {"content": [{"type": "text", "text": "[]"}]}
    send({"method":"notifications/message","params": {"level":"info","data":"test"}})
    send({"id": req["id"], "result": result})
sys.exit(int(os.environ.get("DOCTOR_FIXTURE_EXIT", 0)))
"""


class DoctorMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="MCP 体检 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fixture = self.root / "合成 MCP.py"
        self.fixture.write_text(FIXTURE, encoding="utf-8")
        self.config = self.root / ".gemini/config/mcp_config.json"
        self.config.parent.mkdir(parents=True)

    def configure(self, *command: str, exit_code: int = 0) -> None:
        entry = {
            "command": command[0],
            "args": list(command[1:]),
            "env": {"DOCTOR_FIXTURE_EXIT": str(exit_code)},
        }
        self.config.write_text(json.dumps({"mcpServers": {"experience_core": entry}}))

    def probe(self, *, ok: bool = True) -> dict[str, object]:
        result = subprocess.run(
            [sys.executable, "-m", "tools.doctor_mcp", str(self.config)],
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr or result.stdout)
        report: dict[str, object] = json.loads(result.stdout)
        self.assertEqual(report["ok"], ok)
        return report

    def test_direct_and_relay_and_profile_use_advertised_queue(self) -> None:
        for mode in ("direct", "relay", "profile"):
            with self.subTest(mode=mode):
                self.configure(sys.executable, str(self.fixture), mode)
                result = self.probe()
                self.assertEqual(result["server"], {"name": "test-doctor", "version": "1"})
                self.assertEqual(result["tool_count"], 1 if mode == "direct" else 2)

    def test_registry_invokes_selected_qualified_name_in_same_session(self) -> None:
        registry = self.root / "registry.toml"
        registry.write_text(
            f'[servers.fluxdown]\ndescription="fixture"\ncommand={json.dumps(sys.executable)}\n'
            f'args=[{json.dumps(str(self.fixture))},"direct"]\n'
        )
        self.configure(sys.executable, str(ROOT / "project_mcp.py"), "--registry", str(registry))
        self.assertEqual(self.probe()["tool_count"], 2)

    def test_nonzero_shutdown_is_reported_even_after_successful_call(self) -> None:
        self.configure(sys.executable, str(self.fixture), "direct", exit_code=9)
        self.assertEqual(self.probe(ok=False)["exit_code"], 9)

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "需要 Windows 和 Node")
    def test_doctor_uses_node_command_with_temporary_profile(self) -> None:
        # 中转到临时测试服务；Node 会直接拒绝旧探针交给它的 Python 源码。
        wrapper = self.root / "启动.cjs"
        wrapper.write_text(
            'const {spawnSync} = require("node:child_process");\n'
            'const r = spawnSync(process.argv[2], process.argv.slice(3), {stdio:"inherit"});\n'
            "process.exit(r.status ?? 1);\n"
        )
        self.configure("node", str(wrapper), sys.executable, str(self.fixture), "profile")
        pwsh = shutil.which("pwsh")
        assert pwsh is not None
        # 模拟完整 doctor 入口，其他检查只读取临时的共享目录。
        run = subprocess.run(
            [
                pwsh,
                "-NoProfile",
                "-File",
                str(ROOT / "scripts/doctor.ps1"),
                "-CheckMcp",
                "-AsJson",
                "-DeployedWorktree",
                str(self.root / "absent"),
                "-ExperienceCoreHome",
                str(self.root),
            ],
            cwd=ROOT,
            env={**os.environ, "USERPROFILE": str(self.root)},
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        report = json.loads(run.stdout)
        self.assertTrue(report["fluxdown_mcp"]["ok"], report["fluxdown_mcp"])
        self.assertEqual(report["fluxdown_mcp"]["exit_code"], 0)
        self.assertEqual(report["cli_runtime"]["mode"], "legacy")
        self.assertGreater(report["error_count"], 0)
        self.assertIsNone(report["mcp_profiles"]["sandbox_exposed"])
        self.assertFalse(report["shared_rules"]["dsh"]["cli"])
        self.assertEqual({p["port"] for p in report["gateway_ports"]}, {3773, 3425, 40900, 9874})
