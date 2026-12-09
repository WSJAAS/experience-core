"""备忘与技能共用的标签，以及技能修订的展示元信息。"""

from __future__ import annotations

from dataclasses import dataclass

from experience_core.errors import InvalidInputError


def normalize_tags(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 12:
        raise InvalidInputError("标签应为列表，最多 12 个。")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise InvalidInputError("标签必须是文字。")
        name = item.strip().lstrip("#").casefold()
        if not name or len(name) > 40 or any(c in name for c in "\r\n,，"):
            raise InvalidInputError("单个标签须为 1—40 字，不含换行或逗号。")
        if name not in result:
            result.append(name)
    return tuple(result)


@dataclass(frozen=True)
class SkillMetadata:
    title: str
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.title.strip() or len(self.title) > 200:
            raise InvalidInputError("技能名称须为 1—200 字。")
        object.__setattr__(self, "title", self.title.strip())
        object.__setattr__(self, "tags", normalize_tags(self.tags))
