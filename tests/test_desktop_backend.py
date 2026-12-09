"""按 interaction-refinement 1.0.0 验证后台与小组件交互；不用真实模型。"""

from __future__ import annotations

import threading
import tkinter as tk
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from experience_core.adapters.sqlite.schedule import InboxItem
from experience_core.application.desktop_backend import DesktopBackend
from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.desktop_conversation import ConversationView
from experience_core.desktop_host import DesktopHost
from experience_core.desktop_theme import DARK
from experience_core.domain.conversation import ConversationRequest, Extraction
from experience_core.domain.schedule import EntryKind, ReminderState, ScheduleDraft
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import InvalidInputError, ProviderFailedError
from tests.support.desktop_environment import isolated_desktop_environment
from tests.support.temp_dirs import temp_work_dir

NOW = datetime(2030, 1, 2, 10, tzinfo=UTC)


def make_service(path: StoragePaths) -> ScheduleService:
    storage = StorageService(path)
    storage.initialize()
    return ScheduleService(
        storage,
        WriteContext(
            "local-user",
            frozenset({Capability.READ, Capability.WRITE}),
            "interaction-forward-test",
        ),
    )


class BackendTest(unittest.TestCase):
    def test_unconfigured_input_stays_saved_and_can_be_resumed(self) -> None:
        with temp_work_dir() as path:
            service = make_service(StoragePaths(path / "data"))
            backend = DesktopBackend(service)
            try:
                input_id = backend.submit("合成输入")
                self.assertIsNone(backend.future)
                self.assertEqual(service.read_input(input_id).status, "pending")
                backend.configure(
                    lambda request: Extraction((), "fake", reply="需要补充什么时间？"), model="fake"
                )
                backend.enqueue(input_id)
                future = backend.future
                if future is None:
                    self.fail("已配置后应开始处理")
                future.result(timeout=3)
                update = backend.poll(lambda entry: None, now=NOW)
                self.assertIsNotNone(update)
                self.assertEqual(service.read_input(input_id).reply, "需要补充什么时间？")
            finally:
                backend.stop()

    def test_slow_processing_keeps_queue_responsive_and_failure_keeps_input(self) -> None:
        with temp_work_dir() as path:
            service = make_service(StoragePaths(path / "data"))
            backend = DesktopBackend(service)
            entered, release = threading.Event(), threading.Event()

            def delayed(request: ConversationRequest) -> Extraction:
                if request.text == "第一条":
                    entered.set()
                    if not release.wait(3):
                        raise TimeoutError("test synchronization timeout")
                else:
                    raise ProviderFailedError("合成网络故障")
                return Extraction((), "fake", reply="第一条已处理")

            try:
                backend.configure(delayed, model="fake")
                first = backend.submit("第一条")
                self.assertTrue(entered.wait(2))
                second = backend.submit("第二条")
                self.assertEqual(backend.queued_count, 1)
                self.assertEqual(service.read_input(second).text, "第二条")
                release.set()
                first_future = backend.future
                if first_future is None:
                    self.fail("处理任务应存在")
                first_future.result(timeout=3)
                backend.poll(lambda entry: None, now=NOW)
                second_future = backend.future
                if second_future is None:
                    self.fail("第二条应从队列启动")
                with self.assertRaises(ProviderFailedError):
                    second_future.result(timeout=3)
                result = backend.poll(lambda entry: None, now=NOW)
                self.assertIsNotNone(result)
                self.assertEqual(service.read_input(first).status, "done")
                self.assertEqual(service.read_input(second).status, "failed")
                self.assertIn("输入已保留", backend.status)
            finally:
                release.set()
                backend.stop()

    def test_only_explicit_stop_ends_background(self) -> None:
        with temp_work_dir() as path:
            backend = DesktopBackend(make_service(StoragePaths(path / "data")))
            backend.stop()
            backend.stop()
            self.assertTrue(backend.stopped)
            self.assertIsNone(backend.poll(lambda entry: self.fail("stopped backend notified")))
            with self.assertRaises(InvalidInputError):
                backend.submit("不应接收")


