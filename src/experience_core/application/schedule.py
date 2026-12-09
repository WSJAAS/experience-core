"""本机日程用例：输入落库、AI 提取、排期、反馈与提醒。"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from experience_core.adapters.sqlite.catalog import CatalogRepository
from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.repository import SourceRepository
from experience_core.adapters.sqlite.schedule import InboxItem, ScheduleRepository
from experience_core.application.storage import StorageService
from experience_core.application.writes import REGISTER_SOURCE_ACTION, WriteCoordinator
from experience_core.domain.conversation import ConversationRequest, Extraction
from experience_core.domain.schedule import (
    EntryKind,
    EntryState,
    ReminderState,
    ScheduleEntry,
    has_conflict_note,
    instant,
    parse_draft,
    plan_entries,
    reminder_outcome,
    reminder_time,
)
from experience_core.domain.screening import screen_text
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import (
    ExperienceCoreError,
    IdempotencyConflictError,
    InvalidInputError,
    RevisionConflictError,
)


class ScheduleService:
    def __init__(self, storage: StorageService, context: WriteContext) -> None:
        self.storage = storage
        self.context = context

    def entries(self) -> tuple[ScheduleEntry, ...]:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            return ScheduleRepository(connection.raw).entries()

    def inbox(self) -> tuple[InboxItem, ...]:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            return ScheduleRepository(connection.raw).inbox()

    def logs(self) -> tuple[str, ...]:
        with self.storage.open() as connection:
            return ScheduleRepository(connection.raw).recent_events()

    def record_desktop_event(self, action: str, detail: str = "") -> None:
        """桌面生命周期与通道结果留痕；调用方只传状态，不传正文或密钥。"""
        self.context.require(Capability.WRITE)
        with self.storage.open() as connection, transaction(connection.raw):
            ScheduleRepository(connection.raw).event(
                uuid4().hex, action, "desktop", detail, datetime.now(UTC).isoformat()
            )

    def read_input(self, input_id: str) -> InboxItem:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            items = ScheduleRepository(connection.raw).inbox(input_id)
        if not items:
            raise InvalidInputError("输入不存在。")
        return items[0]

    def submit(
        self,
        text: str,
        input_id: str,
        *,
        now: datetime | None = None,
        conversation_id: str = "default",
    ) -> None:
        self.context.require(Capability.WRITE)
        if not text.strip() or len(text) > 12000 or not input_id.strip():
            raise InvalidInputError("请输入 1—12000 字的备忘或待办。")
        received = now or datetime.now().astimezone()
        if received.utcoffset() is None or not conversation_id.strip():
            raise InvalidInputError("输入必须包含有效时区和会话标识。")
        timestamp = received.astimezone(UTC).isoformat()
        status = "restricted" if screen_text(text).restricted else "pending"
        with self.storage.open() as connection:
            existing = ScheduleRepository(connection.raw).inbox(input_id)
        if existing:
            if existing[0].text != text or existing[0].conversation_id != conversation_id:
                raise IdempotencyConflictError("输入标识已被其他内容或会话占用。")
            return
        source_revision: int | None = None
        source_id = "memo-" + input_id
        if status != "restricted":
            writer = WriteCoordinator(StorageService(self.storage.paths, text_collection="memos"))
            source = writer.register_source(
                context=self.context,
                key=IdempotencyKey(
                    self.context.subject_id, REGISTER_SOURCE_ACTION, "memo-" + input_id
                ),
                source_id=source_id,
                display_name=text[:60],
                payload=text.encode("utf-8"),
                origin_uri="conversation:" + conversation_id,
                now=timestamp,
            )
            source_revision = source.revision
            with self.storage.open() as connection:
                first_received = (
                    SourceRepository(connection.raw)
                    .get_source(source_id, source_revision)
                    .imported_at
                )
            received = instant(first_received).astimezone(received.tzinfo)
            timestamp = received.astimezone(UTC).isoformat()
        with self.storage.open() as connection, transaction(connection.raw):
            repo = ScheduleRepository(connection.raw)
            already = bool(repo.inbox(input_id))
            repo.add_input(
                input_id,
                text,
                timestamp,
                status,
                conversation_id=conversation_id,
                received_at_local=received.isoformat(),
            )
            if source_revision is not None:
                CatalogRepository(connection.raw).link_input(input_id, source_id, source_revision)
            if not already:
                repo.event(f"input-{input_id}", "input_saved", input_id, status, timestamp)

    def converse(
        self,
        input_id: str,
        interpreter: Callable[[ConversationRequest], Extraction],
        *,
        selected_entry_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        """供桌面和手机共用的对话入口；上下文有界，修改必须来自本次可见版本。

        ``now`` 是可注入的处理时钟，与 ``process`` 同一口径。排期要判断「哪些安排
        正在进行」，用真实系统时钟会让这条路径无法固定复现——测试只能依赖运行时刻
        碰巧落进某个区间，也就证明不了进行中的行为（评审：回归证据缺口）。
        """
        item = self.read_input(input_id)
        entries = self.entries()
        selected = next((e for e in entries if e.entry_id == selected_entry_id), None)
        relevant = tuple(e for e in entries if e.state is EntryState.OPEN)[-60:]
        if selected is not None and selected not in relevant:
            relevant = relevant[-59:] + (selected,)
        with self.storage.open() as connection:
            messages = ScheduleRepository(connection.raw).conversation(input_id)
        request = ConversationRequest(
            item.text, item.received_at_local, relevant, messages, selected_entry_id
        )
        versions = {e.entry_id: e.revision for e in relevant}

        def interpret(_: str) -> Extraction:
            result = interpreter(request)
            for change in result.changes:
                if versions.get(change.entry_id) != change.revision:
                    raise InvalidInputError("AI 修改了本次上下文以外的事项或版本，未应用。")
            return result

        self.process(input_id, interpret, now=now)

    def process(
        self,
        input_id: str,
        extractor: Callable[[str], Extraction],
        *,
        now: datetime | None = None,
    ) -> None:
        """先保存尝试，再在事务外联网；失败保留输入，不自动重试。"""
        self.context.require(Capability.WRITE)
        stamp = (now or datetime.now(UTC)).isoformat()
        with self.storage.open() as connection, transaction(connection.raw):
            repo = ScheduleRepository(connection.raw)
            found = repo.inbox(input_id)
            if not found:
                raise InvalidInputError("输入不存在。")
            item = found[0]
            if item.status == "done":
                return
            if item.status in {"running", "restricted"}:
                raise InvalidInputError("该输入正在处理或已受限，不能发送模型。")
            repo.set_input(input_id, "running")
            repo.event(uuid4().hex, "processing_started", input_id, "", stamp)
        try:
            result = extractor(item.text)
            timestamp = now or datetime.now(UTC)
            with self.storage.open() as connection, transaction(connection.raw):
                repo = ScheduleRepository(connection.raw)
                current = repo.entries()
                if len(current) + len(result.drafts) > 1000:
                    raise InvalidInputError("试用版记录上限为 1000 条。")
                additions = tuple(
                    ScheduleEntry(
                        entry_id=f"{input_id}:{index}",
                        input_id=input_id,
                        draft=draft,
                        created_at=timestamp.isoformat(),
                    )
                    for index, draft in enumerate(result.drafts)
                )
                modified = list(current)
                requires_replan = any(entry.draft.kind is not EntryKind.MEMO for entry in additions)
                for change in result.changes:
                    index = next(
                        (i for i, e in enumerate(modified) if e.entry_id == change.entry_id), None
                    )
                    if index is None or modified[index].revision != change.revision:
                        raise RevisionConflictError("对话处理期间日程已变化，请重试这条消息。")
                    old = modified[index]
                    if change.action == "update":
                        patch = dict(change.updates)
                        constraint_fields = {"earliest_start", "latest_end", "start_options"}
                        target_is_reminder = patch.get("kind", old.draft.kind) == EntryKind.REMINDER
                        if set(patch) & constraint_fields:
                            patch.setdefault("fixed_start", None)
                            patch.setdefault("remind_at", None)
                        elif patch.get("fixed_start") or (
                            target_is_reminder and patch.get("remind_at")
                        ):
                            patch.update(earliest_start=None, latest_end=None, start_options=[])
                        draft = parse_draft({**asdict(old.draft), **patch})
                        time_changed = bool(
                            set(patch) & {"fixed_start", "kind", *constraint_fields}
                        ) or (target_is_reminder and "remind_at" in patch)
                        requires_replan |= time_changed or bool(
                            set(patch) & {"minutes", "priority", "deadline"}
                        )
                        reminder_changed = time_changed or "remind_at" in patch
                        modified[index] = replace(
                            old,
                            draft=draft,
                            planned_start=None if time_changed else old.planned_start,
                            not_before=None if time_changed else old.not_before,
                            reminder=ReminderState.PENDING if reminder_changed else old.reminder,
                            snoozed_until=None if reminder_changed else old.snoozed_until,
                        )
                    else:
                        if change.action == "complete" and old.draft.kind is not EntryKind.TASK:
                            raise InvalidInputError("只有备忘事件需要完成；时间事件无需勾选。")
                        requires_replan |= old.draft.kind is not EntryKind.MEMO
                        modified[index] = replace(
                            old,
                            state=EntryState.DONE
                            if change.action == "complete"
                            else EntryState.CANCELLED,
                        )
                proposed = tuple(modified) + additions
                planned = plan_entries(proposed, timestamp) if requires_replan else proposed
                self._save_plan(repo, current, planned)
                affected_ids = {e.entry_id for e in additions} | {
                    c.entry_id for c in result.changes
                }
                affected = tuple(e for e in planned if e.entry_id in affected_ids)
                # 只报告**本次输入新产生**的冲突，而不是当前所有冲突。
                #
                # 早先的写法把全局冲突项无条件附在回执末尾，产生三个真实问题（评审 P2）：
                # 一是纯查询（如「明天有什么安排」）会因为系统里存在与本次无关的旧冲突
                # 而顶替掉模型给出的正常答复；二是同一轮里被修改的两项如果互相重叠，
                # 它们同时在受影响项与被去重的冲突项里，结果谁都提示不到；三是已取消
                # 事项的残留告警会被当作当前问题继续报出。
                #
                # 判据是「现在有冲突说明，而排期前没有」：这才是这次输入造成的后果。
                # 另外，本次显式修改的项即便原本就带着冲突，也要在它自己的那一行提示，
                # 因为用户刚刚动过它。
                was_conflicted = {e.entry_id for e in current if has_conflict_note(e.reason)}
                newly_conflicted = tuple(
                    e
                    for e in planned
                    if has_conflict_note(e.reason) and e.entry_id not in was_conflicted
                )
                if affected:
                    receipt = self._receipt(affected, conflicted=newly_conflicted)
                else:
                    # 没有受影响项就是一次查询或纯备注：模型的答复是主体内容，冲突只在
                    # 确实由本次产生时追加，不能反过来把答复挤掉。
                    base = result.reply or "已保存这条备忘。"
                    extra = self._conflict_lines(newly_conflicted, shown=frozenset())
                    receipt = "\n".join((base, *extra)) if extra else base
                tags = tuple(dict.fromkeys(tag for e in affected for tag in e.draft.tags))
                CatalogRepository(connection.raw).tag_input(input_id, tags)
                repo.set_input(
                    input_id,
                    "done",
                    model=result.model,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    reply=receipt,
                )
                repo.event(
                    uuid4().hex,
                    "processing_applied",
                    input_id,
                    f"items={len(additions)}; changes={len(result.changes)}; model={result.model}",
                    timestamp.isoformat(),
                )
        except Exception as exc:
            # 未预期故障同样保存失败状态，但不把异常正文（可能含输入/密钥）写进日志。
            code = exc.code.value if isinstance(exc, ExperienceCoreError) else type(exc).__name__
            with self.storage.open() as connection, transaction(connection.raw):
                repo = ScheduleRepository(connection.raw)
                repo.set_input(input_id, "failed", error=code)
                repo.event(uuid4().hex, "processing_failed", input_id, code, stamp)
            raise

    @staticmethod
    def _conflict_lines(
        conflicted: tuple[ScheduleEntry, ...], *, shown: frozenset[str]
    ) -> list[str]:
        """列出尚未在正文出现过的冲突事项。

        ``shown`` 是正文已经逐项说明过的事项（本次受影响的那些）。同一轮里被修改的
        两项互相重叠时，它们各自那一行已经写下安排与冲突，不重复追加；而**被挤掉
        排期**的第三方不在正文里，必须单独提示，否则用户只看到「已安排」，不知道
        另一项已经排不下（评审 P2）。
        """
        lines: list[str] = []
        for entry in conflicted:
            if entry.entry_id in shown:
                continue
            if entry.planned_start is None:
                lines.append(f"注意：{entry.draft.title} 排不下，与另一项安排冲突。")
            else:
                lines.append(f"注意：{entry.draft.title} 与另一项安排时间重叠。")
        return lines

    @staticmethod
    def _receipt(
        entries: tuple[ScheduleEntry, ...], *, conflicted: tuple[ScheduleEntry, ...] = ()
    ) -> str:
        """生成回执；本次受影响的冲突项在**它自己那一行**就地提示。

        早先把冲突项统一附在末尾并按 entry_id 去重，结果「同一轮修改两项且它们互相
        重叠」时两条都命中该去重条件而双双被跳过，回执只说「已安排」（评审 P2）。
        因此改为：正文逐项说明时就带上冲突标记，末尾只补正文没提到的项。
        """
        lines: list[str] = []
        for entry in entries:
            name = entry.draft.title
            conflict = has_conflict_note(entry.reason)
            if entry.state is EntryState.DONE:
                lines.append(f"已完成：{name}。相关提醒已取消。")
            elif entry.state is EntryState.CANCELLED:
                lines.append(f"已取消：{name}。")
            elif entry.draft.kind is EntryKind.MEMO:
                lines.append(f"已记下：{name}。没有加入日程。")
            elif entry.planned_start:
                local_start = instant(entry.planned_start).astimezone()
                start = (
                    local_start.strftime("%Y-%m-%d %H:%M")
                    + "（周"
                    + "一二三四五六日"[local_start.weekday()]
                    + "）"
                )
                if entry.draft.kind is EntryKind.REMINDER:
                    reason = "（按空闲时间自动安排）" if "空闲" in entry.reason else ""
                    lines.append(f"会在 {start} 提醒你：{name}{reason}。")
                else:
                    duration = (
                        "耗时未知"
                        if entry.draft.minutes is None
                        else f"{entry.draft.minutes} 分钟"
                        + ("（估计）" if entry.draft.estimated else "")
                    )
                    reason = "（按空闲时间自动安排）" if "空闲" in entry.reason else ""
                    end_label = ""
                    if entry.draft.minutes is not None:
                        end = local_start + timedelta(minutes=entry.draft.minutes)
                        end_label = " 至 " + end.strftime(
                            "%H:%M" if end.date() == local_start.date() else "%Y-%m-%d %H:%M"
                        )
                    note = "（与另一项安排时间重叠，需要调整）" if conflict else ""
                    lines.append(f"已安排：{name}，{start}{end_label}，{duration}{reason}{note}。")
                    if entry.draft.remind_at:
                        reminder_label = (
                            instant(entry.draft.remind_at).astimezone().strftime("%Y-%m-%d %H:%M")
                        )
                        lines.append(f"提醒：{reminder_label}。")
            else:
                note = "（与另一项安排冲突，需要调整）" if conflict else ""
                lines.append(f"已保存：{name}。{entry.reason}{note}")
        lines.extend(
            ScheduleService._conflict_lines(
                conflicted, shown=frozenset(entry.entry_id for entry in entries)
            )
        )
        return "\n".join(lines)

    def act(
        self,
        entry_id: str,
        revision: int,
        action: str,
        request_id: str,
        *,
        minutes: int = 15,
        now: datetime | None = None,
    ) -> None:
        self.context.require(Capability.WRITE)
        if action not in {"done", "cancel", "postpone", "snooze"} or not request_id.strip():
            raise InvalidInputError("未知日程操作。")
        if type(minutes) is not int or not 1 <= minutes <= 1440:
            raise InvalidInputError("推迟时间应为 1—1440 分钟。")
        timestamp = now or datetime.now(UTC)
        if timestamp.utcoffset() is None:
            raise InvalidInputError("操作时钟必须包含时区。")
        request = json.dumps([entry_id, revision, action, minutes], separators=(",", ":"))
        with self.storage.open() as connection, transaction(connection.raw):
            repo = ScheduleRepository(connection.raw)
            if repo.replayed(request_id, request):
                return
            current = repo.entries()
            selected = next((item for item in current if item.entry_id == entry_id), None)
            if selected is None:
                raise InvalidInputError("日程不存在。")
            if selected.revision != revision:
                raise RevisionConflictError("日程已更新，请刷新。")
            if action == "done" and selected.draft.kind is not EntryKind.TASK:
                raise InvalidInputError("只有备忘事件需要完成；时间事件无需勾选。")
            if action == "snooze":
                if selected.state is not EntryState.OPEN or reminder_time(selected) is None:
                    raise InvalidInputError("只能延后尚未完成且已有安排的提醒。")
                changed = replace(
                    selected,
                    snoozed_until=(timestamp + timedelta(minutes=minutes)).isoformat(),
                    reminder=ReminderState.PENDING,
                )
                self._save_plan(
                    repo,
                    current,
                    tuple(changed if item.entry_id == entry_id else item for item in current),
                )
                repo.event(request_id, action, request, entry_id, timestamp.isoformat())
                return
            if action == "postpone":
                base_time = (
                    max(timestamp, instant(selected.planned_start))
                    if selected.planned_start
                    else timestamp
                )
                changed = replace(
                    selected,
                    state=EntryState.OPEN,
                    planned_start=None,
                    draft=replace(
                        selected.draft,
                        fixed_start=(base_time + timedelta(minutes=minutes)).isoformat()
                        if selected.draft.kind is EntryKind.EVENT
                        else None,
                        remind_at=(base_time + timedelta(minutes=minutes)).isoformat()
                        if selected.draft.kind is EntryKind.REMINDER
                        else None,
                        earliest_start=None,
                        latest_end=None,
                        start_options=(),
                    ),
                    reminder=ReminderState.PENDING,
                    snoozed_until=None,
                    not_before=(base_time + timedelta(minutes=minutes)).isoformat(),
                )
            else:
                changed = replace(
                    selected,
                    state=EntryState.DONE if action == "done" else EntryState.CANCELLED,
                )
            proposed = tuple(changed if item.entry_id == entry_id else item for item in current)
            self._save_plan(repo, current, plan_entries(proposed, timestamp))
            repo.event(request_id, action, request, entry_id, timestamp.isoformat())

    def poll_reminders(
        self,
        notify: Callable[[ScheduleEntry], None],
        *,
        now: datetime | None = None,
    ) -> None:
        """先领取本次提醒，发送后记录结果；中断状态保留为不确定，不假称已读。"""
        self.context.require(Capability.WRITE)
        timestamp = now or datetime.now(UTC)
        for candidate in self.entries():
            outcome = reminder_outcome(candidate, timestamp)
            if outcome is None:
                continue
            with self.storage.open() as connection, transaction(connection.raw):
                repo = ScheduleRepository(connection.raw)
                latest = next(e for e in repo.entries() if e.entry_id == candidate.entry_id)
                if latest.revision != candidate.revision:
                    continue
                claimed = replace(
                    latest,
                    revision=latest.revision + 1,
                    reminder=ReminderState.MISSED
                    if outcome is ReminderState.MISSED
                    else ReminderState.SENDING,
                )
                repo.save(claimed, latest.revision)
                repo.event(
                    uuid4().hex,
                    "reminder_" + claimed.reminder.value,
                    candidate.entry_id,
                    "",
                    timestamp.isoformat(),
                )
            if outcome is ReminderState.MISSED:
                continue
            error: Exception | None = None
            try:
                notify(claimed)
            except Exception as exc:
                error = exc
            with self.storage.open() as connection, transaction(connection.raw):
                repo = ScheduleRepository(connection.raw)
                current = next(e for e in repo.entries() if e.entry_id == claimed.entry_id)
                if current.revision == claimed.revision:
                    final = ReminderState.SENT if error is None else ReminderState.MISSED
                    repo.save(
                        replace(current, revision=current.revision + 1, reminder=final),
                        current.revision,
                    )
                repo.event(
                    uuid4().hex,
                    "reminder_result",
                    claimed.entry_id,
                    "triggered" if error is None else "failed",
                    timestamp.isoformat(),
                )
            if error is not None:
                raise error

    def recover(self) -> None:
        """启动时标记被中断的尝试，保留数据；不自动重新调用模型。"""
        self.context.require(Capability.WRITE)
        with self.storage.open() as connection, transaction(connection.raw):
            repo = ScheduleRepository(connection.raw)
            now = datetime.now(UTC).isoformat()
            for item in repo.inbox():
                if item.status == "running":
                    repo.set_input(item.input_id, "failed", error="INTERRUPTED_RESULT_UNKNOWN")
                    repo.event(uuid4().hex, "processing_interrupted", item.input_id, "", now)
            for entry in repo.entries():
                if entry.reminder is ReminderState.SENDING:
                    repo.save(
                        replace(entry, revision=entry.revision + 1, reminder=ReminderState.MISSED),
                        entry.revision,
                    )
                    repo.event(
                        uuid4().hex,
                        "reminder_interrupted",
                        entry.entry_id,
                        "delivery_unknown; no replay",
                        now,
                    )
            repo.event(uuid4().hex, "app_started", "", "", now)

    @staticmethod
    def _save_plan(
        repo: ScheduleRepository,
        before: tuple[ScheduleEntry, ...],
        after: tuple[ScheduleEntry, ...],
    ) -> None:
        previous = {item.entry_id: item for item in before}
        for item in after:
            old = previous.get(item.entry_id)
            if old == item:
                continue
            updated = item if old is None else replace(item, revision=old.revision + 1)
            repo.save(updated, None if old is None else old.revision)
            detail = json.dumps(
                {
                    "entry_id": item.entry_id,
                    "revision": updated.revision,
                    "previous_start": None if old is None else old.planned_start,
                    "start": updated.planned_start,
                    "state": updated.state.value,
                },
                ensure_ascii=False,
            )
            repo.event(
                uuid4().hex, "plan_changed", item.entry_id, detail, datetime.now(UTC).isoformat()
            )
