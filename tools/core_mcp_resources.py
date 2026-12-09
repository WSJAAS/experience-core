"""用 profile 的公开元数据将原有资源标识符和提示名路由到原服务。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path

from tools.agent_mcp_relay import RpcError

type DownstreamRequest = Callable[[str, str, dict[str, object]], Awaitable[dict[str, object]]]


class ResourceCatalog:
    def __init__(self) -> None:
        self._resources: dict[str, tuple[str, dict[str, object]]] = {}
        self._prompts: dict[str, tuple[str, dict[str, object]]] = {}

    @classmethod
    def load(cls, path: Path, servers: Collection[str]) -> ResourceCatalog:
        catalog = cls()
        try:
            data: object = json.loads(path.read_bytes())
        except FileNotFoundError:
            return catalog
        if not isinstance(data, dict):
            raise ValueError("资源目录需要按服务名登记。")
        for server, entries in data.items():
            if server not in servers or not isinstance(entries, dict):
                raise ValueError("资源目录含未登记的服务或无效条目。")
            if entries.keys() - {"resources", "resourceTemplates", "prompts"}:
                raise ValueError("资源目录包含不支持的字段。")
            if entries.get("resourceTemplates", []) != []:
                raise ValueError("当前资源路由只支持确定的资源标识符。")
            for key, identifier, group in (
                ("resources", "uri", catalog._resources),
                ("prompts", "name", catalog._prompts),
            ):
                definitions = entries.get(key, [])
                if not isinstance(definitions, list):
                    raise ValueError(f"{server}.{key} 需要列表。")
                for item in definitions:
                    if not isinstance(item, dict):
                        raise ValueError(f"{server}.{key} 定义无效。")
                    name = item.get(identifier)
                    if not isinstance(name, str) or not name or name in group:
                        raise ValueError(f"{server}.{key} 的标识符缺失或重复。")
                    group[name] = (server, item)
        return catalog

    @property
    def capabilities(self) -> dict[str, object]:
        result: dict[str, object] = {}
        if self._resources:
            result["resources"] = {}
        if self._prompts:
            result["prompts"] = {}
        return result

    async def dispatch(
        self, method: str, params: dict[str, object], request: DownstreamRequest
    ) -> dict[str, object]:
        if method in {"resources/list", "resources/templates/list", "prompts/list"}:
            if params.keys() - {"_meta"}:
                raise RpcError(-32602, "资源或提示目录无更多分页。")
            if method == "resources/list" and self._resources:
                return {"resources": [item for _, item in self._resources.values()]}
            if method == "resources/templates/list" and self._resources:
                return {"resourceTemplates": []}
            if method == "prompts/list" and self._prompts:
                return {"prompts": [item for _, item in self._prompts.values()]}
        if method == "resources/read" and self._resources:
            key, group, permitted = "uri", self._resources, {"uri", "_meta"}
        elif method == "prompts/get" and self._prompts:
            key, group, permitted = "name", self._prompts, {"name", "arguments", "_meta"}
        else:
            raise RpcError(-32601, "当前 profile 不支持此 MCP 方法。")
        name = params.get(key)
        if params.keys() - permitted or not isinstance(name, str) or name not in group:
            raise RpcError(-32602, "资源标识符、提示名或参数未获当前 profile 登记。")
        return await request(group[name][0], method, params)
