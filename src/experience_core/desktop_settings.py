"""本卡设置与主控使用相同偏好；窗口关闭不改变后台生命周期。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from tkinter import ttk
from typing import Literal

from experience_core.application.desktop_preferences import DesktopPreferences
from experience_core.desktop_card import CardWindow
from experience_core.desktop_theme import DesktopPalette
from experience_core.errors import ExperienceCoreError

SettingsScope = Literal["schedule", "dialogue", "control"]


class DesktopSettingsWindow:
    def __init__(
        self,
        root: tk.Toplevel,
        scope: SettingsScope,
        palette: DesktopPalette,
        preferences: DesktopPreferences,
        *,
        apply: Callable[[DesktopPreferences], None],
        api_key: tk.StringVar,
        model: tk.StringVar,
        ai_status: tk.StringVar,
        configure_ai: Callable[[], None],
        show_logs: Callable[[], None],
        backup: Callable[[], None],
        exit_backend: Callable[[], None],
    ) -> None:
        self.root, self.scope, self.preferences = root, scope, preferences
        self._apply, self._configure_ai = apply, configure_ai
        self._return_focus: tk.Misc | None = None
        title = {"schedule": "日程卡设置", "dialogue": "对话卡设置", "control": "主控"}[scope]
        root.title("Experience Core · " + title)
        root.geometry("640x690" if scope == "control" else "420x340")
        root.minsize(550 if scope == "control" else 370, 530 if scope == "control" else 310)
        self.chrome = CardWindow(root, palette, title, self.hide)
        body = self.chrome.content
        self.status = tk.StringVar(root)
        self.schedule_pin = tk.BooleanVar(root)
        self.dialogue_pin = tk.BooleanVar(root)
        self.compact = tk.BooleanVar(root)
        self.rows = tk.StringVar(root)
        self.card = tk.BooleanVar(root)
        self.system = tk.BooleanVar(root)
        self.sound = tk.BooleanVar(root)
        self.panels: dict[str, ttk.Frame] = {}
        self.tab_buttons: dict[str, tk.Button] = {}
        self.active_panel = "core" if scope == "control" else scope
        if scope == "control":
            tabs = tk.Frame(body, bg=palette.soft, padx=3, pady=3)
            tabs.pack(fill="x", pady=(0, 12))
            pages = ttk.Frame(body)
            pages.pack(fill="both", expand=True)
            pages.grid_columnconfigure(0, weight=1)
            pages.grid_rowconfigure(0, weight=1)
            for name, label in (("schedule", "日程卡"), ("dialogue", "对话卡"), ("core", "核心")):
                button = tk.Button(
                    tabs,
                    text=label,
                    command=partial(self.show_panel, name),
                    bg=palette.soft,
                    fg=palette.muted,
                    activebackground=palette.selected,
                    activeforeground=palette.ink,
                    relief="flat",
                    borderwidth=0,
                    highlightthickness=0,
                    font=("Microsoft YaHei UI", 10),
                    pady=8,
                )
                button.pack(side="left", fill="x", expand=True, padx=2)
                self.tab_buttons[name] = button
                panel = ttk.Frame(pages, padding=12)
                panel.grid(row=0, column=0, sticky="nsew")
                self.panels[name] = panel
            self.show_panel("core")
        else:
            self.panels[scope] = ttk.Frame(body)
            self.panels[scope].pack(fill="both", expand=True)
        if "schedule" in self.panels:
            panel = self.panels["schedule"]
            ttk.Checkbutton(
                panel, text="置顶日程卡", variable=self.schedule_pin, command=self._schedule_changed
            ).pack(anchor="w", pady=(6, 14))
            ttk.Checkbutton(
                panel, text="紧凑事项列表", variable=self.compact, command=self._schedule_changed
            ).pack(anchor="w", pady=(0, 14))
            ttk.Label(
                panel,
                text="近期事项按时间排列，不铺开空闲时段。\n只影响日程卡，不改变对话卡。",
                wraplength=360,
                justify="left",
            ).pack(anchor="w", pady=8)
        if "dialogue" in self.panels:
            panel = self.panels["dialogue"]
            ttk.Checkbutton(
                panel, text="置顶对话卡", variable=self.dialogue_pin, command=self._dialogue_changed
            ).pack(anchor="w", pady=(6, 14))
            ttk.Label(panel, text="输入框行数").pack(anchor="w")
            box = ttk.Combobox(
                panel, textvariable=self.rows, values=("2", "4", "6"), state="readonly", width=14
            )
            box.pack(anchor="w", pady=(6, 14))
            box.bind("<<ComboboxSelected>>", self._rows_changed)
            ttk.Label(
                panel,
                text="Enter 发送 · Shift+Enter 换行\n上滑展开历史，仅按钮收起。",
                wraplength=360,
                justify="left",
            ).pack(anchor="w")
        if "core" in self.panels:
            panel = self.panels["core"]
            ttk.Label(panel, text="主题随 Windows 应用的浅色／深色设置自动变化。").pack(
                anchor="w", pady=(5, 14)
            )
            ttk.Label(panel, text="提醒方式（可多选）").pack(anchor="w")
            for label, variable in (
                ("独立小提醒卡", self.card),
                ("Windows 系统通知", self.system),
                ("一次轻提示音", self.sound),
            ):
                ttk.Checkbutton(
                    panel, text=label, variable=variable, command=self._notification_changed
                ).pack(anchor="w", pady=3)
            ttk.Label(panel, text="30 秒后收起；稍后 15 分钟，只延后提醒。", wraplength=470).pack(
                anchor="w", pady=(5, 14)
            )
            ttk.Separator(panel).pack(fill="x", pady=(0, 12))
            ttk.Label(panel, text="DeepSeek 官方 API").pack(anchor="w")
            ttk.Label(panel, text="API Key（仅保留在进程内）").pack(anchor="w", pady=(8, 2))
            ttk.Entry(panel, textvariable=api_key, show="•").pack(fill="x")
            line = ttk.Frame(panel)
            line.pack(fill="x", pady=8)
            ttk.Label(line, text="模型").pack(side="left", padx=(0, 8))
            ttk.Entry(line, textvariable=model, width=25).pack(side="left", fill="x", expand=True)
            ttk.Button(line, text="应用 AI 配置", command=lambda: self.guard(configure_ai)).pack(
                side="right", padx=(8, 0)
            )
            ttk.Label(panel, textvariable=ai_status).pack(anchor="w", pady=(0, 12))
            actions = ttk.Frame(panel)
            actions.pack(fill="x")
            ttk.Button(actions, text="运行记录", command=show_logs).pack(side="left")
            ttk.Button(actions, text="备份", command=lambda: self.guard(backup)).pack(
                side="left", padx=8
            )
            ttk.Button(actions, text="退出后台", command=exit_backend).pack(side="right")
        ttk.Label(
            body,
            textvariable=self.status,
            wraplength=500 if scope == "control" else 340,
            justify="left",
        ).pack(fill="x", pady=(12, 0))
        self.refresh(preferences)

    def refresh(self, preferences: DesktopPreferences) -> None:
        self.preferences = preferences
        self.schedule_pin.set(preferences.schedule_pinned)
        self.dialogue_pin.set(preferences.dialogue_pinned)
        self.compact.set(preferences.schedule_compact)
        self.rows.set(str(preferences.input_rows))
        self.card.set(preferences.reminder_card)
        self.system.set(preferences.system_notification)
        self.sound.set(preferences.reminder_sound)

    def _save(self, preferences: DesktopPreferences) -> None:
        self._apply(preferences)
        self.status.set("已保存；本卡入口与主控共用这份配置。")

    def guard(self, operation: Callable[[], None]) -> None:
        try:
            operation()
        except Exception as exc:
            self.refresh(self.preferences)
            self.status.set(
                exc.message
                if isinstance(exc, ExperienceCoreError)
                else "设置未完成：" + type(exc).__name__
            )

    def _schedule_changed(self) -> None:
        self.guard(
            lambda: self._save(
                replace(
                    self.preferences,
                    schedule_pinned=self.schedule_pin.get(),
                    schedule_compact=self.compact.get(),
                )
            )
        )

    def _dialogue_changed(self) -> None:
        self.guard(
            lambda: self._save(
                replace(
                    self.preferences,
                    dialogue_pinned=self.dialogue_pin.get(),
                    input_rows=int(self.rows.get()),
                )
            )
        )

    def _rows_changed(self, event: tk.Event[tk.Misc]) -> None:
        self._dialogue_changed()

    def _notification_changed(self) -> None:
        self.guard(
            lambda: self._save(
                replace(
                    self.preferences,
                    reminder_card=self.card.get(),
                    system_notification=self.system.get(),
                    reminder_sound=self.sound.get(),
                )
            )
        )

    def apply_palette(self, palette: DesktopPalette) -> None:
        self.chrome.apply_palette(palette)
        self.show_panel(self.active_panel)

    def show_panel(self, name: str) -> None:
        self.active_panel = name
        self.panels[name].tkraise()
        palette = self.chrome.palette
        for key, button in self.tab_buttons.items():
            button.configure(
                bg=palette.paper if key == name else palette.soft,
                fg=palette.ink if key == name else palette.muted,
            )

    def show(self, return_focus: tk.Misc | None = None) -> None:
        self._return_focus = return_focus
        self.root.deiconify()
        self.root.lift()

    def hide(self) -> None:
        self.root.withdraw()
        target = self._return_focus
        if target is not None and target.winfo_exists() and target.winfo_viewable():
            target.focus_set()
