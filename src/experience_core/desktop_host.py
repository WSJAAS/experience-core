"""后台宿主没有可见窗口；双卡、主控和提醒共享一份本地后台。"""

from __future__ import annotations

import tkinter as tk
from dataclasses import replace
from functools import partial
from tkinter import messagebox
from uuid import uuid4

from experience_core.application.desktop_backend import DesktopBackend
from experience_core.application.desktop_preferences import (
    DesktopPreferences,
    DesktopPreferenceStore,
    ThemeMode,
)
from experience_core.application.schedule import ScheduleService
from experience_core.desktop import SchedulerWindow
from experience_core.desktop_notifications import DesktopNotifications
from experience_core.desktop_settings import DesktopSettingsWindow, SettingsScope
from experience_core.desktop_theme import DARK, LIGHT, DesktopPalette, configure_styles
from experience_core.desktop_widget import AgendaCard, CardScope, ConversationCard
from experience_core.desktop_windows import DesktopTray, system_is_dark
from experience_core.errors import ExperienceCoreError


class DesktopHost:
    def __init__(self, root: tk.Tk, service: ScheduleService, *, visible: bool = True) -> None:
        self.root, self.service = root, service
        self.root.withdraw()
        self.root.title("Experience Core Runtime")
        self.root.protocol("WM_DELETE_WINDOW", self.root.withdraw)
        self.backend = DesktopBackend(service)
        self.preference_store = DesktopPreferenceStore(service.storage, service.context)
        self.preferences = self.preference_store.load()
        if self.preferences.theme is not ThemeMode.SYSTEM:
            self.preferences = replace(self.preferences, theme=ThemeMode.SYSTEM)
            self.preference_store.save(self.preferences)
        self.palette = self._resolve_palette()
        self.stopped = False
        self._visible_mode = visible
        self.tray: DesktopTray | None = None
        self.settings: dict[SettingsScope, DesktopSettingsWindow] = {}
        self.status = tk.StringVar(root, "后台运行中")
        self._last_failure: str | None = None
        manager_root = tk.Toplevel(root)
        manager_root.withdraw()
        self.manager = SchedulerWindow(manager_root, service, backend=self.backend, hosted=True)
        self.manager.settings_opener = self.open_control
        self.manager.root.title("Experience Core · 日程与技能管理")
        if self.manager.api_key.get().strip():
            self.manager.guard(lambda: self.manager.apply_settings(False))
        agenda_root, dialogue_root = tk.Toplevel(root), tk.Toplevel(root)
        agenda_root.withdraw()
        dialogue_root.withdraw()
        self.agenda = AgendaCard(
            agenda_root,
            self.backend,
            self.palette,
            open_settings=self.open_card_settings,
            open_manager=self.open_manager,
            toggle_pin=self.toggle_pin,
            select=self.select,
            complete=lambda entry_id: self.act(entry_id, "done"),
        )
        self.conversation = ConversationCard(
            dialogue_root,
            self.backend,
            self.palette,
            open_settings=self.open_card_settings,
            open_control=self.open_control,
            open_manager=self.open_manager,
            toggle_pin=self.toggle_pin,
        )
        left = max(20, (root.winfo_screenwidth() - 805) // 2)
        top = max(20, (root.winfo_screenheight() - 600) // 3)
        agenda_root.geometry(f"+{left}+{top}")
        dialogue_root.geometry(f"+{min(left + 415, root.winfo_screenwidth() - 405)}+{top + 95}")
        for card, close in (
            (self.agenda, partial(self.hide_card, "schedule")),
            (self.conversation, partial(self.hide_card, "dialogue")),
        ):
            # close 回调绑定确定的卡片身份，不能连带隐藏另一个窗口。
            card.chrome.close_button.configure(command=close)
            card.root.protocol("WM_DELETE_WINDOW", close)
        self.notifications = DesktopNotifications(
            root,
            lambda: self.preferences,
            lambda: self.palette,
            lambda: self.tray,
            self.act,
            self.agenda.show,
            self.service.record_desktop_event,
        )
        self._apply_palette(self.palette)
        self.agenda.apply_preferences(self.preferences)
        self.conversation.apply_preferences(self.preferences)
        if visible:
            try:
                self.tray = DesktopTray(
                    root,
                    (
                        ("打开日程卡", self.agenda.show),
                        ("打开输入与对话卡", self.conversation.show),
                        ("打开主控", self.open_control),
                        ("退出后台", self.request_exit),
                    ),
                )
                self.service.record_desktop_event("desktop_tray_started")
            except OSError as exc:
                self.backend.status = "托盘不可用，暂保留前台入口：" + type(exc).__name__
                self.service.record_desktop_event("desktop_tray_failed", type(exc).__name__)
            self.agenda.show()
            self.conversation.show()
        self.timer: str | None = root.after(500, self.pulse)

    def _resolve_palette(self) -> DesktopPalette:
        return DARK if system_is_dark() else LIGHT

    def _apply_palette(self, palette: DesktopPalette) -> None:
        self.palette = palette
        configure_styles(self.root, palette)
        self.manager.apply_theme(palette)
        self.agenda.apply_palette(palette)
        self.conversation.apply_palette(palette)
        self.notifications.apply_palette(palette)
        for window in self.settings.values():
            window.apply_palette(palette)

    def apply_preferences(self, preferences: DesktopPreferences) -> None:
        preferences = replace(preferences, theme=ThemeMode.SYSTEM)
        self.preference_store.save(preferences)
        self.preferences = preferences
        palette = self._resolve_palette()
        if palette is not self.palette:
            self._apply_palette(palette)
        self.agenda.apply_preferences(preferences)
        self.conversation.apply_preferences(preferences)
        for window in self.settings.values():
            window.refresh(preferences)

    def toggle_pin(self, scope: CardScope) -> None:
        preferences = (
            replace(self.preferences, schedule_pinned=not self.preferences.schedule_pinned)
            if scope == "schedule"
            else replace(self.preferences, dialogue_pinned=not self.preferences.dialogue_pinned)
        )
        self.apply_preferences(preferences)

    def open_card_settings(self, scope: CardScope) -> None:
        focus: tk.Misc = (
            self.conversation.input_box if scope == "dialogue" else self.agenda.chrome.menu_button
        )
        self._open_settings(scope, focus)

    def open_control(self, return_focus: tk.Misc | None = None) -> None:
        self._open_settings("control", return_focus)

    def _open_settings(self, scope: SettingsScope, return_focus: tk.Misc | None) -> None:
        if scope not in self.settings:
            root = tk.Toplevel(self.root)
            root.withdraw()
            self.settings[scope] = DesktopSettingsWindow(
                root,
                scope,
                self.palette,
                self.preferences,
                apply=self.apply_preferences,
                api_key=self.manager.api_key,
                model=self.manager.model,
                ai_status=self.manager.ai_status,
                configure_ai=lambda: self.manager.apply_settings(False),
                show_logs=self.manager.show_logs,
                backup=self.manager.backup,
                exit_backend=self.request_exit,
            )
        window = self.settings[scope]
        window.refresh(self.preferences)
        window.show(return_focus)

    def open_manager(self, page: str = "skills") -> None:
        self.manager.refresh(force=True)
        self.manager.show_page(page)
        self.manager.root.deiconify()
        self.manager.root.lift()

    def select(self, entry_id: str) -> None:
        entry = next((item for item in self.service.entries() if item.entry_id == entry_id), None)
        if entry is not None:
            self.conversation.select(entry)

    def act(self, entry_id: str, action: str) -> None:
        try:
            entry = next(item for item in self.service.entries() if item.entry_id == entry_id)
            self.service.act(entry_id, entry.revision, action, uuid4().hex)
            self.notifications.dismiss(entry_id)
            self.refresh()
        except (ExperienceCoreError, StopIteration) as exc:
            self.backend.status = (
                exc.message if isinstance(exc, ExperienceCoreError) else "事项已不存在，请刷新。"
            )
            self.conversation.status.set(self.backend.status)

    def hide_card(self, scope: CardScope) -> None:
        card = self.agenda if scope == "schedule" else self.conversation
        other = self.conversation if scope == "schedule" else self.agenda
        if (
            self._visible_mode
            and (self.tray is None or not self.tray.available)
            and not other.root.winfo_viewable()
        ):
            self.backend.status = "托盘不可用，暂保留最后一张卡；可从主控退出。"
            self.conversation.status.set(self.backend.status)
            return
        card.hide()
        self.service.record_desktop_event("desktop_card_hidden", scope)

    def refresh(self) -> None:
        entries = self.service.entries()
        self.agenda.refresh(entries)
        self.conversation.refresh()
        self.notifications.refresh(entries)
        if self.manager.root.winfo_viewable():
            self.manager.refresh()

    def pulse(self) -> None:
        if self.stopped:
            return
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        try:
            palette = self._resolve_palette()
            if palette is not self.palette:
                self._apply_palette(palette)
            update = self.backend.poll(self.notifications.notify)
            self.status.set(self.backend.status)
            self.conversation.refresh(update)
            entries = self.service.entries()
            self.agenda.refresh(entries)
            self.notifications.refresh(entries)
            if self.manager.root.winfo_viewable():
                self.manager.apply_backend_update(update)
            self._last_failure = None
        except Exception as exc:
            error = type(exc).__name__
            self.backend.status = "后台刷新暂时失败：" + error
            self.status.set(self.backend.status)
            if self._last_failure != error:
                self._last_failure = error
                self.service.record_desktop_event("desktop_refresh_failed", error)
        finally:
            if not self.stopped:
                self.timer = self.root.after(1000, self.pulse)

    def request_exit(self) -> None:
        message = "退出后将停止本机提醒。确定退出后台？"
        if self.backend.future is not None:
            message += "\n当前在途模型请求可能继续到完成或超时。"
        if messagebox.askyesno("退出后台", message, parent=self.root):
            self.shutdown()

    def shutdown(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.backend.stop()
        self.notifications.close()
        if self.tray is not None:
            self.tray.close()
        self.service.record_desktop_event("desktop_stopped")
        self.manager.dispose()
        self.root.update_idletasks()
        self.root.destroy()
