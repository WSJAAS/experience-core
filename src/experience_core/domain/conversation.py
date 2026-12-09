"""连续对话携带的已选事项与有限上下文，不包含数据库实现。"""

from __future__ import annotations

from dataclasses import dataclass

from experience_core.domain.schedule import ScheduleDraft, ScheduleEntry, text_value
from experience_core.errors import InvalidInputError


@dataclass(frozen=True)
class ConversationRequest:
    text: str
    received_at: str
    entries: tuple[ScheduleEntry, ...]
    messages: tuple[tuple[str, str], ...] = ()
    selected_entry_id: str | None = None


@dataclass(frozen=True)
class ScheduleChange:
    entry_id: str
    revision: int
    action: str
    updates: tuple[tuple[str, object], ...] = ()


@dataclass(frozen=True)
class Extraction:
    """一次提取或对话的**领域结果**：候选事项、模型标识、用量与回复。

    放在 ``domain`` 而不是 ``application``：它是适配器的返回类型（``deepseek``
    的 ``extract``/``converse`` 直接返回它）。若定义在 ``application``，适配器就得
    反向依赖用例层——那会让「adapters 只依赖 domain」这条边界失守，且使
    ``application.schedule → adapters.sqlite`` 与 ``adapters.deepseek →
    application.schedule`` 构成跨层环。这里只放领域数据，不含权限、事务或存储。
    """

    drafts: tuple[ScheduleDraft, ...]
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reply: str = ""
    changes: tuple[ScheduleChange, ...] = ()


def parse_changes(value: object) -> tuple[ScheduleChange, ...]:
    if not isinstance(value, list) or len(value) > 20:
        raise InvalidInputError("changes 必须是最多 20 项的数组。")
    result: list[ScheduleChange] = []
    seen: set[str] = set()
    fields = {
        "title",
        "kind",
        "minutes",
        "estimated",
        "priority",
        "deadline",
        "fixed_start",
        "remind_at",
        "tags",
        "earliest_start",
        "latest_end",
        "start_options",
    }
    for item in value:
        if not isinstance(item, dict):
            raise InvalidInputError("变更必须为对象。")
        entry_id = text_value(item.get("entry_id"), "entry_id")
        revision = item.get("revision")
        action = item.get("action")
        updates = item.get("updates", {})
        if type(revision) is not int or revision < 1:
            raise InvalidInputError("变更缺少正确的基础版本。")
        if not isinstance(action, str) or action not in {"update", "complete", "cancel"}:
            raise InvalidInputError("不支持此变更动作。")
        if not isinstance(updates, dict) or any(k not in fields for k in updates):
            raise InvalidInputError("变更字段无效。")
        if action == "update" and not updates:
            raise InvalidInputError("修改必须包含更新字段。")
        if action != "update" and updates:
            raise InvalidInputError("完成/取消不能附带内容改写。")
        if entry_id in seen:
            raise InvalidInputError("一次回复不能对同一事项提交重复变更。")
        seen.add(entry_id)
        result.append(ScheduleChange(entry_id, revision, action, tuple(updates.items())))
    return tuple(result)