class WidgetInteractionTest(unittest.TestCase):
    def test_background_has_no_visible_or_minimized_window(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            root = tk.Tk()
            root.withdraw()
            with (
                mock.patch("experience_core.desktop_host.ConversationCard.show"),
                mock.patch("experience_core.desktop_host.AgendaCard.show"),
            ):
                host = DesktopHost(root, make_service(StoragePaths(path / "data")))
            try:
                root.update_idletasks()
                self.assertEqual(root.state(), "withdrawn")
                self.assertFalse(host.backend.stopped)
            finally:
                host.shutdown()

    def test_new_reply_keeps_the_message_being_read(self) -> None:
        root = tk.Tk()
        root.withdraw()
        text = tk.Text(root, width=45, height=5, wrap="none")
        text.pack()
        view = ConversationView(text, DARK, lambda input_id: None)
        items = tuple(
            InboxItem(
                str(i),
                "\n".join(f"合成消息{i}第{line}行" for line in range(16)),
                "done",
                NOW.isoformat(),
                "fake",
                None,
                None,
                None,
                reply=f"合成回复{i}",
            )
            for i in reversed(range(10))
        )
        try:
            view.render(items)
            root.update_idletasks()
            text.yview("45.0")
            before = text.get("@0,0", "@0,0 + 15 chars")
            added = InboxItem(
                "new",
                "新的合成输入",
                "done",
                NOW.isoformat(),
                "fake",
                None,
                None,
                None,
                reply="新回复\n" * 80,
            )
            hidden_reply = view.render((added,) + items)
            self.assertTrue(hidden_reply)
            self.assertEqual(text.get("@0,0", "@0,0 + 15 chars"), before)
        finally:
            root.destroy()

    def test_widget_close_keeps_reminders_and_draft(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            service = make_service(StoragePaths(path / "data"))
            service.submit("合成提醒", "reminder", now=NOW)
            due = NOW + timedelta(minutes=5)
            service.process(
                "reminder",
                lambda _: Extraction(
                    (ScheduleDraft("提醒", kind=EntryKind.REMINDER, remind_at=due.isoformat()),),
                    "fake",
                ),
                now=NOW,
            )
            root = tk.Tk()
            root.withdraw()
            host = DesktopHost(root, service, visible=False)
            try:
                host.conversation.input_box.insert("1.0", "关闭后仍保留的草稿")
                close_command = host.conversation.root.protocol("WM_DELETE_WINDOW")
                host.conversation.root.tk.call(close_command)
                host.manager.close()
                self.assertEqual(host.conversation.root.state(), "withdrawn")
                self.assertFalse(host.backend.stopped)
                delivered: list[str] = []
                host.backend.poll(lambda entry: delivered.append(entry.entry_id), now=due)
                self.assertEqual(len(delivered), 1)
                self.assertEqual(service.entries()[0].reminder, ReminderState.SENT)
                self.assertEqual(
                    host.conversation.input_box.get("1.0", "end-1c"), "关闭后仍保留的草稿"
                )
                self.assertIs(host.manager.backend, host.conversation.backend)
            finally:
                host.shutdown()

    def test_settings_are_independent_and_keep_frontend_context(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            root = tk.Tk()
            root.withdraw()
            host = DesktopHost(root, make_service(StoragePaths(path / "data")), visible=False)
            try:
                host.conversation.input_box.insert("1.0", "设置期间的草稿")
                host.open_control(host.conversation.input_box)
                settings = host.settings["control"]
                self.assertIsNot(settings.root, host.conversation.root)
                self.assertIsInstance(settings.root, tk.Toplevel)
                self.assertEqual(host.manager.current_page, "schedule")
                settings.hide()
                self.assertEqual(settings.root.state(), "withdrawn")
                self.assertEqual(host.conversation.input_box.get("1.0", "end-1c"), "设置期间的草稿")
                self.assertFalse(host.backend.stopped)
            finally:
                host.shutdown()

    def test_async_reply_keeps_current_selection_and_draft(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            root = tk.Tk()
            root.withdraw()
            service = make_service(StoragePaths(path / "data"))
            service.submit("既有事项", "existing", now=NOW)
            service.process(
                "existing",
                lambda _: Extraction((ScheduleDraft("既有事项", minutes=20),), "fake"),
                now=NOW,
            )
            existing = service.entries()[0]
            host = DesktopHost(root, service, visible=False)
            try:
                host.backend.configure(
                    lambda request: Extraction(
                        (ScheduleDraft("合成未来安排", minutes=30, fixed_start=NOW.isoformat()),),
                        "fake",
                    ),
                    model="fake",
                )
                host.conversation.input_box.insert("1.0", "合成新安排")
                host.conversation.submit()
                host.select(existing.entry_id)
                host.conversation.input_box.insert("1.0", "下一条未发送草稿")
                future = host.backend.future
                if future is None:
                    self.fail("后台应在处理")
                future.result(timeout=3)
                update = host.backend.poll(lambda entry: None, now=NOW - timedelta(days=1))
                host.conversation.refresh(update)
                self.assertEqual(host.conversation.selected_entry_id, existing.entry_id)
                self.assertEqual(
                    host.conversation.input_box.get("1.0", "end-1c"), "下一条未发送草稿"
                )
            finally:
                host.shutdown()

    def test_clear_skill_filter_keeps_draft_and_skill_data(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            root = tk.Tk()
            root.withdraw()
            host = DesktopHost(root, make_service(StoragePaths(path / "data")), visible=False)
            try:
                host.manager.catalog.save_skill(
                    "合成方法", "方法正文", ("交互",), request_id="test-skill"
                )
                before = host.manager.catalog.skills()
                host.conversation.input_box.insert("1.0", "保持草稿")
                host.manager.skill_query.set("没有此名称")
                host.manager.refresh_skills()
                self.assertEqual(host.manager.skill_rows, {})
                host.manager.clear_skill_filter()
                self.assertEqual(len(host.manager.skill_rows), 1)
                self.assertEqual(host.conversation.input_box.get("1.0", "end-1c"), "保持草稿")
                self.assertEqual(host.manager.catalog.skills(), before)
            finally:
                host.shutdown()
