"""两张卡与主控共用的桌面偏好；密钥不在偏好中保存。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.schedule import ScheduleRepository
from experience_core.application.storage import StorageService
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import InvalidInputError


class ThemeMode(StrEnum):
    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"


@dataclass(frozen=True)
class DesktopPreferences:
    theme: ThemeMode = ThemeMode.SYSTEM
    schedule_pinned: bool = False
    dialogue_pinned: bool = False
    schedule_compact: bool = False
    input_rows: int = 2
    reminder_card: bool = True
    system_notification: bool = False
    reminder_sound: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.theme, ThemeMode):
            raise InvalidInputError("主题必须是跟随系统、日间或夜间。")
        for field in fields(self):
            if (
                field.name not in {"theme", "input_rows"}
                and type(getattr(self, field.name)) is not bool
            ):
                raise InvalidInputError("桌面开关必须为布尔值。")
        if type(self.input_rows) is not int or self.input_rows not in (2, 4, 6):
            raise InvalidInputError("输入框高度只能是 2、4 或 6 行。")
        if not self.reminder_card and not self.system_notification:
            raise InvalidInputError("请至少保留一种提醒方式。")


def parse_preferences(raw: str) -> DesktopPreferences:
    try:
        data: object = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise InvalidInputError("桌面设置无法解析。") from exc
    if not isinstance(data, dict) or set(data) - {
        field.name for field in fields(DesktopPreferences)
    }:
        raise InvalidInputError("桌面设置字段无效。")
    defaults = asdict(DesktopPreferences())
    values = {**defaults, **data}
    try:
        theme = ThemeMode(values["theme"])
    except (ValueError, TypeError) as exc:
        raise InvalidInputError("桌面主题设置无效。") from exc

    def boolean(name: str) -> bool:
        value = values[name]
        if type(value) is not bool:
            raise InvalidInputError("桌面开关必须为布尔值。")
        return value

    rows = values["input_rows"]
    if type(rows) is not int:
        raise InvalidInputError("输入框高度必须为整数。")
    return DesktopPreferences(
        theme,
        boolean("schedule_pinned"),
        boolean("dialogue_pinned"),
        boolean("schedule_compact"),
        rows,
        boolean("reminder_card"),
        boolean("system_notification"),
        boolean("reminder_sound"),
    )


class DesktopPreferenceStore:
    def __init__(self, storage: StorageService, context: WriteContext) -> None:
        self.storage, self.context = storage, context

    def load(self) -> DesktopPreferences:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            row = connection.raw.execute(
                "SELECT payload FROM desktop_preference WHERE preference_id='desktop'"
            ).fetchone()
        return DesktopPreferences() if row is None else parse_preferences(str(row["payload"]))

    def save(self, preferences: DesktopPreferences) -> None:
        self.context.require(Capability.WRITE)
        payload = json.dumps(asdict(preferences), ensure_ascii=False, sort_keys=True)
        now = datetime.now(UTC).isoformat()
        with self.storage.open() as connection, transaction(connection.raw):
            row = connection.raw.execute(
                "SELECT payload FROM desktop_preference WHERE preference_id='desktop'"
            ).fetchone()
            if row is not None and str(row["payload"]) == payload:
                return
            previous = (
                DesktopPreferences() if row is None else parse_preferences(str(row["payload"]))
            )
            changed = [
                field.name
                for field in fields(preferences)
                if getattr(previous, field.name) != getattr(preferences, field.name)
            ]
            connection.raw.execute(
                "INSERT INTO desktop_preference(preference_id,payload,updated_at) VALUES('desktop',?,?) ON CONFLICT(preference_id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
                (payload, now),
            )
            ScheduleRepository(connection.raw).event(
                uuid4().hex, "desktop_preferences_changed", "desktop", ",".join(changed), now
            )
