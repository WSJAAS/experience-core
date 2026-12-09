"""真实 Tk 窗口的本地闭环；模型与私人资料不参与。"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import tkinter as tk
import unittest
from datetime import timedelta
from pathlib import Path
from tkinter import ttk

from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.desktop import SchedulerWindow
from experience_core.desktop_theme import DARK, LIGHT, configure_styles
from experience_core.domain.schedule import EntryState, ReminderState, instant
from experience_core.domain.writes import Capability, WriteContext
from tests.support.desktop_environment import isolated_desktop_environment
from tests.support.temp_dirs import temp_work_dir


class DesktopTest(unittest.TestCase):
    def test_full_window_active_update_then_close_survives_in_subprocess(self) -> None:
        """用子进程把原生崩溃变成可断言退出码，并覆盖完整窗口的主动 update 与真实关闭。"""
        script = textwrap.dedent(
            """
            import tkinter as tk

            from experience_core.application.schedule import ScheduleService
            from experience_core.application.storage import StoragePaths, StorageService
            from experience_core.desktop import SchedulerWindow
            from experience_core.domain.writes import Capability, WriteContext
            from tests.support.desktop_environment import isolated_desktop_environment
            from tests.support.temp_dirs import temp_work_dir

            with temp_work_dir() as path, isolated_desktop_environment():
                storage = StorageService(StoragePaths(path / "subprocess-desktop"))
                storage.initialize()
                context = WriteContext(
                    "local-user",
                    frozenset({Capability.READ, Capability.WRITE}),
                    "desktop-subprocess-test",
                )
                root = tk.Tk()
                root.withdraw()
                window = SchedulerWindow(root, ScheduleService(storage, context))
                root.update()
                window.close()
            print("desktop-close-ok")
            """
        )
        completed = subprocess.run(
            [sys.executable, "-B", "-X", "faulthandler", "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("desktop-close-ok", completed.stdout)

    def test_dark_surfaces_are_neutral_black(self) -> None:
        for color in (DARK.background, DARK.paper, DARK.nav, DARK.soft, DARK.selected):
            with self.subTest(color=color):
                channels = tuple(int(color[i : i + 2], 16) for i in (1, 3, 5))
                self.assertLessEqual(max(channels) - min(channels), 2)
                self.assertLessEqual(max(channels), 60)

    def test_scrollbar_does_not_revert_to_light_when_active_or_disabled(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            configure_styles(root, DARK)
            style = ttk.Style(root)
            for name in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
                for state in ((), ("active",), ("pressed",), ("disabled",)):
                    with self.subTest(name=name, state=state):
                        color = style.lookup(name, "background", state)
                        self.assertLess(max(root.winfo_rgb(color)), 24000)
        finally:
            root.destroy()

    def test_day_night_switch_keeps_input_and_themes_all_pages(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            storage = StorageService(StoragePaths(path / "theme"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "theme-test"
            )
            service = ScheduleService(storage, context)
            root = tk.Tk()
            root.withdraw()
            window = SchedulerWindow(root, service)
            popup = tk.Toplevel(root)
            popup.withdraw()
            popup_text = tk.Text(popup)
            try:
                self.assertIs(window.theme, DARK)
                window.input_box.insert("1.0", "尚未发送的合成草稿")
                window.api_key.set("synthetic-key")
                window.show_page("skills")
                before = service.logs()
                for expected in (LIGHT, DARK):
                    window.toggle_theme()
                    self.assertIs(window.theme, expected)
                    self.assertEqual(window.current_page, "skills")
                    self.assertEqual(window.input_box.get("1.0", "end-1c"), "尚未发送的合成草稿")
                    self.assertEqual(window.api_key.get(), "synthetic-key")
                    self.assertEqual(window.calendar.cget("background"), expected.paper)
                    self.assertEqual(window.chat_text.cget("foreground"), expected.ink)
                    self.assertEqual(window.skill_body.cget("background"), expected.paper)
                    self.assertEqual(
                        window.pages["settings"].cget("background"), expected.background
                    )
                    self.assertEqual(popup_text.cget("background"), expected.paper)
                    self.assertEqual(popup_text.cget("foreground"), expected.ink)
                    self.assertEqual(service.logs(), before)
                later_popup = tk.Toplevel(root)
                later_popup.withdraw()
                self.assertEqual(tk.Text(later_popup).cget("background"), DARK.paper)
                later_popup.destroy()
            finally:
                popup.destroy()
                window.close()

    def test_composer_reserves_space_before_chat_history(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            storage = StorageService(StoragePaths(path / "compact"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "layout-test"
            )
            root = tk.Tk()
            root.withdraw()
            window = SchedulerWindow(root, ScheduleService(storage, context))
            try:
                self.assertEqual(window.chat_text.winfo_manager(), "grid")
                self.assertEqual(int(window.chat_text.grid_info()["row"]), 1)
                composer = window.input_box.master
                if not isinstance(composer, tk.Frame):
                    self.fail("输入框必须位于固定的输入区内。")
                self.assertEqual(int(composer.grid_info()["row"]), 3)
                self.assertEqual(window.send_button.cget("text"), "发送")
                self.assertEqual(int(window.chat_text.cget("height")), 1)
                # 回归：完整窗口处理完主动事件后，仍走真实关闭路径。
                root.update()
            finally:
                window.close()

    def test_manual_input_popup_completion_and_reopen(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            storage = StorageService(StoragePaths(path / "desktop"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "ui"
            )
            service = ScheduleService(storage, context)
            root = tk.Tk()
            root.withdraw()
            window = SchedulerWindow(root, service)
            try:
                window.input_box.insert("1.0", "合成桌面待办")
                window.minutes.set("20")
                window.manual()
                entry = service.entries()[0]
                self.assertEqual(window.tree.item(entry.entry_id, "values")[3], "合成桌面待办")
                self.assertEqual(window.input_box.get("1.0", "end-1c"), "")
                due = instant(entry.planned_start or "") - timedelta(minutes=5)
                service.poll_reminders(window.notify, now=due)
                root.update_idletasks()
                self.assertEqual(len(window.popups), 1)
                self.assertTrue(window.popups[entry.entry_id][1].winfo_exists())
                self.assertEqual(service.entries()[0].reminder, ReminderState.SENT)
                window.act("done", entry.entry_id)
                self.assertEqual(service.entries()[0].state, EntryState.DONE)
                self.assertEqual(window.popups, {})
            finally:
                window.close()
            reopened = ScheduleService(StorageService(storage.paths), context)
            self.assertEqual(reopened.entries()[0].state, EntryState.DONE)
            self.assertEqual(reopened.read_input(entry.input_id).text, "合成桌面待办")

    def test_no_key_saves_input_without_model_request(self) -> None:
        with temp_work_dir() as path, isolated_desktop_environment():
            storage = StorageService(StoragePaths(path / "desktop"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "ui"
            )
            service = ScheduleService(storage, context)
            root = tk.Tk()
            root.withdraw()
            window = SchedulerWindow(root, service)
            try:
                window.input_box.insert("1.0", "合成想法")
                window.submit()
                self.assertIsNone(window.future)
                self.assertEqual(service.inbox()[0].status, "pending")
                self.assertEqual(service.inbox()[0].text, "合成想法")
            finally:
                window.close()
