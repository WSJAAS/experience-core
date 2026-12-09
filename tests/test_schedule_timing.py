"""空闲时段、早晚候选及仅延后提醒的回归；不调用真实模型。"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from experience_core.application.backup import BackupService
from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.domain.conversation import ConversationRequest, Extraction, ScheduleChange
from experience_core.domain.schedule import (
    EntryKind,
    EntryState,
    ReminderState,
    ScheduleDraft,
    ScheduleEntry,
    instant,
    parse_draft,
    plan_entries,
)
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import InvalidInputError
from tests.support.temp_dirs import temp_work_dir

NOW = datetime(2030, 1, 1, 23, tzinfo=UTC)


def entry(name: str, **fields: object) -> ScheduleEntry:
    return ScheduleEntry(
        name,
        "input",
        parse_draft({"title": name, "kind": "task", "minutes": 30, **fields}),
        NOW.isoformat(),
    )


class FreeTimeTest(unittest.TestCase):
    def test_elapsed_time_event_stays_in_history_instead_of_becoming_a_new_task(self) -> None:
        event = entry("meeting", kind="event", minutes=30)
        planned = plan_entries((event,), NOW)[0]
        later = NOW + timedelta(days=1)
        changed = plan_entries((planned, entry("new-task")), later)[0]
        self.assertEqual(changed, planned)
        self.assertEqual(changed.state, EntryState.OPEN)

    def test_extending_a_running_event_reports_the_overlap_instead_of_hiding_it(self) -> None:
        """两项都已开始时延长其中一项，重叠必须可见（评审 P2）。

        已开始的活动保留原时刻（挪走等于改写历史），因此无法靠移动化解冲突；
        若各自走「原样保留」分支且互不检查，重叠会被静默留在数据里。
        这里让两项都落在进行中区间，保证判定与处理顺序无关。
        """
        early = replace(
            entry("早会", kind="event", minutes=180),
            planned_start=NOW.isoformat(),
        )
        lunch = replace(
            entry("午前会", kind="event", minutes=30),
            planned_start=(NOW + timedelta(minutes=45)).isoformat(),
        )
        # 两项都正在进行：09:00-12:00 与 09:45-10:15，此刻 10:00。
        later = NOW + timedelta(minutes=60)
        planned = {item.entry_id: item for item in plan_entries((early, lunch), later)}
        self.assertEqual(instant(planned["早会"].planned_start or ""), NOW)
        self.assertEqual(
            instant(planned["午前会"].planned_start or ""), NOW + timedelta(minutes=45)
        )
        for name in ("早会", "午前会"):
            self.assertIn("重叠", planned[name].reason, name)

    def test_extending_a_running_event_warns_about_a_later_fixed_commitment(self) -> None:
        """评审原始场景：把进行中的活动延长，越过后面尚未开始的固定安排。

        明确时刻的活动带 ``fixed_start``，无法靠移动化解冲突；被越过的那一项必须
        给出重叠原因或转为未排期，而不是悄悄留着两项互相覆盖。
        """
        meeting_start = NOW + timedelta(minutes=30)
        talk_start = NOW + timedelta(minutes=75)
        meeting = replace(
            entry(
                "例会",
                kind="event",
                minutes=120,
                fixed_start=meeting_start.isoformat(),
            ),
            planned_start=meeting_start.isoformat(),
        )
        talk = replace(
            entry(
                "面谈",
                kind="event",
                minutes=60,
                fixed_start=talk_start.isoformat(),
            ),
            planned_start=talk_start.isoformat(),
        )
        planned = {
            item.entry_id: item
            for item in plan_entries((meeting, talk), NOW + timedelta(minutes=40))
        }
        # 例会已开始，保留原时刻（09:30-11:30）；面谈无法原地保留，必须明示冲突。
        self.assertEqual(instant(planned["例会"].planned_start or ""), meeting_start)
        self.assertIn("重叠", planned["面谈"].reason)
        # 不得两项都停在互相覆盖的时段里且无任何提示。
        self.assertTrue(planned["面谈"].planned_start is None or "重叠" in planned["面谈"].reason)

    def test_fully_elapsed_overlap_is_not_flagged_as_a_new_conflict(self) -> None:
        """完全属于过去的重叠是既成历史，不应每次排期都被翻出来告警。"""
        past = datetime(2029, 12, 1, 9, tzinfo=UTC)
        first = replace(
            entry("旧A", kind="event", minutes=120),
            planned_start=past.isoformat(),
        )
        second = replace(
            entry("旧B", kind="event", minutes=60),
            planned_start=(past + timedelta(minutes=30)).isoformat(),
        )
        planned = plan_entries((first, second), NOW)
        for item in planned:
            self.assertNotIn("重叠", item.reason, item.entry_id)

    def test_replanning_the_same_entries_is_idempotent(self) -> None:
        """重复排期同一批事项必须得到同一结果，不产生无变化的变更。"""
        early = replace(
            entry("早会", kind="event", minutes=180),
            planned_start=NOW.isoformat(),
        )
        lunch = replace(
            entry("午前会", kind="event", minutes=30),
            planned_start=(NOW + timedelta(minutes=45)).isoformat(),
        )
        later = NOW + timedelta(minutes=60)
        first = plan_entries((early, lunch), later)
        self.assertEqual(plan_entries(first, later), first)

    def test_shortening_an_overlapping_event_clears_the_stale_warning(self) -> None:
        """冲突解除后旧告警必须消失（评审 P2）。

        ``reason`` 会随条目持久化并在下次排期回灌。若判定只追加不撤销，用户把活动
        缩短到不再重叠之后，界面上仍会一直显示「重叠，需要调整」，成为无法消除的
        假报警。
        """
        early = replace(
            entry("早会", kind="event", minutes=180),
            planned_start=NOW.isoformat(),
        )
        lunch = replace(
            entry("午前会", kind="event", minutes=30),
            planned_start=(NOW + timedelta(minutes=45)).isoformat(),
        )
        later = NOW + timedelta(minutes=60)
        flagged = plan_entries((early, lunch), later)
        self.assertTrue(all("重叠" in item.reason for item in flagged))

        # 回灌已标记的条目，把早会缩短到不再重叠。
        shortened = replace(flagged[0], draft=replace(flagged[0].draft, minutes=15))
        cleared = plan_entries((shortened, flagged[1]), later)
        for item in cleared:
            self.assertNotIn("重叠", item.reason, item.entry_id)
        # 缩短后仍与原来的 09:45-10:15 不重叠，因此两项都应保留排期。
        self.assertIsNotNone(cleared[0].planned_start)
        self.assertIsNotNone(cleared[1].planned_start)

    def test_cancelling_the_other_entry_clears_the_stale_warning(self) -> None:
        """取消另一项后，剩余事项上的旧告警同样必须消失（评审 P2）。"""
        early = replace(
            entry("早会", kind="event", minutes=180),
            planned_start=NOW.isoformat(),
        )
        lunch = replace(
            entry("午前会", kind="event", minutes=30),
            planned_start=(NOW + timedelta(minutes=45)).isoformat(),
        )
        later = NOW + timedelta(minutes=60)
        flagged = plan_entries((early, lunch), later)
        self.assertIn("重叠", flagged[0].reason)

        cancelled = replace(flagged[1], state=EntryState.CANCELLED)
        cleared = plan_entries((flagged[0], cancelled), later)
        self.assertNotIn("重叠", cleared[0].reason)
        self.assertEqual(cleared[0].planned_start, flagged[0].planned_start)

    def test_conflict_detection_keeps_unrelated_reasons(self) -> None:
        """清除冲突告警不能顺手抹掉与之无关的原有原因。

        「排不下」与「时间重叠」是两回事：前者说明给定时段内没有足够空间，后者说明
        与别的事项互相覆盖。判定冲突时不能把前者一并清空。
        """
        # 只有 30 分钟可用时段，却要求 120 分钟：排不下。
        window_start = NOW + timedelta(hours=1)
        unscheduled = replace(
            entry(
                "排不下的事",
                kind="event",
                minutes=120,
                earliest_start=window_start.isoformat(),
                latest_end=(window_start + timedelta(minutes=30)).isoformat(),
            ),
            planned_start=None,
        )
        planned = plan_entries((unscheduled,), NOW)[0]
        self.assertIsNone(planned.planned_start)
        self.assertIn("排不下", planned.reason)
        self.assertNotIn("重叠", planned.reason)

    def test_future_inferred_reminder_replans_when_new_task_occupies_candidate(self) -> None:
        reminder = entry(
            "call",
            kind="reminder",
            minutes=None,
            start_options=["2030-01-02T08:00:00+08:00", "2030-01-02T20:00:00+08:00"],
        )
        initial = plan_entries((reminder,), NOW)[0]
        self.assertEqual(instant(initial.planned_start or ""), datetime(2030, 1, 2, 0, tzinfo=UTC))
        busy = entry("busy", fixed_start="2030-01-02T08:00:00+08:00", minutes=60)
        changed = plan_entries((busy, initial), NOW + timedelta(minutes=1))[1]
        self.assertEqual(instant(changed.planned_start or ""), datetime(2030, 1, 2, 12, tzinfo=UTC))

    def test_conflicting_or_malformed_time_constraints_are_rejected(self) -> None:
        for fields in (
            {
                "earliest_start": "2030-01-02T17:00:00+08:00",
                "latest_end": "2030-01-02T13:00:00+08:00",
            },
            {"start_options": [True]},
            {"start_options": ["2030-01-02T08:00:00"]},
            {
                "fixed_start": "2030-01-02T08:00:00+08:00",
                "start_options": ["2030-01-02T20:00:00+08:00"],
            },
        ):
            with self.subTest(fields=fields), self.assertRaises(InvalidInputError):
                entry("bad", **fields)

    def test_afternoon_window_skips_occupied_time(self) -> None:
        busy = entry("busy", fixed_start="2030-01-02T13:00:00+08:00", minutes=60)
        flexible = entry(
            "afternoon",
            earliest_start="2030-01-02T13:00:00+08:00",
            latest_end="2030-01-02T17:00:00+08:00",
        )
        result = plan_entries((busy, flexible), NOW)[1]
        self.assertEqual(instant(result.planned_start or ""), datetime(2030, 1, 2, 6, tzinfo=UTC))
        self.assertIn("空闲", result.reason)

    def test_ambiguous_hour_keeps_candidates_and_chooses_free_one(self) -> None:
        busy = entry("busy", fixed_start="2030-01-02T08:00:00+08:00", minutes=60)
        flexible = entry(
            "eight", start_options=["2030-01-02T08:00:00+08:00", "2030-01-02T20:00:00+08:00"]
        )
        planned = plan_entries((busy, flexible), NOW)[1]
        self.assertEqual(instant(planned.planned_start or ""), datetime(2030, 1, 2, 12, tzinfo=UTC))

    def test_full_window_stays_unscheduled_instead_of_spilling_out(self) -> None:
        busy = entry("busy", fixed_start="2030-01-02T13:00:00+08:00", minutes=60)
        flexible = entry(
            "afternoon",
            earliest_start="2030-01-02T13:00:00+08:00",
            latest_end="2030-01-02T14:00:00+08:00",
        )
        self.assertIsNone(plan_entries((busy, flexible), NOW)[1].planned_start)

    def test_inferred_reminder_uses_free_candidate_without_duration(self) -> None:
        busy = entry("busy", fixed_start="2030-01-02T08:00:00+08:00", minutes=60)
        reminder = entry(
            "call",
            kind="reminder",
            minutes=None,
            start_options=["2030-01-02T08:00:00+08:00", "2030-01-02T20:00:00+08:00"],
        )
        result = plan_entries((busy, reminder), NOW)[1]
        self.assertEqual(instant(result.planned_start or ""), datetime(2030, 1, 2, 12, tzinfo=UTC))
        delivered = replace(result, reminder=ReminderState.SENT)
        later = plan_entries((busy, delivered), NOW + timedelta(days=1))[1]
        self.assertEqual(later.planned_start, delivered.planned_start)
        self.assertEqual(later.reminder, ReminderState.SENT)

    def test_converse_receipt_reports_the_conflict_it_caused(self) -> None:
        """延长活动挤掉另一项时，对话回执必须提示冲突（评审 P2）。

        被挤掉的那一项不是本次新增项、也不是用户显式修改的那一项，因此不在
        ``affected`` 里；只看受影响项会让回执照样说「已安排」，而数据库里另一项
        已经失去排期并标着冲突。日常入口必须与数据库一致。
        """
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "receipt"
            )
            service = ScheduleService(storage, context)
            service.submit("合成两项活动", "in1", now=NOW)
            service.process(
                "in1",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "例会",
                            kind=EntryKind.EVENT,
                            minutes=30,
                            fixed_start=(NOW + timedelta(minutes=30)).isoformat(),
                        ),
                        ScheduleDraft(
                            "面谈",
                            kind=EntryKind.EVENT,
                            minutes=60,
                            fixed_start=(NOW + timedelta(minutes=75)).isoformat(),
                        ),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            meeting = next(e for e in service.entries() if e.draft.title == "例会")
            later = NOW + timedelta(minutes=40)
            service.submit("延长例会", "in2", now=later)

            def interpreter(_: ConversationRequest) -> Extraction:
                current = next(e for e in service.entries() if e.entry_id == meeting.entry_id)
                return Extraction(
                    (),
                    "fake",
                    changes=(
                        ScheduleChange(
                            current.entry_id, current.revision, "update", (("minutes", 120),)
                        ),
                    ),
                )

            # 固定处理时钟：这里刻意让「例会」已开始（NOW+30min < 处理时刻），
            # 才能走「已开始保留原时刻」那条分支。不传时钟就会用真实系统时间，
            # 与 NOW 无关，用例时灵时不灵，也证明不了进行中的行为（评审：证据缺口）。
            service.converse("in2", interpreter, now=later)
            receipt = next(i for i in service.inbox() if i.input_id == "in2").reply
            self.assertIn("面谈", receipt)
            self.assertIn("冲突", receipt)
            # 数据库与回执必须一致：被挤掉的那一项确实失去排期。
            talk = next(e for e in service.entries() if e.draft.title == "面谈")
            self.assertIsNone(talk.planned_start)

    def test_same_round_conflict_between_two_edited_entries_is_reported(self) -> None:
        """同一轮里修改的两项互相重叠时，回执必须提示（评审 P2）。

        早先的写法把冲突项附在末尾并按 entry_id 去重，两项同时既是「受影响项」又是
        「冲突项」，于是双双被跳过，回执只说「已安排」。
        """
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "same-round"
            )
            service = ScheduleService(storage, context)
            start = NOW - timedelta(minutes=60)
            service.submit("合成两项", "in1", now=NOW)
            service.process(
                "in1",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "早会",
                            kind=EntryKind.EVENT,
                            minutes=30,
                            fixed_start=start.isoformat(),
                        ),
                        ScheduleDraft(
                            "午前会",
                            kind=EntryKind.EVENT,
                            minutes=30,
                            fixed_start=(start + timedelta(minutes=45)).isoformat(),
                        ),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            self.assertFalse(any("重叠" in e.reason for e in service.entries()))
            when = NOW + timedelta(minutes=10)
            service.submit("两项都延长", "in2", now=when)

            def lengthen_both(_: ConversationRequest) -> Extraction:
                meeting = next(e for e in service.entries() if e.draft.title == "早会")
                lunch = next(e for e in service.entries() if e.draft.title == "午前会")
                return Extraction(
                    (),
                    "fake",
                    changes=(
                        ScheduleChange(
                            meeting.entry_id, meeting.revision, "update", (("minutes", 180),)
                        ),
                        ScheduleChange(
                            lunch.entry_id, lunch.revision, "update", (("minutes", 120),)
                        ),
                    ),
                )

            service.converse("in2", lengthen_both, now=when)
            receipt = next(i for i in service.inbox() if i.input_id == "in2").reply
            # 两项确实重叠，回执也必须说出来，不能只报「已安排」。
            conflicted = [e for e in service.entries() if "重叠" in e.reason]
            self.assertEqual(len(conflicted), 2)
            self.assertIn("重叠", receipt)
            self.assertIn("早会", receipt)
            self.assertIn("午前会", receipt)

    def test_cancelled_conflict_is_not_reported_as_a_current_problem(self) -> None:
        """已取消事项的旧告警不得当作当前问题继续报出（评审 P2）。

        取消之后它不再需要调整；残留的历史原因会被日常入口误当成正在发生的冲突。
        """
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "cancelled"
            )
            service = ScheduleService(storage, context)
            same_start = NOW + timedelta(hours=3)
            service.submit("合成同刻两项", "in1", now=NOW)
            service.process(
                "in1",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "会议甲",
                            kind=EntryKind.EVENT,
                            minutes=60,
                            fixed_start=same_start.isoformat(),
                        ),
                        ScheduleDraft(
                            "会议乙",
                            kind=EntryKind.EVENT,
                            minutes=60,
                            fixed_start=same_start.isoformat(),
                        ),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            self.assertTrue(any("重叠" in e.reason for e in service.entries()))
            second = next(e for e in service.entries() if e.draft.title == "会议乙")
            service.submit("取消会议乙", "in2", now=NOW)
            service.process(
                "in2",
                lambda _: Extraction(
                    (),
                    "fake",
                    changes=(ScheduleChange(second.entry_id, second.revision, "cancel"),),
                ),
                now=NOW,
            )
            # 取消后自身不再带冲突说明。
            after = next(e for e in service.entries() if e.draft.title == "会议乙")
            self.assertEqual(after.state, EntryState.CANCELLED)
            self.assertNotIn("重叠", after.reason)
            # 后续一次无关查询不得提到已取消的这一项。
            service.submit("明天有什么安排", "in3", now=NOW)
            service.process(
                "in3", lambda _: Extraction((), "fake", reply="明天有一项会议甲。"), now=NOW
            )
            receipt = next(i for i in service.inbox() if i.input_id == "in3").reply
            self.assertNotIn("会议乙", receipt)

    def test_existing_conflict_does_not_swallow_a_query_answer(self) -> None:
        """已有冲突不得顶替模型的正常答复（评审 P2）。

        纯查询（items 与 changes 都为空）时模型答复是主体内容；系统里存在与本次无关的
        旧冲突时，过去会把答复换成冲突告警，用户问「明天有什么安排」却只看到警告。
        """
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "query"
            )
            service = ScheduleService(storage, context)
            same_start = NOW + timedelta(hours=3)
            service.submit("合成冲突", "in1", now=NOW)
            service.process(
                "in1",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "会议甲",
                            kind=EntryKind.EVENT,
                            minutes=60,
                            fixed_start=same_start.isoformat(),
                        ),
                        ScheduleDraft(
                            "会议乙",
                            kind=EntryKind.EVENT,
                            minutes=60,
                            fixed_start=same_start.isoformat(),
                        ),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            self.assertTrue(any("重叠" in e.reason for e in service.entries()))
            service.submit("明天有什么安排", "in2", now=NOW)
            answer = "明天有一项会议甲。"
            service.process("in2", lambda _: Extraction((), "fake", reply=answer), now=NOW)
            receipt = next(i for i in service.inbox() if i.input_id == "in2").reply
            # 答复必须完整保留；旧冲突不因这次查询而重新产生，也就不该被追加。
            self.assertIn(answer, receipt)

    def test_running_flexible_event_keeps_its_slot_only_under_the_processing_clock(self) -> None:
        """「正在进行」的判定必须由处理时钟决定，否则回归证明不了这件事（评审：证据缺口）。

        用例刻意用**没有明确开始时刻**的活动：它的保留完全取决于「已经开始了」这一
        判断。因此同一份数据在不同处理时钟下结果必须不同——若把时钟换成一个尚未到达
        该活动的时间点，它就会被当成还没开始的灵活事项重新排走。断言两个结果不同，
        才能证明被注入的时钟确实参与了判定，而不是碰巧。
        """
        running = replace(
            entry("早会", kind="event", minutes=180),
            planned_start=NOW.isoformat(),
        )
        # 处理时刻落在活动区间内：保留原时刻（正在进行）。
        with_clock = plan_entries((running,), NOW + timedelta(minutes=60))[0]
        self.assertEqual(instant(with_clock.planned_start or ""), NOW)
        # 处理时刻远早于该活动：还没开始，按灵活事项重新安排到那个时刻之后。
        before = plan_entries((running,), NOW - timedelta(days=1))[0]
        self.assertNotEqual(before.planned_start, running.planned_start)

    def test_cleared_conflict_is_no_longer_announced_in_the_receipt(self) -> None:
        """冲突已解除时回执不得再报冲突，避免回执与数据库不一致（评审 P2）。

        必须先**真的制造出冲突**再解除：早先的版本只建了一项、从头到尾都不重叠，
        「回执不含冲突」的断言因此恒真，证明不了任何清除行为（评审：回归证据缺口）。
        """
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "receipt-clear"
            )
            service = ScheduleService(storage, context)
            service.submit("合成两项", "in1", now=NOW)
            service.process(
                "in1",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "早会",
                            kind=EntryKind.EVENT,
                            minutes=180,
                            fixed_start=NOW.isoformat(),
                        ),
                        ScheduleDraft(
                            "午前会",
                            kind=EntryKind.EVENT,
                            minutes=30,
                            fixed_start=(NOW + timedelta(minutes=45)).isoformat(),
                        ),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            # 前置条件：此刻确实存在冲突，否则后面的断言没有意义。
            self.assertTrue(
                any("重叠" in e.reason for e in service.entries()),
                "用例必须先制造出冲突，才能验证冲突被清除",
            )
            later = NOW + timedelta(minutes=60)
            early = next(e for e in service.entries() if e.draft.title == "早会")
            service.submit("缩短早会", "in2", now=later)
            service.process(
                "in2",
                lambda _: Extraction(
                    (),
                    "fake",
                    changes=(
                        ScheduleChange(
                            early.entry_id, early.revision, "update", (("minutes", 15),)
                        ),
                    ),
                ),
                now=later,
            )
            receipt = next(i for i in service.inbox() if i.input_id == "in2").reply
            self.assertNotIn("重叠", receipt)
            self.assertNotIn("冲突", receipt)
            # 冲突确实已从数据里清除，而不只是回执没提。
            self.assertFalse(any("重叠" in e.reason for e in service.entries()))


class SnoozeTest(unittest.TestCase):
    def test_time_event_survives_restore_and_rejects_completion_through_both_entries(self) -> None:
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "time-event"
            )
            service = ScheduleService(storage, context)
            service.submit("合成时间事件", "event-input", now=NOW)
            service.process(
                "event-input",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "例会",
                            kind=EntryKind.EVENT,
                            minutes=30,
                            fixed_start=(NOW + timedelta(hours=2)).isoformat(),
                        ),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            before = service.entries()[0]
            with self.assertRaises(InvalidInputError):
                service.act(before.entry_id, before.revision, "done", "not-done", now=NOW)
            service.submit("错误地完成时间事件", "bad-complete", now=NOW)
            with self.assertRaises(InvalidInputError):
                service.process(
                    "bad-complete",
                    lambda _: Extraction(
                        (),
                        "fake",
                        changes=(ScheduleChange(before.entry_id, before.revision, "complete"),),
                    ),
                    now=NOW,
                )
            self.assertEqual(service.entries()[0], before)
            service.act(before.entry_id, before.revision, "postpone", "later", now=NOW)
            moved = service.entries()[0]
            self.assertEqual(
                instant(moved.planned_start or ""),
                instant(before.planned_start or "") + timedelta(minutes=15),
            )
            BackupService(storage).create_backup(path / "backup")
            BackupService(storage).restore_backup(path / "backup", path / "restored")
            restored = ScheduleService(StorageService(StoragePaths(path / "restored")), context)
            self.assertEqual(restored.entries(), service.entries())

    def test_explicit_postpone_can_replace_previous_ambiguous_candidates(self) -> None:
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "postpone-test"
            )
            service = ScheduleService(storage, context)
            service.submit("合成早晚提醒", "input", now=NOW)
            draft = ScheduleDraft(
                "提醒",
                kind=EntryKind.REMINDER,
                start_options=("2030-01-02T08:00:00+08:00", "2030-01-02T20:00:00+08:00"),
            )
            service.process("input", lambda _: Extraction((draft,), "fake"), now=NOW)
            before = service.entries()[0]
            service.act(before.entry_id, before.revision, "postpone", "explicit-postpone", now=NOW)
            after = service.entries()[0]
            self.assertEqual(
                instant(after.planned_start or ""),
                instant(before.planned_start or "") + timedelta(minutes=15),
            )
            self.assertEqual(after.draft.start_options, ())

    def test_snooze_keeps_all_plans_and_survives_backup(self) -> None:
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "snooze-test"
            )
            service = ScheduleService(storage, context)
            service.submit("合成提醒", "input", now=NOW)
            service.process(
                "input",
                lambda _: Extraction(
                    (
                        ScheduleDraft("提醒", kind=EntryKind.REMINDER, remind_at=NOW.isoformat()),
                        ScheduleDraft("安排", minutes=30),
                    ),
                    "fake",
                ),
                now=NOW,
            )
            notifications: list[ScheduleEntry] = []
            service.poll_reminders(notifications.append, now=NOW)
            target = service.entries()[0]
            other = service.entries()[1]
            service.act(target.entry_id, target.revision, "snooze", "snooze-1", now=NOW)
            after = service.entries()[0]
            self.assertEqual(after.planned_start, target.planned_start)
            self.assertEqual(after.draft, target.draft)
            self.assertEqual(after.state, EntryState.OPEN)
            self.assertEqual(service.entries()[1], other)
            service.act(target.entry_id, target.revision, "snooze", "snooze-1", now=NOW)
            self.assertEqual(service.entries()[0], after)
            service.poll_reminders(notifications.append, now=NOW + timedelta(minutes=14))
            self.assertEqual(len(notifications), 1)
            BackupService(storage).create_backup(path / "backup")
            BackupService(storage).restore_backup(path / "backup", path / "restored")
            restored = ScheduleService(StorageService(StoragePaths(path / "restored")), context)
            restored.poll_reminders(notifications.append, now=NOW + timedelta(minutes=15))
            self.assertEqual(len(notifications), 2)
            self.assertEqual(restored.entries()[0].planned_start, target.planned_start)
            restored.poll_reminders(
                notifications.append, now=NOW + timedelta(minutes=15, seconds=1)
            )
            self.assertEqual(len(notifications), 2)
