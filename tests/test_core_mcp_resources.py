"""验证资源与提示的 profile 可见性、同名冲突及按原名路由。"""

import json
import tempfile
import unittest
from pathlib import Path

from tools.agent_mcp_relay import RpcError
from tools.core_mcp_resources import ResourceCatalog


class ResourceCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "profile.resources.json")
        self.item = {"uri": "1password://docs/example", "name": "example"}
        self.prompt = {"name": "design", "arguments": [{"name": "dimensions"}]}

    async def test_lists_metadata_before_contact_and_routes_contents(self) -> None:
        self.path.write_text(
            json.dumps({"docs": {"resources": [self.item]}, "cad": {"prompts": [self.prompt]}}),
            encoding="utf-8",
        )
        catalog = ResourceCatalog.load(self.path, ["docs", "cad"])
        calls = []

        async def request(server: str, method: str, params: dict[str, object]) -> dict[str, object]:
            calls.append(server)
            return {"source": server, "params": params}

        self.assertEqual(catalog.capabilities, {"resources": {}, "prompts": {}})
        for method, expected in [
            ("resources/list", {"resources": [self.item]}),
            ("resources/templates/list", {"resourceTemplates": []}),
            ("prompts/list", {"prompts": [self.prompt]}),
        ]:
            self.assertEqual(await catalog.dispatch(method, {}, request), expected)
        for method, bad in [
            ("resources/read", {"uri": "1password://docs/other"}),
            ("prompts/get", {"name": "invalid"}),
            ("resources/subscribe", {"uri": self.item["uri"]}),
        ]:
            with self.assertRaises(RpcError):
                await catalog.dispatch(method, dict(bad), request)
        self.assertEqual(calls, [])
        read: dict[str, object] = {"uri": self.item["uri"], "_meta": {"example": 42}}
        self.assertEqual(
            await catalog.dispatch("resources/read", read, request),
            {"source": "docs", "params": read},
        )
        args: dict[str, object] = {"name": "design", "arguments": {"dimensions": "30 mm"}}
        self.assertEqual(
            await catalog.dispatch("prompts/get", args, request), {"source": "cad", "params": args}
        )

    def test_rejects_collisions_unknown_servers_and_templates(self) -> None:
        self.assertEqual(ResourceCatalog.load(self.path, []).capabilities, {})
        for data in (
            {"cad": {"prompts": [self.prompt]}, "other": {"prompts": [self.prompt]}},
            {"cad": {"resources": [self.item, self.item]}},
            {"unregistered": {"resources": [self.item]}},
            {"cad": {"resourceTemplates": [{"uriTemplate": "test:{path}"}]}},
        ):
            self.path.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(data=data), self.assertRaises(ValueError):
                ResourceCatalog.load(self.path, ["cad", "other"])
