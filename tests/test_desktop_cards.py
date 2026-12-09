"""双卡、分层设置与通知组合的可观察行为；数据与通道均为合成。"""

from __future__ import annotations

import tkinter as tk
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest import mock

from experience_core.application.desktop_preferences import DesktopPreferences, ThemeMode
from experience_core.application.storage import StoragePaths
from experience_core.desktop_host import DesktopHost
from experience_core.desktop_notifications import DesktopNotifications
from experience_core.desktop_theme import DARK, LIGHT
from experience_core.desktop_widget import card_menu
from experience_core.desktop_windows import DesktopTray
from experience_core.domain.conversation import Extraction
from experience_core.domain.schedule import (
    EntryKind,
    EntryState,
    ScheduleDraft,
    ScheduleEntry,
    parse_draft,
)
from tests.support.desktop_environment import isolated_desktop_environment
from tests.support.temp_dirs import temp_work_dir
from tests.test_desktop_backend import make_service


@contextmanager
def desktop_case() -> Iterator[DesktopHost]:
    with (
        temp_work_dir() as path,
        isolated_desktop_environment(),
        mock.patch("experience_core.desktop_host.system_is_dark", return_value=True),
    ):
        root = tk.Tk()
        root.withdraw()
        host = DesktopHost(root, make_service(StoragePaths(path / "data")), visible=False)
        try:
            yield host
        finally:
            host.shutdown()


