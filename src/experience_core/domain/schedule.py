"""日程试用版的数据与排期规则；时间统一保存为 UTC。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from experience_core.domain.catalog import normalize_tags
from experience_core.errors import InvalidInputError

# 冲突告警的固定文案。它由 ``_flag_live_conflicts`` **独占维护**：每次排期都按当前
# 区间重新设置或清除，因此必须是一个可精确识别的常量，而不能靠子串猜测。
#
# 为什么必须能清除：``reason`` 会随条目一起持久化。若只追加不撤销，用户缩短活动或
# 取消另一项、冲突其实已经解除之后，旧告警仍会一直显示（评审 P2）。判定必须同时
# 负责「加」和「去」，才和当前实际区间一致。
CONFLICT_REASON: str = "与另一项安排重叠，需要调整。"
# 既有的固定安排被挤出排期时的说明。它与上面那条描述的是**同一类**问题（时间冲突），
# 只是发生在排期阶段、而且已经指明了「固定安排」。两者必须一起识别：只认其中一条会
# 让另一条路径产生的冲突在日常入口里看不见（评审 P2）。
FIXED_CONFLICT_REASON: str = "固定安排与已有安排重叠，需要调整。"
# 所有表示「时间冲突」的文案。判断冲突一律用它，不要在调用方各自写子串判断。
CONFLICT_NOTES: tuple[str, ...] = (FIXED_CONFLICT_REASON, CONFLICT_REASON)


def has_conflict_note(reason: str) -> bool:
    """该说明是否包含冲突告警（任一种文案）。"""
    return any(note in reason for note in CONFLICT_NOTES)


class EntryKind(StrEnum):
    TASK = "task"
    EVENT = "event"
    MEMO = "memo"
    REMINDER = "reminder"


class EntryState(StrEnum):
    OPEN = "open"
    DONE = "done"
    CANCELLED = "cancelled"


class ReminderState(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    MISSED = "missed"


def instant(value: str) -> datetime:
    """解析有时区的时间；不猜测无时区时间。"""
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidInputError("时间格式应为带时区的 ISO 8601。") from exc
    if result.utcoffset() is None:
        raise InvalidInputError("时间必须包含时区。")
    return result.astimezone(UTC)


def text_value(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInputError(f"{name} 不能为空。")
    return value


def optional_time(value: object) -> str | None:
    if value is None:
        return None
    return instant(text_value(value, "时间")).isoformat()


def start_options(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > 8:
        raise InvalidInputError("候选时刻应为最多 8 项的数组。")
    return tuple(sorted({instant(text_value(item, "候选时刻")).isoformat() for item in value}))


@dataclass(frozen=True)
class ScheduleDraft:
    title: str
    kind: EntryKind = EntryKind.TASK
    minutes: int | None = None
    estimated: bool = False
    priority: int = 2
    deadline: str | None = None
    fixed_start: str | None = None
    remind_at: str | None = None
    tags: tuple[str, ...] = ()
    earliest_start: str | None = None
    latest_end: str | None = None
    start_options: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.title.strip() or len(self.title) > 500:
            raise InvalidInputError("标题须为 1—500 个字符。")
        if self.minutes is not None and (
            type(self.minutes) is not int or not 1 <= self.minutes <= 1440
        ):
            raise InvalidInputError("耗时应为 1—1440 分钟或未知。")
        if type(self.priority) is not int or not 1 <= self.priority <= 3:
            raise InvalidInputError("优先级应为 1—3。")
        if type(self.estimated) is not bool:
            raise InvalidInputError("estimated 必须为布尔值。")
        object.__setattr__(self, "tags", normalize_tags(self.tags))
        object.__setattr__(self, "start_options", start_options(self.start_options))
        if self.start_options and (
            self.fixed_start is not None
            or (self.kind is EntryKind.REMINDER and self.remind_at is not None)
        ):
            raise InvalidInputError("候选时刻不能和明确时刻同时指定。")
        for value in (
            self.deadline,
            self.fixed_start,
            self.remind_at,
            self.earliest_start,
            self.latest_end,
        ):
            if value is not None:
                instant(value)
        if (
            self.earliest_start
            and self.latest_end
            and instant(self.earliest_start) >= instant(self.latest_end)
        ):
            raise InvalidInputError("可安排时段的结束必须晚于开始。")


def parse_draft(value: object) -> ScheduleDraft:
    """校验模型的结构化单项，不把未知耗时改成默认承诺。"""
    if not isinstance(value, dict):
        raise InvalidInputError("日程项必须为 JSON 对象。")
    title = text_value(value.get("title"), "title")
    try:
        kind = EntryKind(text_value(value.get("kind"), "kind"))
    except ValueError as exc:
        raise InvalidInputError("kind 只能是 task、event、memo 或 reminder。") from exc
    minutes = value.get("minutes")
    if minutes is not None and type(minutes) is not int:
        raise InvalidInputError("minutes 必须为整数或 null。")
    estimated = value.get("estimated", False)
    priority = value.get("priority", 2)
    if type(estimated) is not bool or type(priority) is not int:
        raise InvalidInputError("estimated/priority 类型错误。")
    return ScheduleDraft(
        title=title,
        kind=kind,
        minutes=minutes,
        estimated=estimated,
        priority=priority,
        deadline=optional_time(value.get("deadline")),
        fixed_start=optional_time(value.get("fixed_start")),
        remind_at=optional_time(value.get("remind_at")),
        tags=normalize_tags(value.get("tags", [])),
        earliest_start=optional_time(value.get("earliest_start")),
        latest_end=optional_time(value.get("latest_end")),
        start_options=start_options(value.get("start_options")),
    )


@dataclass(frozen=True)
class ScheduleEntry:
    entry_id: str
    input_id: str
    draft: ScheduleDraft
    created_at: str
    revision: int = 1
    state: EntryState = EntryState.OPEN
    planned_start: str | None = None
    not_before: str | None = None
    reminder: ReminderState = ReminderState.PENDING
    reason: str = ""
    snoozed_until: str | None = None


def plan_entries(entries: tuple[ScheduleEntry, ...], now: datetime) -> tuple[ScheduleEntry, ...]:
    """单用户串行排期：固定时间不移动；其余按优先级、截止时间安排。

    为提前五分钟的提醒留出一分钟余量。缺耗时的事项仍保存，明确显示未排期。
    """
    if now.utcoffset() is None:
        raise InvalidInputError("排期时钟必须包含时区。")
    now = now.astimezone(UTC)
    baseline = (now + timedelta(minutes=6)).replace(second=0, microsecond=0)
    if baseline < now + timedelta(minutes=6):
        baseline += timedelta(minutes=1)
    planned: dict[str, ScheduleEntry] = {}
    occupied: list[tuple[datetime, datetime]] = []
    flexible: list[ScheduleEntry] = []
    flexible_reminders: list[ScheduleEntry] = []

    def assign(entry: ScheduleEntry, start: datetime | None, reason: str) -> None:
        value = None if start is None else start.isoformat()
        reminder = entry.reminder if value == entry.planned_start else ReminderState.PENDING
        planned[entry.entry_id] = replace(
            entry,
            planned_start=value,
            reminder=reminder,
            reason=reason,
            snoozed_until=entry.snoozed_until if value == entry.planned_start else None,
        )

    for entry in sorted(entries, key=lambda item: (item.created_at, item.entry_id)):
        draft = entry.draft
        if entry.state is not EntryState.OPEN or draft.kind is EntryKind.MEMO:
            planned[entry.entry_id] = entry
            continue
        if draft.kind is EntryKind.REMINDER:
            if draft.remind_at is None and (draft.earliest_start or draft.start_options):
                if entry.planned_start is not None and (
                    instant(entry.planned_start) <= now
                    or entry.reminder is not ReminderState.PENDING
                    or entry.snoozed_until is not None
                ):
                    planned[entry.entry_id] = entry
                else:
                    flexible_reminders.append(entry)
                continue
            assign(
                entry,
                instant(draft.remind_at) if draft.remind_at else None,
                "明确时刻提醒" if draft.remind_at else "等待明确提醒时刻",
            )
            continue
        if (
            draft.kind is EntryKind.EVENT
            and entry.planned_start is not None
            and instant(entry.planned_start) <= now
        ):
            # 时间事件不等待“完成”；过去的活动不能因新待办到来再次排到未来。
            # 原时刻必须保留（挪走等于改写已发生的历史），冲突统一在排期结束后判定。
            event_start = instant(entry.planned_start)
            planned[entry.entry_id] = entry
            if draft.minutes is not None:
                occupied.append((event_start, event_start + timedelta(minutes=draft.minutes)))
            continue
        if draft.minutes is None:
            assign(
                entry,
                instant(draft.fixed_start) if draft.fixed_start else None,
                "开始时间明确，耗时未知" if draft.fixed_start else "耗时未知，保留待办。",
            )
            continue
        existing = instant(entry.planned_start) if entry.planned_start else None
        in_progress = existing is not None and existing <= now < existing + timedelta(
            minutes=draft.minutes
        )
        if draft.fixed_start is not None or in_progress:
            start = instant(draft.fixed_start) if draft.fixed_start else existing
            if start is None:
                raise InvalidInputError("已开始安排缺少开始时间。")
            end = start + timedelta(minutes=draft.minutes)
            if draft.deadline is not None and end > instant(draft.deadline):
                assign(entry, None, "固定安排超过截止时间，需要调整。")
            elif (draft.earliest_start and start < instant(draft.earliest_start)) or (
                draft.latest_end and end > instant(draft.latest_end)
            ):
                assign(entry, None, "固定安排超出指定时段，需要调整。")
            elif any(
                start < other_end and end > other_start for other_start, other_end in occupied
            ):
                assign(entry, None, "固定安排与已有安排重叠，需要调整。")
            else:
                assign(entry, start, "固定安排" if draft.fixed_start else "保留正在进行的安排")
                occupied.append((start, end))
        else:
            flexible.append(entry)

    def free_start(
        entry: ScheduleEntry, earliest: datetime, duration: timedelta
    ) -> datetime | None:
        draft = entry.draft
        lower = max(
            [earliest]
            + [instant(value) for value in (entry.not_before, draft.earliest_start) if value]
        )
        upper = min(
            [instant(value) for value in (draft.latest_end, draft.deadline) if value],
            default=datetime.max.replace(tzinfo=UTC),
        )
        if draft.start_options:
            return next(
                (
                    candidate
                    for value in draft.start_options
                    if (candidate := instant(value)) >= lower
                    and candidate + duration <= upper
                    and not any(
                        candidate < end and candidate + duration > start for start, end in occupied
                    )
                ),
                None,
            )
        start = lower
        for other_start, other_end in sorted(occupied):
            if start + duration <= other_start:
                break
            if start < other_end:
                start = other_end
        return start if start + duration <= upper else None

    for entry in sorted(
        flexible,
        key=lambda item: (
            -item.draft.priority,
            instant(item.draft.deadline)
            if item.draft.deadline
            else datetime.max.replace(tzinfo=UTC),
            item.created_at,
            item.entry_id,
        ),
    ):
        duration = timedelta(minutes=entry.draft.minutes or 0)
        start = free_start(entry, baseline, duration)
        if start is None:
            assign(entry, None, "给定时段或截止时间前排不下，保留待办。")
        else:
            reason = (
                "按空闲时间自动安排"
                if (
                    entry.draft.earliest_start
                    or entry.draft.latest_end
                    or entry.draft.start_options
                )
                else "按优先级与截止时间自动安排"
            )
            assign(entry, start, reason)
            occupied.append((start, start + duration))
    for entry in flexible_reminders:
        start = free_start(entry, now + timedelta(seconds=1), timedelta(seconds=1))
        assign(
            entry,
            start,
            "按空闲时间自动安排提醒" if start else "给定时段内没有空闲提醒时刻，保留待安排。",
        )
    _flag_live_conflicts(planned, now=now)
    return tuple(planned[entry.entry_id] for entry in entries)


def _flag_live_conflicts(planned: dict[str, ScheduleEntry], *, now: datetime) -> None:
    """按当前实际区间**设置或清除**日程重叠告警，使冲突可见也使它不再残留。

    **为什么需要单独一遍**：已开始或已过去的时间事件必须保留原时刻——挪走等于改写
    已发生的历史，也违反「不再次自动挪到未来」。于是它们既不参与重新排期，也无法
    靠移动化解冲突。若只在处理时逐项比对，两项都已开始的重叠就会互相看不见：
    各自都走「原样保留」分支，谁都不报，重叠被静静留在数据里（评审 P2）。

    因此改为在全部排期完成后统一判定，**与输入顺序和处理顺序无关**：只要最终区间
    真的重叠就标记双方，用户点开任一项都能看到问题。

    **必须同时负责清除**：``reason`` 随条目持久化，下一次排期会把它读回来。若只追加
    不撤销，用户缩短活动或取消另一项、重叠其实已经消失之后，旧告警仍会一直显示，
    变成无法消除的假报警（评审 P2）。所以这里对每个条目按**当前**区间重新判定：
    重叠就带上 ``CONFLICT_REASON``，不重叠就把它摘掉；其余原有原因一律保留，因为
    它们说明「为什么排在这里」，与冲突无关。

    只对结束时刻晚于 ``now`` 的重叠告警：完全属于过去的重叠是既成历史，逐条翻出来
    只会制造噪音，也不存在「现在需要调整」的说法。这类条目的告警同样会被清除。
    """
    intervals: list[tuple[ScheduleEntry, datetime, datetime]] = []
    for entry in planned.values():
        if (
            entry.state is not EntryState.OPEN
            or entry.draft.kind is EntryKind.MEMO
            or entry.planned_start is None
            or entry.draft.minutes is None
        ):
            continue
        start = instant(entry.planned_start)
        intervals.append((entry, start, start + timedelta(minutes=entry.draft.minutes)))

    conflicted: set[str] = set()
    for index, (_, start, end) in enumerate(intervals):
        if end <= now:
            continue
        if any(
            start < other_end and end > other_start
            for other_index, (_, other_start, other_end) in enumerate(intervals)
            if other_index != index
        ):
            conflicted.add(intervals[index][0].entry_id)

    for entry_id, entry in planned.items():
        # 已完成/已取消的事项不再「需要调整」：它的冲突已经随状态结束，残留的告警文案
        # 会被日常入口当成**当前**问题继续报出来（评审 P2）。这里连带清掉排期阶段
        # 写入的固定冲突说明，因为那也是同一类「时间冲突」判断。
        if entry.state is not EntryState.OPEN or entry.draft.kind is EntryKind.MEMO:
            if has_conflict_note(entry.reason):
                planned[entry_id] = replace(
                    entry, reason=_without_conflict_note(entry.reason, fixed=True)
                )
            continue
        wanted = entry_id in conflicted
        # 只认自己拥有的那一条：``FIXED_CONFLICT_REASON`` 由排期阶段每次重新计算，
        # 若在这里一并抹掉，会把「排不下」的真实原因也清空，用户就再也看不到为什么
        # 这一项没有时间了。
        has_note = CONFLICT_REASON in entry.reason
        if wanted and not has_note:
            planned[entry_id] = replace(
                entry, reason=" ".join((entry.reason, CONFLICT_REASON)).strip()
            )
        elif not wanted and has_note:
            planned[entry_id] = replace(entry, reason=_without_conflict_note(entry.reason))


def _without_conflict_note(reason: str, *, fixed: bool = False) -> str:
    """摘掉冲突告警，保留其余原有原因。

    按整段文案精确匹配并去掉，而不是替换某个词：``reason`` 由多个片段用空格连接，
    只做模糊删除容易把正常说明一起吃掉或留下多余空格。这里重建同样的连接格式，
    使「加了又去掉」与「从未加过」得到同一个字符串，重复排期不产生无变化的变更。

    ``fixed`` 为真时连同排期阶段写入的固定冲突说明一起去掉；那只用于已经结束
    （完成/取消）的事项——它们的冲突不再需要处理。
    """
    notes = CONFLICT_NOTES if fixed else (CONFLICT_REASON,)
    remaining = reason
    for note in notes:
        remaining = remaining.replace(note, " ")
    return " ".join(remaining.split())


def reminder_time(entry: ScheduleEntry) -> datetime | None:
    if entry.draft.kind is EntryKind.MEMO:
        return None
    if entry.snoozed_until:
        return instant(entry.snoozed_until)
    if entry.draft.remind_at:
        return instant(entry.draft.remind_at)
    if entry.planned_start is None:
        return None
    start = instant(entry.planned_start)
    return start if entry.draft.kind is EntryKind.REMINDER else start - timedelta(minutes=5)


def reminder_outcome(entry: ScheduleEntry, now: datetime) -> ReminderState | None:
    if (
        entry.state is not EntryState.OPEN
        or entry.draft.kind is EntryKind.MEMO
        or entry.reminder is not ReminderState.PENDING
    ):
        return None
    due = reminder_time(entry)
    if due is None or now < due:
        return None
    return ReminderState.MISSED if now > due + timedelta(seconds=60) else ReminderState.SENT
