"""提醒卡与 Windows 通知共用一次提醒结果，音效只发出一次。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass
from tkinter import ttk

from experience_core.application.desktop_preferences import DesktopPreferences
from experience_core.desktop_card import CardWindow
from experience_core.desktop_theme import DesktopPalette
from experience_core.desktop_windows import DesktopTray, play_reminder_sound, show_without_focus
from experience_core.domain.schedule import EntryKind, EntryState, ScheduleEntry, reminder_time


@dataclass
class ReminderCard:
    root: tk.Toplevel
    chrome: CardWindow
    entry: ScheduleEntry
    timer: str | None = None


class DesktopNotifications:
    def __init__(
        self,
        root: tk.Tk,
        preferences: Callable[[], DesktopPreferences],
        palette: Callable[[], DesktopPalette],
        tray: Callable[[], DesktopTray | None],
        action: Callable[[str, str], None],
        open_schedule: Callable[[], None],
        record: Callable[[str, str], None],
        *,
        sound: Callable[[], None] = play_reminder_sound,
    ) -> None:
        self.root, self._preferences, self._palette, self._tray = root, preferences, palette, tray
        self._action, self._open_schedule, self._record, self._sound = (
            action,
            open_schedule,
            record,
            sound,
        )
        self.popups: dict[str, ReminderCard] = {}

    def notify(self, entry: ScheduleEntry) -> None:
        preferences = self._preferences()
        results: list[str] = []
        if preferences.reminder_card:
            self._show_card(entry)
            results.append("card")
        if preferences.system_notification:
            try:
                tray = self._tray()
                if tray is None:
                    raise OSError("托盘通知不可用")
                due = reminder_time(entry)
                text = "提醒时间：" + (due.astimezone().strftime("%m-%d %H:%M") if due else "现在")
                tray.notify(entry.draft.title, text, self._open_schedule)
                results.append("system_requested")
            except OSError as exc:
                self._record("system_notification_failed", type(exc).__name__)
                if not results:
                    raise
        if preferences.reminder_sound and results:
            try:
                self._sound()
            except (OSError, RuntimeError) as exc:
                self._record("reminder_sound_failed", type(exc).__name__)
        self._record("desktop_reminder_presented", ",".join(results))

    def _show_card(self, entry: ScheduleEntry) -> None:
        self.dismiss(entry.entry_id)
        root = tk.Toplevel(self.root)
        root.withdraw()
        root.title("Experience Core · 日程提醒")
        width, height = 390, 235
        x = max(10, root.winfo_screenwidth() - width - 24)
        y = max(10, root.winfo_screenheight() - height - 70 - len(self.popups) * 245)
        root.geometry(f"{width}x{height}{x:+d}{y:+d}")
        root.minsize(350, 230)
        palette = self._palette()
        chrome = CardWindow(
            root, palette, "日程提醒", lambda: self.dismiss(entry.entry_id), task_window=False
        )
        tk.Label(
            chrome.content,
            text=entry.draft.title,
            bg=palette.paper,
            fg=palette.ink,
            font=("Microsoft YaHei UI", 14, "bold"),
            wraplength=325,
            anchor="w",
            justify="left",
        ).pack(fill="x", pady=(0, 7))
        due = reminder_time(entry)
        ttk.Label(
            chrome.content,
            text="提醒时间：" + (due.astimezone().strftime("%m-%d %H:%M") if due else "现在"),
        ).pack(anchor="w")
        row = ttk.Frame(chrome.content)
        row.pack(fill="x", pady=(17, 0))
        if entry.draft.kind is EntryKind.TASK:
            ttk.Button(row, text="完成", command=lambda: self.act(entry.entry_id, "done")).pack(
                side="left"
            )
        ttk.Button(
            row, text="稍后 15 分钟", command=lambda: self.act(entry.entry_id, "snooze")
        ).pack(side="right")
        popup = ReminderCard(root, chrome, entry)
        self.popups[entry.entry_id] = popup
        popup.timer = self.root.after(30_000, lambda: self.dismiss(entry.entry_id))
        root.update_idletasks()
        show_without_focus(root)

    def act(self, entry_id: str, action: str) -> None:
        self._action(entry_id, action)
        self.dismiss(entry_id)

    def dismiss(self, entry_id: str) -> None:
        popup = self.popups.pop(entry_id, None)
        if popup is not None:
            if popup.timer is not None:
                self.root.after_cancel(popup.timer)
            popup.root.destroy()

    def refresh(self, entries: tuple[ScheduleEntry, ...]) -> None:
        current = {entry.entry_id: entry for entry in entries}
        for entry_id, popup in tuple(self.popups.items()):
            entry = current.get(entry_id)
            if (
                entry is None
                or entry.state is not EntryState.OPEN
                or reminder_time(entry) != reminder_time(popup.entry)
            ):
                self.dismiss(entry_id)

    def apply_palette(self, palette: DesktopPalette) -> None:
        for popup in self.popups.values():
            popup.chrome.apply_palette(palette)

    def close(self) -> None:
        for entry_id in tuple(self.popups):
            self.dismiss(entry_id)
