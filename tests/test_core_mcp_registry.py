import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.core_mcp_registry import load_registry


class CoreMcpRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="本机 MCP ")
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.toml"

    def test_servers_keep_independent_permissions_and_working_directories(self) -> None:
        self.path.write_text(
            '[servers.cad]\ndescription="CAD"\ncommand="./bin/tool"\ncwd="安装 目录"\n'
            'args=["--stdio", ""]\nallowed_tools=["list"]\nenv={LANG="local"}\n'
            '[servers.queue]\ndescription="queue"\ncommand="queue-mcp"\n'
            '[servers.closed]\ndescription="closed"\ncommand="other"\nallowed_tools=[]\n',
            encoding="utf-8",
        )
        with patch("tools.core_mcp_registry.default_environment", return_value={"PATH": "known"}):
            registry = load_registry(self.path)
        cad = registry["cad"]
        directory = self.path.parent.resolve() / "安装 目录"
        self.assertEqual(cad.command, [str(directory / "bin/tool"), "--stdio", ""])
        self.assertEqual(cad.cwd, str(directory))
        self.assertEqual(cad.env, {"PATH": "known", "LANG": "local"})
        self.assertEqual(cad.allowed_tools, {"list"})
        self.assertIsNone(registry["queue"].allowed_tools)
        self.assertIsNone(registry["queue"].env)
        self.assertEqual(registry["closed"].allowed_tools, frozenset())

    def test_backend_environment_precedence_reaches_child_process(self) -> None:
        self.path.write_text(
            '[servers.probe]\ndescription="probe"\ncommand="python"\n'
            'env_vars=["RELAY_VALUE", "RELAY_INHERITED"]\n'
            'env={Path="configured-path", Relay_Value="configured-value"}\n',
            encoding="utf-8",
        )
        with patch.dict(
            os.environ,
            {"PATH": "parent-path", "RELAY_VALUE": "parent-value", "RELAY_INHERITED": "inherited"},
        ):
            server = load_registry(self.path)["probe"]
        names = ["Path", "PATH", "Relay_Value", "RELAY_VALUE", "RELAY_INHERITED"]
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, sys; print(*(os.environ[key] for key in sys.argv[1:]), sep='\\n')",
                *names,
            ],
            cwd=server.cwd,
            env=server.env,
            capture_output=True,
            text=True,
            check=True,
        )
        if os.name == "nt":
            self.assertEqual(
                child.stdout.splitlines(),
                [
                    "configured-path",
                    "configured-path",
                    "configured-value",
                    "configured-value",
                    "inherited",
                ],
            )
            assert server.env is not None
            self.assertEqual(len(server.env), len({key.upper() for key in server.env}))
        else:
            self.assertEqual(
                child.stdout.splitlines(),
                ["configured-path", "parent-path", "configured-value", "parent-value", "inherited"],
            )

    def test_invalid_permissions_and_ambiguous_names_reject_the_registry(self) -> None:
        valid = '[servers.{}]\ndescription="probe"\ncommand="python"\n{}'
        for name, extra in (
            ("cad", 'allow_tools=["list"]'),
            ("cad", 'allowed_tools="list"'),
            ("cad", 'allowed_tools=[""]'),
            ("cad", "env={FLAG=1}"),
            ("cad", 'keywords=["材料"]'),
            ("cad", "keywords={list=1}"),
            ("a__b", ""),
            ("cad_", ""),
        ):
            with self.subTest(name=name, extra=extra):
                self.path.write_text(valid.format(name, extra), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_registry(self.path)