class DesktopCardsTest(unittest.TestCase):
    def test_only_memo_tasks_have_inline_completion_without_discussion_button(self) -> None:
        with desktop_case() as host:
            host.service.submit("合成分类", "mixed")
            host.service.process(
                "mixed",
                lambda _: Extraction(
                    (
                        ScheduleDraft("完成报告", minutes=30),
                        parse_draft(
                            {
                                "title": "团队例会",
                                "kind": "event",
                                "minutes": 30,
                                "fixed_start": "2030-01-02T09:00:00+08:00",
                            }
                        ),
                        ScheduleDraft(
                            "整点提示",
                            kind=EntryKind.REMINDER,
                            remind_at="2030-01-02T10:00:00+08:00",
                        ),
                    ),
                    "fake",
                ),
            )
            host.refresh()
            self.assertEqual(set(host.agenda.complete_buttons), {"mixed:0"})
            labels = [
                str(host.agenda.canvas.tk.call(str(host.agenda.canvas), "itemcget", item, "-text"))
                for item in host.agenda.canvas.find_all()
                if str(host.agenda.canvas.tk.call(str(host.agenda.canvas), "type", item)) == "text"
            ]
            self.assertTrue(any("时间事件" in label for label in labels))
            self.assertTrue(any("备忘事件" in label for label in labels))
            self.assertFalse(hasattr(host.agenda, "actions"))
            host.agenda.complete_buttons["mixed:0"].invoke()
            self.assertEqual(host.service.entries()[0].state, EntryState.DONE)
            self.assertEqual(host.service.entries()[1].state, EntryState.OPEN)

    def test_stale_events_do_not_push_recent_schedules_down_the_list(self) -> None:
        """过期时间事件保留为历史，但不该一直挤占「今天及接下来」的列表（评审 P2）。

        备忘事件（task）过期未完成仍需处理，因此仍排在前面；只有时间事件下沉。
        过期与未来的时刻按**当前本地日期**相对构造，避免写死日期后随系统时间失效。
        """
        stale_day = date.today() - timedelta(days=30)
        future_day = date.today() + timedelta(days=1)

        def local_iso(day: date, hour: int) -> str:
            return datetime(
                day.year, day.month, day.day, hour, tzinfo=datetime.now().astimezone().tzinfo
            ).isoformat()

        with desktop_case() as host:
            host.service.submit("合成混排", "mixed")
            host.service.process(
                "mixed",
                lambda _: Extraction(
                    (
                        parse_draft(
                            {
                                "title": "三十天前的活动",
                                "kind": "event",
                                "minutes": 60,
                                "fixed_start": local_iso(stale_day, 9),
                            }
                        ),
                        parse_draft(
                            {
                                "title": "过期未完成的待办",
                                "kind": "task",
                                "minutes": 30,
                                "fixed_start": local_iso(stale_day, 10),
                            }
                        ),
                        parse_draft(
                            {
                                "title": "过期到点提醒",
                                "kind": "reminder",
                                "remind_at": local_iso(stale_day, 11),
                            }
                        ),
                        parse_draft(
                            {
                                "title": "明天的安排",
                                "kind": "event",
                                "minutes": 30,
                                "fixed_start": local_iso(future_day, 9),
                            }
                        ),
                    ),
                    "fake",
                ),
            )
            host.refresh()
            canvas = host.agenda.canvas
            positions: dict[str, float] = {}
            for item in canvas.find_all():
                if str(canvas.tk.call(str(canvas), "type", item)) != "text":
                    continue
                text = str(canvas.tk.call(str(canvas), "itemcget", item, "-text"))
                coords = canvas.coords(item)
                for title in ("三十天前的活动", "明天的安排", "过期未完成的待办", "过期到点提醒"):
                    if title in text:
                        positions[title] = float(coords[1])
            self.assertEqual(
                set(positions),
                {"三十天前的活动", "明天的安排", "过期未完成的待办", "过期到点提醒"},
            )
            # 画布 y 越小越靠上：过期时间事件必须排在明天的安排之后。
            self.assertGreater(positions["三十天前的活动"], positions["明天的安排"])
            # 到点提醒同样不要求完成，过期后也必须下沉——它曾被遗漏（评审 P2）。
            self.assertGreater(positions["过期到点提醒"], positions["明天的安排"])
            # 过期未完成的待办仍须靠前，不能被一起下沉。
            self.assertLess(positions["过期未完成的待办"], positions["三十天前的活动"])

    def test_conflicting_schedule_is_visible_on_the_card(self) -> None:
        """日程卡必须显示冲突，而不是只在数据库里记着（评审 P2）。

        冲突既可能落在被挤掉排期的那一项（显示为待定），也可能落在已开始、只能保留
        原时刻的那一项；两种情况都要有可见提示。
        """
        with desktop_case() as host:
            host.service.submit("合成冲突", "clash")
            start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=60)
            host.service.process(
                "clash",
                lambda _: Extraction(
                    (
                        ScheduleDraft(
                            "早会",
                            kind=EntryKind.EVENT,
                            minutes=180,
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
            )
            host.refresh()
            canvas = host.agenda.canvas
            labels: list[tuple[float, str, str]] = []
            for item in canvas.find_all():
                if str(canvas.tk.call(str(canvas), "type", item)) != "text":
                    continue
                labels.append(
                    (
                        float(canvas.coords(item)[1]),
                        str(canvas.tk.call(str(canvas), "itemcget", item, "-text")),
                        str(canvas.tk.call(str(canvas), "itemcget", item, "-fill")),
                    )
                )
            warnings = [row for row in labels if "时间重叠" in row[1]]
            self.assertTrue(warnings, f"日程卡未显示冲突：{labels}")
            # 提示必须用警示色，不能与普通说明同色。
            self.assertTrue(all(row[2] == DARK.warning for row in warnings))

    def test_card_menu_is_theme_controlled_and_selection_releases_popup(self) -> None:
        with desktop_case() as host:
            host.agenda.show()
            called: list[str] = []
            popup = card_menu(
                host.agenda.root,
                host.agenda.chrome.menu_button,
                DARK,
                (("日程卡设置", lambda: called.append("settings")),),
            )
            self.assertTrue(popup.overrideredirect())
            self.assertEqual(popup.cget("background"), DARK.line)
            body = popup.winfo_children()[0]
            button = body.winfo_children()[0]
            self.assertIsInstance(button, tk.Button)
            if isinstance(button, tk.Button):
                self.assertEqual(button.cget("background"), DARK.paper)
                button.invoke()
            self.assertEqual(called, ["settings"])
            self.assertFalse(popup.winfo_exists())
            self.assertEqual(str(host.root.tk.call("grab", "current")), "")

    def test_two_frameless_cards_hide_independently(self) -> None:
        with desktop_case() as host:
            host.agenda.show()
            host.conversation.show()
            host.root.update_idletasks()
            geometry = host.conversation.root.geometry()
            host.conversation.input_box.insert("1.0", "独立隐藏时的合成草稿")
            close = host.agenda.root.protocol("WM_DELETE_WINDOW")
            host.root.tk.call(close)
            self.assertEqual(host.agenda.root.state(), "withdrawn")
            self.assertEqual(host.conversation.root.state(), "normal")
            self.assertEqual(host.conversation.root.geometry(), geometry)
            self.assertTrue(host.agenda.root.overrideredirect())
            self.assertTrue(host.conversation.root.overrideredirect())
            self.assertEqual(host.root.state(), "withdrawn")
            self.assertFalse(host.backend.stopped)
            host.agenda.show()
            self.assertEqual(
                host.conversation.input_box.get("1.0", "end-1c"), "独立隐藏时的合成草稿"
            )

    def test_local_and_control_views_share_preferences_without_scope_leak(self) -> None:
        with desktop_case() as host:
            host.open_card_settings("schedule")
            local = host.settings["schedule"]
            self.assertEqual(set(local.panels), {"schedule"})
            local.schedule_pin.set(True)
            local._schedule_changed()
            host.open_control()
            control = host.settings["control"]
            self.assertEqual(set(control.panels), {"schedule", "dialogue", "core"})
            control.tab_buttons["dialogue"].invoke()
            self.assertEqual(control.active_panel, "dialogue")
            self.assertTrue(control.schedule_pin.get())
            self.assertFalse(control.dialogue_pin.get())
            self.assertTrue(bool(host.agenda.root.attributes("-topmost")))
            self.assertFalse(bool(host.conversation.root.attributes("-topmost")))
            host.conversation.input_box.insert("1.0", "设置期间保留草稿")
            host.open_card_settings("dialogue")
            dialogue = host.settings["dialogue"]
            self.assertEqual(set(dialogue.panels), {"dialogue"})
            control.rows.set("4")
            control._dialogue_changed()
            self.assertEqual(dialogue.rows.get(), "4")
            self.assertEqual(int(host.conversation.input_box.cget("height")), 4)
            self.assertEqual(host.conversation.input_box.get("1.0", "end-1c"), "设置期间保留草稿")
            control.hide()
            self.assertFalse(host.backend.stopped)
            self.assertEqual(host.preference_store.load().input_rows, 4)

    def test_history_only_collapses_by_button_and_keeps_draft(self) -> None:
        with desktop_case() as host:
            card = host.conversation
            card.show()
            card.input_box.insert("1.0", "未发送的合成草稿")
            self.assertFalse(card.expanded)
            card.expand()
            host.root.update_idletasks()
            card.history.event_generate("<MouseWheel>", delta=-120)
            self.assertTrue(card.expanded)
            card.collapse()
            self.assertFalse(card.expanded)
            self.assertEqual(card.input_box.get("1.0", "end-1c"), "未发送的合成草稿")
            self.assertEqual(host.service.inbox(), ())

    def test_windows_theme_changes_update_cards_and_settings_without_losing_draft(self) -> None:
        with desktop_case() as host:
            host.conversation.input_box.insert("1.0", "换色不清空")
            host.open_control()
            self.assertIs(host.palette, DARK)
            with mock.patch("experience_core.desktop_host.system_is_dark", return_value=False):
                host.pulse()
                self.assertIs(host.palette, LIGHT)
                self.assertIs(host.settings["control"].chrome.palette, LIGHT)
                host.apply_preferences(replace(host.preferences, theme=ThemeMode.DARK))
                self.assertIs(host._resolve_palette(), LIGHT)
                self.assertIs(host.preferences.theme, ThemeMode.SYSTEM)
            host.pulse()
            self.assertIs(host.palette, DARK)
            self.assertEqual(host.conversation.input_box.get("1.0", "end-1c"), "换色不清空")

    def test_ime_confirmation_and_shift_enter_do_not_submit(self) -> None:
        with desktop_case() as host:
            card = host.conversation
            card.input_box.insert("1.0", "合成中文输入")
            event: tk.Event[tk.Misc] = tk.Event()
            event.state = 0
            with mock.patch(
                "experience_core.desktop_widget.input_method_active", return_value=True
            ):
                self.assertIsNone(card._send_key(event))
            self.assertEqual(host.service.inbox(), ())
            event.state = 1
            self.assertIsNone(card._send_key(event))
            self.assertEqual(host.service.inbox(), ())
            event.state = 0
            with mock.patch(
                "experience_core.desktop_widget.input_method_active", return_value=False
            ):
                self.assertEqual(card._send_key(event), "break")
            self.assertEqual(host.service.inbox()[0].text, "合成中文输入")


class NotificationPresentationTest(unittest.TestCase):
    def test_both_channels_sound_once_and_dismiss_does_not_complete(self) -> None:
        with desktop_case() as host:
            preferences = replace(DesktopPreferences(), system_notification=True)
            tray = mock.Mock(spec=DesktopTray)
            sound = mock.Mock()
            actions: list[tuple[str, str]] = []
            record = mock.Mock()
            presenter = DesktopNotifications(
                host.root,
                lambda: preferences,
                lambda: DARK,
                lambda: tray,
                lambda entry_id, action: actions.append((entry_id, action)),
                host.agenda.show,
                record,
                sound=sound,
            )
            entry = ScheduleEntry(
                "notification",
                "input",
                ScheduleDraft(
                    "合成提醒", kind=EntryKind.REMINDER, remind_at=datetime.now(UTC).isoformat()
                ),
                datetime.now(UTC).isoformat(),
            )
            with mock.patch("experience_core.desktop_notifications.show_without_focus") as show:
                presenter.notify(entry)
                self.assertEqual(len(presenter.popups), 1)
                show.assert_called_once()
                tray.notify.assert_called_once()
                sound.assert_called_once()
                popup = presenter.popups[entry.entry_id]
                self.assertIsNotNone(popup.timer)
                presenter.dismiss(entry.entry_id)
                self.assertEqual(actions, [])
                self.assertEqual(presenter.popups, {})
                preferences = replace(preferences, reminder_card=False, reminder_sound=False)
                presenter.notify(entry)
                self.assertEqual(presenter.popups, {})
                self.assertEqual(tray.notify.call_count, 2)
                self.assertEqual(sound.call_count, 1)
