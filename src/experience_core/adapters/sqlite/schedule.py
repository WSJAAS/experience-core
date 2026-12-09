"""日程的 SQLite 读写；与已有数据库共享事务、迁移和备份。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass

from experience_core.domain.schedule import (
    EntryState,
    ReminderState,
    ScheduleEntry,
    optional_time,
    parse_draft,
    text_value,
)
from experience_core.errors import (
    IdempotencyConflictError,
    InvalidInputError,
    RevisionConflictError,
)


@dataclass(frozen=True)
class InboxItem:
    input_id: str
    text: str
    status: str
    created_at: str
    model: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    error: str | None
    conversation_id: str = "default"
    received_at_local: str = ""
    reply: str = ""


def _entry(raw: str) -> ScheduleEntry:
    data: object = json.loads(raw)
    if not isinstance(data, dict):
        raise InvalidInputError("日程记录损坏。")
    revision = data.get("revision")
    if type(revision) is not int or revision < 1:
        raise InvalidInputError("日程版本损坏。")
    return ScheduleEntry(
        entry_id=text_value(data.get("entry_id"), "entry_id"),
        input_id=text_value(data.get("input_id"), "input_id"),
        draft=parse_draft(data.get("draft")),
        created_at=text_value(data.get("created_at"), "created_at"),
        revision=revision,
        state=EntryState(text_value(data.get("state"), "state")),
        planned_start=optional_time(data.get("planned_start")),
        not_before=optional_time(data.get("not_before")),
        reminder=ReminderState(text_value(data.get("reminder"), "reminder")),
        reason=str(data.get("reason", "")),
        snoozed_until=optional_time(data.get("snoozed_until")),
    )


class ScheduleRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def entries(self) -> tuple[ScheduleEntry, ...]:
        rows = self.connection.execute(
            "SELECT payload FROM schedule_entry ORDER BY created_at, entry_id LIMIT 1001"
        ).fetchall()
        if len(rows) > 1000:
            raise InvalidInputError("试用版最多展示 1000 条记录，请先备份后整理。")
        return tuple(_entry(str(row["payload"])) for row in rows)

    def save(self, entry: ScheduleEntry, previous_revision: int | None) -> None:
        payload = json.dumps(asdict(entry), ensure_ascii=False, sort_keys=True)
        if previous_revision is None:
            self.connection.execute(
                "INSERT INTO schedule_entry(entry_id,input_id,revision,created_at,payload)"
                " VALUES(?,?,?,?,?)",
                (entry.entry_id, entry.input_id, entry.revision, entry.created_at, payload),
            )
        else:
            cursor = self.connection.execute(
                "UPDATE schedule_entry SET revision=?,payload=? WHERE entry_id=? AND revision=?",
                (entry.revision, payload, entry.entry_id, previous_revision),
            )
            if cursor.rowcount != 1:
                raise RevisionConflictError("日程已变化，请刷新后重试。")

    def inbox(self, input_id: str | None = None) -> tuple[InboxItem, ...]:
        where = "" if input_id is None else " WHERE input_id=?"
        args = () if input_id is None else (input_id,)
        rows = self.connection.execute(
            "SELECT * FROM schedule_input" + where + " ORDER BY created_at DESC LIMIT 200", args
        ).fetchall()
        return tuple(
            InboxItem(
                input_id=str(row["input_id"]),
                text=str(row["input_text"]),
                status=str(row["status"]),
                created_at=str(row["created_at"]),
                model=None if row["model"] is None else str(row["model"]),
                prompt_tokens=row["prompt_tokens"],
                completion_tokens=row["completion_tokens"],
                error=None if row["error"] is None else str(row["error"]),
                conversation_id=str(row["conversation_id"]),
                received_at_local=str(row["received_at_local"]) or str(row["created_at"]),
                reply=str(row["reply"]),
            )
            for row in rows
        )

    def add_input(
        self,
        input_id: str,
        text: str,
        now: str,
        status: str,
        *,
        conversation_id: str = "default",
        received_at_local: str | None = None,
    ) -> None:
        existing = self.inbox(input_id)
        if existing:
            if existing[0].text != text or existing[0].conversation_id != conversation_id:
                raise IdempotencyConflictError("输入标识已被不同内容占用。")
            return
        self.connection.execute(
            "INSERT INTO schedule_input(input_id,input_text,status,created_at,conversation_id,received_at_local) VALUES(?,?,?,?,?,?)",
            (input_id, text, status, now, conversation_id, received_at_local or now),
        )

    def set_input(
        self,
        input_id: str,
        status: str,
        *,
        model: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        error: str | None = None,
        reply: str = "",
    ) -> None:
        cursor = self.connection.execute(
            "UPDATE schedule_input SET status=?,model=?,prompt_tokens=?,completion_tokens=?,error=?,reply=?"
            " WHERE input_id=?",
            (status, model, prompt_tokens, completion_tokens, error, reply, input_id),
        )
        if cursor.rowcount != 1:
            raise InvalidInputError("输入记录不存在。")

    def conversation(self, input_id: str) -> tuple[tuple[str, str], ...]:
        rows = self.connection.execute(
            "SELECT input_text,reply FROM schedule_input WHERE conversation_id=(SELECT conversation_id"
            " FROM schedule_input WHERE input_id=?) AND rowid<(SELECT rowid FROM schedule_input WHERE input_id=?)"
            " AND status='done' ORDER BY rowid DESC LIMIT 8",
            (input_id, input_id),
        ).fetchall()
        messages: list[tuple[str, str]] = []
        for row in reversed(rows):
            messages.append(("user", str(row["input_text"])[:1500]))
            if row["reply"]:
                messages.append(("assistant", str(row["reply"])[:1500]))
        return tuple(messages)

    def replayed(self, request_id: str, request: str) -> bool:
        row = self.connection.execute(
            "SELECT request FROM schedule_event WHERE request_id=?", (request_id,)
        ).fetchone()
        if row is None:
            return False
        if str(row["request"]) != request:
            raise IdempotencyConflictError("同一操作标识不能用于不同操作。")
        return True

    def event(self, request_id: str, action: str, request: str, detail: str, now: str) -> None:
        self.connection.execute(
            "INSERT INTO schedule_event(request_id,action,request,detail,occurred_at)"
            " VALUES(?,?,?,?,?)",
            (request_id, action, request, detail, now),
        )

    def recent_events(self) -> tuple[str, ...]:
        rows = self.connection.execute(
            "SELECT occurred_at,action,detail FROM schedule_event ORDER BY sequence DESC LIMIT 100"
        ).fetchall()
        return tuple(f"{row['occurred_at']} {row['action']} {row['detail']}" for row in rows)
