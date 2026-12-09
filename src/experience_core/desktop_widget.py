"""两张独立的日程／对话卡；只展示和提交共享后台的状态。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from datetime import date
from functools import partial
from tkinter import ttk
from typing import Literal

from experience_core.application.desktop_backend import BackendUpdate, DesktopBackend
from experience_core.application.desktop_preferences import DesktopPreferences
from experience_core.desktop_card import CardWindow
from experience_core.desktop_conversation import ConversationView
from experience_core.desktop_theme import DesktopPalette
from experience_core.desktop_windows import input_method_active, screen_work_area
from experience_core.domain.schedule import (
    EntryKind,
    EntryState,
    ScheduleEntry,
    has_conflict_note,
    instant,
)
from experience_core.errors import ExperienceCoreError

CardScope = Literal["schedule", "dialogue"]


def card_menu(
    parent: tk.Misc,
    anchor: tk.Widget,
    palette: DesktopPalette,
    items: tuple[tuple[str, Callable[[], None]], ...],
) -> tk.Toplevel:
    # Windows 原生菜单仍绘制浅色系统边框；本卡菜单的颜色由应用自己管理。
    return_focus = parent.focus_get()
    popup = tk.Toplevel(parent)
    popup.withdraw()
    popup.overrideredirect(True)
    popup.transient(parent.winfo_toplevel())
    popup.configure(bg=palette.line, borderwidth=0)
    body = tk.Frame(popup, bg=palette.paper, padx=4, pady=4)
    body.pack(fill="both", expand=True, padx=1, pady=1)

    def dismiss() -> None:
        if popup.winfo_exists():
            popup.grab_release()
            popup.destroy()
            if (
                return_focus is not None
                and return_focus.winfo_exists()
                and return_focus.winfo_viewable()
            ):
                return_focus.focus_set()

    def invoke(command: Callable[[], None]) -> None:
        dismiss()
        command()

    for label, command in items:
        tk.Button(
            body,
            text=label,
            command=partial(invoke, command),
            anchor="w",
            bg=palette.paper,
            fg=palette.ink,
            activebackground=palette.selected,
            activeforeground=palette.ink,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            padx=12,
            pady=7,
            font=("Microsoft YaHei UI", 10),
        ).pack(fill="x")
    popup.update_idletasks()
    area = screen_work_area(parent, anchor.winfo_rootx(), anchor.winfo_rooty())
    x = max(area.left, min(anchor.winfo_rootx(), area.right - popup.winfo_reqwidth()))
    y = max(
        area.top,
        min(anchor.winfo_rooty() + anchor.winfo_height(), area.bottom - popup.winfo_reqheight()),
    )
    popup.geometry(f"+{x}+{y}")

    def outside(event: tk.Event[tk.Misc]) -> None:
        if not (
            popup.winfo_rootx() <= event.x_root < popup.winfo_rootx() + popup.winfo_width()
            and popup.winfo_rooty() <= event.y_root < popup.winfo_rooty() + popup.winfo_height()
        ):
            dismiss()

    popup.bind("<Escape>", lambda event: dismiss())
    popup.bind("<ButtonPress-1>", outside, add=True)

    def focus_lost(event: tk.Event[tk.Misc]) -> None:
        if popup.winfo_exists():
            focused = popup.focus_get()
            if focused is None or focused.winfo_toplevel() is not popup:
                dismiss()

    popup.bind("<FocusOut>", focus_lost, add=True)
    popup.deiconify()
    popup.lift()
    popup.grab_set()
    popup.focus_set()
    return popup


class AgendaCard:
    def __init__(
        self,
        root: tk.Toplevel,
        backend: DesktopBackend,
        palette: DesktopPalette,
        *,
        open_settings: Callable[[CardScope], None],
        open_manager: Callable[[str], None],
        toggle_pin: Callable[[CardScope], None],
        select: Callable[[str], None],
        complete: Callable[[str], None],
    ) -> None:
        self.root, self.backend, self.palette = root, backend, palette
        self._settings, self._manager, self._toggle_pin = open_settings, open_manager, toggle_pin
        self._select, self._complete = select, complete
        self.preferences = DesktopPreferences()
        self.entries: dict[str, ScheduleEntry] = {}
        self.complete_buttons: dict[str, ttk.Button] = {}
        self.selected_entry_id: str | None = None
        self._snapshot: object = None
        root.title("Experience Core · 日程卡")
        root.geometry("390x570")
        root.minsize(340, 360)
        self.chrome = CardWindow(root, palette, "日程", self.hide, menu=self.menu)
        body = self.chrome.content
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(body, bg=palette.paper, highlightthickness=0, borderwidth=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.scrollbar.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=self._scroll_changed)
        self.canvas.bind("<Configure>", self._resized)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.refresh()

    def menu(self, anchor: tk.Widget) -> None:
        card_menu(
            self.root,
            anchor,
            self.palette,
            (
                ("日程管理", lambda: self._manager("schedule")),
                ("技能管理", lambda: self._manager("skills")),
                ("日程卡设置", lambda: self._settings("schedule")),
                (
                    "取消置顶" if self.preferences.schedule_pinned else "置顶日程卡",
                    lambda: self._toggle_pin("schedule"),
                ),
            ),
        )

    def hide(self) -> None:
        self.root.withdraw()

    def show(self) -> None:
        self.refresh()
        self.root.deiconify()
        self.root.lift()

    def apply_preferences(self, preferences: DesktopPreferences) -> None:
        self.preferences = preferences
        self.root.attributes("-topmost", preferences.schedule_pinned)
        self.render()

    def apply_palette(self, palette: DesktopPalette) -> None:
        self.palette = palette
        self.chrome.apply_palette(palette)
        self.canvas.configure(bg=palette.paper)
        self.render()

    def refresh(self, entries: tuple[ScheduleEntry, ...] | None = None) -> None:
        values = self.backend.service.entries() if entries is None else entries
        self.entries = {entry.entry_id: entry for entry in values}
        if self.selected_entry_id not in self.entries or (
            self.selected_entry_id
            and self.entries[self.selected_entry_id].state is not EntryState.OPEN
        ):
            self.selected_entry_id = None
        snapshot = (values, date.today(), self.selected_entry_id)
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            self.render()

    def render(self) -> None:
        canvas, palette = self.canvas, self.palette
        previous = canvas.yview()[0]
        for button in self.complete_buttons.values():
            button.destroy()
        self.complete_buttons.clear()
        canvas.delete("all")
        width = max(canvas.winfo_width(), 270)
        today = date.today()

        def is_stale(item: ScheduleEntry) -> bool:
            """已过日期、且不需要勾选完成的事项：保留历史，但不该压在今天与接下来上面。

            这类事项（时间事件、到点提醒）过了就只是历史；若仍按开始时刻升序参与统一
            排序，三十天前的活动会永远排在明天的安排之前，把「近期事项」挤下去
            （评审 P2）。

            判定写成「**不是**需要完成的类型」而不是逐个列举要下沉的类型：后者每加
            一种不要求完成的事项就得同步改这里，漏一次就重新出现同类问题——到点提醒
            正是这样被漏掉的（评审 P2）。备忘事件（task）不同：过期未完成正是需要
            处理的事，仍保留在靠前位置。
            """
            if item.draft.kind is EntryKind.TASK or item.planned_start is None:
                return False
            return instant(item.planned_start).astimezone().date() < today

        entries = sorted(
            (
                item
                for item in self.entries.values()
                if item.state is EntryState.OPEN and item.draft.kind is not EntryKind.MEMO
            ),
            key=lambda item: (
                is_stale(item),
                item.draft.kind is EntryKind.TASK,
                item.planned_start is None,
                item.planned_start or "",
                item.created_at,
                item.entry_id,
            ),
        )
        y, group = 3, ""
        row_height = 58 if self.preferences.schedule_compact else 72
        for item in entries:
            is_task = item.draft.kind is EntryKind.TASK
            start = instant(item.planned_start).astimezone() if item.planned_start else None
            if start is None:
                current_group = "待安排"
            elif start.date() < date.today():
                current_group = "较早未完成" if is_task else "较早时间"
            elif start.date() == date.today():
                current_group = "今天  " + start.strftime("%m.%d")
            else:
                current_group = start.strftime("%m.%d") + "  周" + "一二三四五六日"[start.weekday()]
            current_group = ("备忘事件 · " if is_task else "时间事件 · ") + current_group
            if current_group != group:
                group = current_group
                canvas.create_text(
                    8,
                    y + 8,
                    text=group,
                    fill=palette.muted,
                    anchor="nw",
                    font=("Microsoft YaHei UI", 9),
                )
                y += 37
            tag = "entry-" + item.entry_id
            if item.entry_id == self.selected_entry_id:
                canvas.create_rectangle(
                    1, y, width - 1, y + row_height - 5, fill=palette.soft, outline="", tags=tag
                )
            canvas.create_text(
                8,
                y + 10,
                text=start.strftime("%H:%M") if start else "待定",
                fill=palette.muted,
                anchor="nw",
                font=("Segoe UI", 10),
                tags=tag,
            )
            length = max(4, int((width - 80 - (65 if is_task else 0)) / 15))
            title = item.draft.title
            if len(title) > length:
                title = title[: length - 1] + "…"
            canvas.create_text(
                66,
                y + 8,
                text=title,
                fill=palette.ink,
                anchor="nw",
                font=("Microsoft YaHei UI", 11),
                tags=tag,
            )
            detail = (
                "到点提醒"
                if item.draft.kind is EntryKind.REMINDER
                else (
                    "耗时未知"
                    if item.draft.minutes is None
                    else f"{item.draft.minutes} 分钟" + (" · 估计" if item.draft.estimated else "")
                )
            )
            if item.snoozed_until:
                detail = "下次提醒 " + instant(item.snoozed_until).astimezone().strftime("%H:%M")
            elif item.draft.tags:
                detail += " · " + item.draft.tags[0]
            # 冲突必须在这一行就能看见：它既可能属于被挤掉排期的那一项（显示为
            # 待定），也可能属于已开始、只能保留原时刻的那一项。两者都要有可见提示，
            # 否则数据库里记着冲突、日常入口却看不出任何异常（评审 P2）。
            conflicted = has_conflict_note(item.reason)
            if conflicted:
                detail = "时间重叠，需要调整"
            canvas.create_text(
                66,
                y + 33,
                text=detail,
                fill=palette.warning if conflicted else palette.muted,
                anchor="nw",
                font=("Microsoft YaHei UI", 9),
                tags=tag,
            )
            canvas.tag_bind(tag, "<Button-1>", partial(self._clicked, item.entry_id))
            if is_task:
                button = ttk.Button(
                    canvas, text="完成", width=5, command=partial(self._complete, item.entry_id)
                )
                canvas.create_window(width - 5, y + 22, window=button, anchor="e")
                self.complete_buttons[item.entry_id] = button
            y += row_height
        if not entries:
            canvas.create_text(
                12,
                36,
                text="还没有安排\n到对话卡说一声。",
                fill=palette.muted,
                anchor="nw",
                font=("Microsoft YaHei UI", 11),
            )
        canvas.configure(scrollregion=(0, 0, width, max(160, y + 12)))
        canvas.yview_moveto(previous)

    def _clicked(self, entry_id: str, event: tk.Event[tk.Misc]) -> None:
        self.selected_entry_id = entry_id
        self._select(entry_id)
        self.render()

    def _resized(self, event: tk.Event[tk.Misc]) -> None:
        self.render()

    def _wheel(self, event: tk.Event[tk.Misc]) -> str:
        self.canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def _scroll_changed(self, first: float, last: float) -> None:
        self.scrollbar.set(float(first), float(last))
        if float(first) <= 0 and float(last) >= 1:
            self.scrollbar.grid_remove()
        else:
            self.scrollbar.grid()


class ConversationCard:
    def __init__(
        self,
        root: tk.Toplevel,
        backend: DesktopBackend,
        palette: DesktopPalette,
        *,
        open_settings: Callable[[CardScope], None],
        open_control: Callable[[], None],
        open_manager: Callable[[str], None],
        toggle_pin: Callable[[CardScope], None],
    ) -> None:
        self.root, self.backend, self.palette = root, backend, palette
        self._settings, self._control, self._manager = open_settings, open_control, open_manager
        self._toggle_pin = toggle_pin
        self.preferences = DesktopPreferences()
        self.selected_entry_id: str | None = None
        self.expanded = False
        self._history_opened = False
        self._latest_input_id: str | None = None
        self._last_reply = ""
        root.title("Experience Core · 对话卡")
        root.geometry("390x390")
        root.minsize(340, 350)
        self.chrome = CardWindow(root, palette, "和 AI 说一声", self.hide, menu=self.menu)
        body = self.chrome.content
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        self.latest_text = tk.Text(
            body,
            height=3,
            wrap="word",
            state="disabled",
            bg=palette.paper,
            fg=palette.ink,
            font=("Microsoft YaHei UI", 11),
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
        )
        self.latest_text.grid(row=0, column=0, sticky="nsew")
        self.latest_text.bind("<MouseWheel>", self._peek_wheel)
        self.history_frame = tk.Frame(body, bg=palette.paper)
        self.history_frame.grid(row=0, column=0, sticky="nsew")
        self.history_frame.grid_columnconfigure(0, weight=1)
        self.history_frame.grid_rowconfigure(1, weight=1)
        bar = tk.Frame(self.history_frame, bg=palette.paper)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(bar, text="完整对话").pack(side="left")
        ttk.Button(bar, text="收起", command=self.collapse, padding=(8, 3)).pack(side="right")
        self.history = tk.Text(
            self.history_frame,
            wrap="word",
            height=4,
            bg=palette.paper,
            fg=palette.ink,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            state="disabled",
            font=("Microsoft YaHei UI", 10),
        )
        self.history.grid(row=1, column=0, sticky="nsew")
        self.history_view = ConversationView(self.history, palette, self.retry)
        self.history_frame.grid_remove()
        self.expand_button = ttk.Button(
            body, text="⌃  上滑展开对话", command=self.expand, padding=(7, 4)
        )
        self.expand_button.grid(row=1, column=0, sticky="ew", pady=(8, 10))
        self.retry_button = ttk.Button(
            body, text="处理这条输入", command=self.retry_latest, padding=(7, 3)
        )
        self.retry_button.grid(row=2, column=0, sticky="w", pady=(0, 7))
        self.retry_button.grid_remove()
        self.context = tk.Frame(body, bg=palette.soft)
        self.context.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        self.context.grid_columnconfigure(0, weight=1)
        self.context_label = tk.StringVar(root)
        tk.Label(
            self.context,
            textvariable=self.context_label,
            bg=palette.soft,
            fg=palette.muted,
            anchor="w",
            font=("Microsoft YaHei UI", 9),
            wraplength=250,
        ).grid(row=0, column=0, sticky="ew", padx=7, pady=4)
        tk.Button(
            self.context,
            text="×",
            command=self.clear_selection,
            bg=palette.soft,
            fg=palette.muted,
            relief="flat",
            borderwidth=0,
        ).grid(row=0, column=1)
        self.context.grid_remove()
        composer = tk.Frame(body, bg=palette.soft)
        composer.grid(row=4, column=0, sticky="ew")
        self.input_box = tk.Text(
            composer,
            height=2,
            wrap="word",
            bg=palette.soft,
            fg=palette.ink,
            insertbackground=palette.accent,
            selectbackground=palette.selected,
            selectforeground=palette.ink,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=8,
            font=("Microsoft YaHei UI", 11),
        )
        self.input_box.pack(fill="x")
        self.input_box.bind("<Return>", self._send_key)
        bottom = tk.Frame(composer, bg=palette.soft)
        bottom.pack(fill="x", padx=8, pady=(0, 7))
        tk.Label(
            bottom,
            text="Enter 发送 · Shift+Enter 换行",
            bg=palette.soft,
            fg=palette.muted,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left")
        self.send_button = ttk.Button(
            bottom, text="↑", width=3, command=self.submit, style="Primary.TButton"
        )
        self.send_button.pack(side="right")
        self.status = tk.StringVar(root, backend.status)
        tk.Label(
            body,
            textvariable=self.status,
            bg=palette.paper,
            fg=palette.muted,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
            wraplength=300,
            height=2,
        ).grid(row=5, column=0, sticky="ew", pady=(9, 0))
        self.refresh()

    def menu(self, anchor: tk.Widget) -> None:
        card_menu(
            self.root,
            anchor,
            self.palette,
            (
                ("日程管理", lambda: self._manager("schedule")),
                ("技能管理", lambda: self._manager("skills")),
                ("对话卡设置", lambda: self._settings("dialogue")),
                (
                    "取消置顶" if self.preferences.dialogue_pinned else "置顶对话卡",
                    lambda: self._toggle_pin("dialogue"),
                ),
            ),
        )

    def hide(self) -> None:
        self.root.withdraw()

    def show(self) -> None:
        self.refresh()
        self.root.deiconify()
        self.root.lift()
        self.input_box.focus_set()

    def apply_preferences(self, preferences: DesktopPreferences) -> None:
        old_rows = self.preferences.input_rows
        self.preferences = preferences
        self.root.attributes("-topmost", preferences.dialogue_pinned)
        self.input_box.configure(height=preferences.input_rows)
        if old_rows != preferences.input_rows:
            self.root.update_idletasks()
            height = max(350, self.root.winfo_height() + (preferences.input_rows - old_rows) * 23)
            self.root.geometry(f"{self.root.winfo_width()}x{height}")

    def apply_palette(self, palette: DesktopPalette) -> None:
        self.palette = palette
        self.chrome.apply_palette(palette)
        self.history_view.apply_palette(palette)

    def select(self, entry: ScheduleEntry) -> None:
        self.selected_entry_id = entry.entry_id
        self.context_label.set("正在讨论：" + entry.draft.title)
        self.context.grid()

    def clear_selection(self) -> None:
        self.selected_entry_id = None
        self.context.grid_remove()

    def _peek_wheel(self, event: tk.Event[tk.Misc]) -> str:
        if event.delta > 0:
            self.expand()
        return "break"

    def _resize_history(self, delta: int) -> None:
        self.root.update_idletasks()
        height = max(350, self.root.winfo_height() + delta)
        top = max(10, self.root.winfo_y() - delta)
        self.root.geometry(f"{self.root.winfo_width()}x{height}{self.root.winfo_x():+d}{top:+d}")

    def expand(self) -> None:
        if self.expanded:
            return
        self.expanded = True
        self.latest_text.grid_remove()
        self.expand_button.grid_remove()
        self.history_frame.grid()
        self._resize_history(240)
        self.root.update_idletasks()
        self.history_view.render(self.backend.service.inbox()[:60])
        if not self._history_opened:
            self.history.see("end")
            self._history_opened = True

    def collapse(self) -> None:
        if not self.expanded:
            return
        self.expanded = False
        self.history_frame.grid_remove()
        self.latest_text.grid()
        self.expand_button.grid()
        self._resize_history(-240)

    def _send_key(self, event: tk.Event[tk.Misc]) -> str | None:
        if int(event.state) & 1 or input_method_active(self.input_box):
            return None
        self.submit()
        return "break"

    def submit(self) -> None:
        try:
            self.backend.submit(
                self.input_box.get("1.0", "end-1c"), selected_entry_id=self.selected_entry_id
            )
            self.input_box.delete("1.0", "end")
            self.refresh()
        except ExperienceCoreError as exc:
            self.status.set(exc.message)

    def retry_latest(self) -> None:
        if self._latest_input_id:
            self.retry(self._latest_input_id)

    def retry(self, input_id: str) -> None:
        try:
            self.backend.enqueue(input_id, selected_entry_id=self.selected_entry_id)
            self.status.set(self.backend.status)
            if not self.backend.configured:
                self._control()
        except ExperienceCoreError as exc:
            self.status.set(exc.message)

    def refresh(self, update: BackendUpdate | None = None) -> None:
        self.status.set(self.backend.status)
        inbox = self.backend.service.inbox()[:60]
        latest = inbox[0] if inbox else None
        self._latest_input_id = latest.input_id if latest else None
        reply = "说说接下来要做的事。\n比如：“明天下午整理项目方案，半小时。”"
        if latest is not None:
            reply = latest.reply or {
                "pending": "输入已保存，等待 AI 处理。",
                "running": "正在理解你的安排…",
                "failed": "这次处理未完成，原话已保留，可以重试。",
                "restricted": "这条输入疑似包含凭据，仅在本地保留。",
            }.get(latest.status, "已保存。")
        if reply != self._last_reply:
            self._last_reply = reply
            self.latest_text.configure(state="normal")
            self.latest_text.delete("1.0", "end")
            self.latest_text.insert("1.0", reply)
            self.latest_text.configure(state="disabled")
        if latest and latest.status in {"pending", "failed"}:
            self.retry_button.configure(
                text="重试这条输入" if latest.status == "failed" else "处理这条输入"
            )
            self.retry_button.grid()
        else:
            self.retry_button.grid_remove()
        if self.expanded:
            self.history_view.render(inbox)
