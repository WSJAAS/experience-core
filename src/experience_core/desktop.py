"""日程默认的双模块桌面：日程表与连续对话，技能管理与次级工具页。"""

from __future__ import annotations

import os
import re
import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4

from experience_core.adapters.deepseek import DEFAULT_MODEL, DeepSeekClient
from experience_core.adapters.sqlite.catalog import MemoSummary, SkillSummary
from experience_core.application.backup import BackupService
from experience_core.application.catalog import CatalogService
from experience_core.application.desktop_backend import BackendUpdate, DesktopBackend
from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.desktop_card import CardWindow
from experience_core.desktop_conversation import ConversationView
from experience_core.desktop_theme import (
    DARK,
    LIGHT,
    DesktopPalette,
    apply_widget_palette,
    configure_styles,
)
from experience_core.desktop_windows import input_method_active
from experience_core.domain.conversation import Extraction
from experience_core.domain.schedule import (
    EntryKind,
    EntryState,
    ScheduleDraft,
    ScheduleEntry,
    instant,
)
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import ExperienceCoreError, InvalidInputError

WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")
_STATE = {"open": "待办", "done": "已完成", "cancelled": "已取消"}
_REMINDER = {"pending": "待提醒", "sending": "触发中", "sent": "已触发", "missed": "已错过"}


def display_time(value: str | None) -> str:
    return "未排期" if value is None else instant(value).astimezone().strftime("%m-%d %H:%M")


class SchedulerWindow:
    def __init__(
        self,
        root: tk.Tk | tk.Toplevel,
        service: ScheduleService,
        *,
        backend: DesktopBackend | None = None,
        hosted: bool = False,
    ) -> None:
        self.root, self.service = root, service
        self.theme = DARK
        self.theme_label = tk.StringVar(value="切换日间主题")
        self.catalog = CatalogService(service.storage, service.context)
        self.backend = backend or DesktopBackend(service)
        self.hosted = hosted
        self._owns_backend = backend is None
        self._settings_return_focus: tk.Misc | None = None
        self.on_theme_change: Callable[[], None] | None = None
        self.settings_opener: Callable[[tk.Misc | None], None] | None = None
        self.chrome: CardWindow | None = None
        self._submitted_views: dict[str, tuple[date, str | None]] = {}
        self.closed = False
        self.current_page = "schedule"
        self.selected_entry_id: str | None = None
        self.selected_day = date.today()
        self.calendar_mode = "day"
        self.api_key = tk.StringVar(value=os.environ.get("DEEPSEEK_API_KEY", ""))
        self.model = tk.StringVar(value=os.environ.get("DEEPSEEK_MODEL", DEFAULT_MODEL))
        self.auto_ai = tk.BooleanVar(value=True)
        self.minutes, self.fixed_start = tk.StringVar(), tk.StringVar()
        self.status = tk.StringVar(value="准备好了。说说接下来要做的事。")
        self.selection_label = tk.StringVar(value="连续对话 · 可以接着修改刚才的安排")
        self.ai_status = tk.StringVar()
        self.date_label = tk.StringVar()
        self.detail = tk.StringVar()
        self.skill_query, self.skill_tag = tk.StringVar(), tk.StringVar(value="全部标签")
        self.memo_query, self.memo_tag = tk.StringVar(), tk.StringVar(value="全部标签")
        self.entries: dict[str, ScheduleEntry] = {}
        self.skill_rows: dict[str, SkillSummary] = {}
        self.memo_rows: dict[str, MemoSummary] = {}
        self.popups: dict[str, tuple[str | None, tk.Toplevel]] = {}
        self._snapshot: object = None
        self.pages: dict[str, tk.Frame] = {}
        self.nav_buttons: dict[str, tk.Button] = {}
        self._build()
        self.conversation_view = ConversationView(self.chat_text, self.theme, self.retry)
        self._apply_widget_theme(self.root, self.theme, self.theme)
        self.refresh(force=True)
        self.show_page("schedule")
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.timer: str | None = None if hosted else self.root.after(500, self.tick)
        if self._owns_backend and self.api_key.get().strip():
            self.guard(partial(self.apply_settings, False))

    @property
    def future(self) -> Future[None] | None:
        return self.backend.future

    def _configure_styles(self) -> None:
        configure_styles(self.root, self.theme)

    def _apply_widget_theme(
        self,
        widget: tk.Misc,
        old: DesktopPalette,
        new: DesktopPalette,
    ) -> None:
        apply_widget_palette(widget, old, new)

    def toggle_theme(self) -> None:
        """即时切换全部页面，保留输入、选中事项及正在进行的请求。"""
        self.apply_theme(LIGHT if self.theme is DARK else DARK)
        if self.on_theme_change is not None:
            self.on_theme_change()

    def apply_theme(self, theme: DesktopPalette) -> None:
        previous, self.theme = self.theme, theme
        self.theme_label.set("切换夜间主题" if self.theme is LIGHT else "切换日间主题")
        self._configure_styles()
        self._apply_widget_theme(self.root, previous, self.theme)
        self.conversation_view.apply_palette(self.theme)
        self.chat_text.tag_configure("user", foreground=self.theme.accent)
        self.chat_text.tag_configure("assistant", foreground=self.theme.muted)
        for tag in self.chat_text.tag_names():
            if tag.startswith("retry-"):
                self.chat_text.tag_configure(tag, foreground=self.theme.accent)
        self.render_calendar()
        if self.chrome is not None:
            self.chrome.palette = theme
            self.chrome.draw()

    def _build(self) -> None:
        self.root.title("Experience Core — 日程与技能")
        self.root.geometry("1280x850")
        self.root.minsize(1040, 700)
        self.root.configure(bg=self.theme.background)
        self._configure_styles()
        surface: tk.Misc = self.root
        if self.hosted and isinstance(self.root, tk.Toplevel):
            self.chrome = CardWindow(self.root, self.theme, "日程与技能管理", self.close)
            surface = self.chrome.content
        surface.grid_rowconfigure(0, weight=1)
        surface.grid_columnconfigure(1, weight=1)
        sidebar = tk.Frame(surface, width=152, bg=self.theme.nav)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        tk.Label(
            sidebar,
            text="EXPERIENCE",
            bg=self.theme.nav,
            fg=self.theme.muted,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", padx=20, pady=(24, 0))
        tk.Label(
            sidebar,
            text="Core",
            bg=self.theme.nav,
            fg=self.theme.ink,
            font=("Segoe UI", 23, "bold"),
        ).pack(anchor="w", padx=18, pady=(0, 27))
        for key, title in (("schedule", "日程"), ("skills", "技能管理")):
            button = tk.Button(
                sidebar,
                text=title,
                bg=self.theme.nav,
                fg=self.theme.ink,
                activebackground=self.theme.soft,
                relief="flat",
                anchor="w",
                padx=16,
                pady=12,
                font=("Microsoft YaHei UI", 11),
                command=partial(self.show_page, key),
            )
            button.pack(fill="x", padx=10, pady=3)
            self.nav_buttons[key] = button
        tk.Label(
            sidebar,
            text="本地保存\n你的日程与方法",
            bg=self.theme.nav,
            fg=self.theme.muted,
            justify="left",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="bottom", anchor="w", padx=20, pady=20)
        tk.Button(
            sidebar,
            text="设置与记录",
            bg=self.theme.nav,
            fg=self.theme.muted,
            relief="flat",
            padx=15,
            pady=10,
            command=partial(self.show_page, "settings"),
        ).pack(side="bottom", fill="x", padx=10)
        if not self.hosted:
            tk.Button(
                sidebar,
                textvariable=self.theme_label,
                bg=self.theme.nav,
                fg=self.theme.muted,
                relief="flat",
                padx=15,
                pady=10,
                command=self.toggle_theme,
            ).pack(side="bottom", fill="x", padx=10)
        self.content = tk.Frame(surface, bg=self.theme.background)
        self.content.grid(row=0, column=1, sticky="nsew", padx=24, pady=(22, 12))
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)
        for key in ("schedule", "skills", "management"):
            page = tk.Frame(self.content, bg=self.theme.background)
            page.grid(row=0, column=0, sticky="nsew")
            self.pages[key] = page
        self._build_schedule()
        self._build_skills()
        self._build_management()
        self._build_settings()
        tk.Label(
            self.content,
            textvariable=self.status,
            bg=self.theme.background,
            fg=self.theme.muted,
            anchor="w",
            wraplength=980,
            font=("Microsoft YaHei UI", 9),
        ).grid(row=1, column=0, sticky="ew", pady=(10, 0))

    def _heading(self, parent: tk.Frame, title: str, subtitle: str) -> tk.Frame:
        frame = tk.Frame(parent, bg=self.theme.background)
        frame.pack(fill="x", pady=(0, 18))
        tk.Label(
            frame,
            text=title,
            font=("Microsoft YaHei UI", 22, "bold"),
            bg=self.theme.background,
            fg=self.theme.ink,
        ).pack(anchor="w")
        tk.Label(frame, text=subtitle, bg=self.theme.background, fg=self.theme.muted).pack(
            anchor="w", pady=(4, 0)
        )
        return frame

    def _build_schedule(self) -> None:
        page = self.pages["schedule"]
        header = tk.Frame(page, bg=self.theme.background)
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header,
            text="日程",
            font=("Microsoft YaHei UI", 22, "bold"),
            bg=self.theme.background,
            fg=self.theme.ink,
        ).pack(side="left")
        ttk.Button(header, text="日程管理", command=partial(self.show_page, "management")).pack(
            side="right"
        )
        panels = tk.PanedWindow(
            page,
            orient="horizontal",
            bg=self.theme.background,
            sashwidth=14,
            relief="flat",
            borderwidth=0,
        )
        panels.pack(fill="both", expand=True)
        calendar = tk.Frame(
            panels, bg=self.theme.paper, highlightbackground=self.theme.line, highlightthickness=1
        )
        chat = tk.Frame(
            panels, bg=self.theme.paper, highlightbackground=self.theme.line, highlightthickness=1
        )
        panels.add(calendar, minsize=460, width=660, stretch="always")
        panels.add(chat, minsize=310, width=350, stretch="always")
        chat.grid_columnconfigure(0, weight=1)
        chat.grid_rowconfigure(1, weight=1)
        toolbar = tk.Frame(calendar, bg=self.theme.paper)
        toolbar.pack(fill="x", padx=16, pady=14)
        ttk.Button(toolbar, text="‹", width=2, command=partial(self.move_day, -1)).pack(side="left")
        ttk.Button(toolbar, text="今天", command=self.today).pack(side="left", padx=4)
        ttk.Button(toolbar, text="›", width=2, command=partial(self.move_day, 1)).pack(side="left")
        tk.Label(
            toolbar,
            textvariable=self.date_label,
            bg=self.theme.paper,
            fg=self.theme.ink,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side="left", padx=10)
        ttk.Button(
            toolbar, text="周", width=3, command=partial(self.set_calendar_mode, "week")
        ).pack(side="right")
        ttk.Button(
            toolbar, text="日", width=3, command=partial(self.set_calendar_mode, "day")
        ).pack(side="right", padx=3)
        grid = tk.Frame(calendar, bg=self.theme.paper)
        grid.pack(fill="both", expand=True)
        self.calendar = tk.Canvas(grid, bg=self.theme.paper, highlightthickness=0)
        scroll = ttk.Scrollbar(grid, orient="vertical", command=self.calendar.yview)
        self.calendar.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.calendar.pack(fill="both", expand=True)
        self.calendar.bind("<Configure>", self._calendar_resized)
        self.calendar.bind("<MouseWheel>", self._calendar_wheel)
        self.unplanned = tk.StringVar()
        tk.Label(
            calendar,
            textvariable=self.unplanned,
            bg=self.theme.paper,
            fg=self.theme.muted,
            anchor="w",
            padx=18,
            pady=10,
        ).pack(fill="x")
        chat_head = tk.Frame(chat, bg=self.theme.paper)
        chat_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(17, 5))
        tk.Label(
            chat_head,
            text="和 AI 说一声",
            bg=self.theme.paper,
            fg=self.theme.ink,
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(anchor="w")
        ttk.Button(
            chat_head, textvariable=self.ai_status, command=partial(self.show_page, "settings")
        ).pack(anchor="w", pady=(5, 0))
        self.chat_text = tk.Text(
            chat,
            wrap="word",
            bg=self.theme.paper,
            fg=self.theme.ink,
            relief="flat",
            borderwidth=0,
            padx=17,
            pady=12,
            font=("Microsoft YaHei UI", 10),
            state="disabled",
            width=28,
            height=1,
        )
        self.chat_text.grid(row=1, column=0, sticky="nsew")
        self.chat_text.tag_configure(
            "user",
            foreground=self.theme.accent,
            font=("Microsoft YaHei UI", 9, "bold"),
            spacing1=12,
        )
        self.chat_text.tag_configure(
            "assistant",
            foreground=self.theme.muted,
            font=("Microsoft YaHei UI", 9, "bold"),
            spacing1=12,
        )
        self.chat_text.tag_configure("body", spacing1=5, spacing3=14)
        tk.Label(
            chat,
            textvariable=self.selection_label,
            bg=self.theme.background,
            fg=self.theme.muted,
            anchor="w",
            wraplength=290,
            padx=12,
            pady=9,
            font=("Microsoft YaHei UI", 9),
        ).grid(row=2, column=0, sticky="ew", padx=12)
        composer = tk.Frame(
            chat, bg=self.theme.paper, highlightbackground=self.theme.line, highlightthickness=1
        )
        composer.grid(row=3, column=0, sticky="ew", padx=12, pady=(10, 6))
        self.input_box = tk.Text(
            composer,
            height=4,
            wrap="word",
            relief="flat",
            padx=10,
            pady=8,
            bg=self.theme.paper,
            fg=self.theme.ink,
            insertbackground=self.theme.accent,
            font=("Microsoft YaHei UI", 11),
            width=24,
        )
        self.input_box.pack(fill="x")
        self.input_box.bind("<Return>", self._send_key)
        send_row = tk.Frame(composer, bg=self.theme.paper)
        send_row.pack(fill="x", padx=9, pady=(0, 9))
        tk.Label(
            send_row,
            text="Enter 发送 · Shift+Enter 换行",
            bg=self.theme.paper,
            fg=self.theme.muted,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left")
        self.send_button = ttk.Button(
            send_row, text="发送", style="Primary.TButton", command=partial(self.guard, self.submit)
        )
        self.send_button.pack(side="right")
        tk.Label(
            chat,
            text="如：明天下午三点开会，半小时",
            bg=self.theme.paper,
            fg=self.theme.muted,
            font=("Microsoft YaHei UI", 9),
        ).grid(row=4, column=0, sticky="w", padx=15, pady=(0, 12))

    def _build_skills(self) -> None:
        page = self.pages["skills"]
        self._heading(page, "技能管理", "按标签找到方法，保留来源、修订和审核状态")
        toolbar = tk.Frame(page, bg=self.theme.background)
        toolbar.pack(fill="x", pady=(0, 12))
        ttk.Entry(toolbar, textvariable=self.skill_query, width=26).pack(side="left")
        self.skill_tag_box = ttk.Combobox(
            toolbar, textvariable=self.skill_tag, state="readonly", width=13
        )
        self.skill_tag_box.pack(side="left", padx=8)
        self.skill_tag_box.bind("<<ComboboxSelected>>", self._skill_filter_changed)
        ttk.Button(toolbar, text="查找", command=partial(self.guard, self.refresh_skills)).pack(
            side="left"
        )
        ttk.Button(toolbar, text="清除", command=self.clear_skill_filter).pack(side="left", padx=4)
        ttk.Button(
            toolbar,
            text="新增技能",
            style="Primary.TButton",
            command=partial(self.edit_skill, False),
        ).pack(side="right")
        ttk.Button(toolbar, text="导入文本", command=partial(self.guard, self.import_skill)).pack(
            side="right", padx=8
        )
        panes = tk.PanedWindow(page, bg=self.theme.background, sashwidth=16, borderwidth=0)
        panes.pack(fill="both", expand=True)
        left = tk.Frame(panes, bg=self.theme.paper)
        right = tk.Frame(panes, bg=self.theme.paper)
        panes.add(left, minsize=360, width=500)
        panes.add(right, minsize=320, width=430)
        self.skills_tree = ttk.Treeview(
            left, columns=("title", "status", "tags"), show="headings", selectmode="browse"
        )
        for key, title, width in (
            ("title", "名称", 240),
            ("status", "版本", 110),
            ("tags", "标签", 150),
        ):
            self.skills_tree.heading(key, text=title)
            self.skills_tree.column(key, width=width, stretch=key == "title")
        self.skills_tree.pack(fill="both", expand=True)
        self.skills_tree.bind("<<TreeviewSelect>>", self._skill_selected)
        self.skill_title = tk.StringVar(value="选择一个技能")
        self.skill_info = tk.StringVar(value="这里查看正文；不会自动执行技能。")
        tk.Label(
            right,
            textvariable=self.skill_title,
            bg=self.theme.paper,
            fg=self.theme.ink,
            font=("Microsoft YaHei UI", 16, "bold"),
            wraplength=390,
            anchor="w",
        ).pack(fill="x", padx=20, pady=(20, 8))
        tk.Label(
            right,
            textvariable=self.skill_info,
            bg=self.theme.paper,
            fg=self.theme.muted,
            wraplength=390,
            anchor="w",
            justify="left",
        ).pack(fill="x", padx=20)
        self.skill_body = tk.Text(
            right,
            bg=self.theme.paper,
            fg=self.theme.ink,
            wrap="word",
            relief="flat",
            padx=20,
            pady=20,
            state="disabled",
            font=("Microsoft YaHei UI", 11),
            width=30,
        )
        self.skill_body.pack(fill="both", expand=True)
        row = tk.Frame(right, bg=self.theme.paper)
        row.pack(fill="x", padx=20, pady=16)
        ttk.Button(row, text="修改为草稿", command=partial(self.edit_skill, True)).pack(side="left")
        ttk.Button(
            row,
            text="审核发布",
            style="Primary.TButton",
            command=partial(self.guard, self.publish_skill),
        ).pack(side="right")

    def _build_management(self) -> None:
        page = self.pages["management"]
        self._heading(page, "日程管理", "完整列表与原始备忘，日常操作留在首页")
        row = tk.Frame(page, bg=self.theme.background)
        row.pack(fill="x", pady=(0, 12))
        ttk.Button(row, text="‹ 返回日程", command=partial(self.show_page, "schedule")).pack(
            side="left"
        )
        ttk.Button(row, text="手工补录", command=self.open_manual).pack(side="right")
        tabs = ttk.Notebook(page)
        tabs.pack(fill="both", expand=True)
        schedule_tab, memo_tab = ttk.Frame(tabs, padding=12), ttk.Frame(tabs, padding=12)
        tabs.add(schedule_tab, text="事项列表")
        tabs.add(memo_tab, text="备忘资料")
        self.tree = ttk.Treeview(
            schedule_tab,
            columns=("state", "start", "minutes", "title", "reminder"),
            show="headings",
            selectmode="browse",
        )
        for key, label, width in (
            ("state", "状态", 80),
            ("start", "开始 / 提醒", 130),
            ("minutes", "耗时", 110),
            ("title", "事项", 380),
            ("reminder", "提醒", 90),
        ):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, stretch=key == "title")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.selection_changed)
        ttk.Label(schedule_tab, textvariable=self.detail, wraplength=950).pack(anchor="w", pady=10)
        actions = ttk.Frame(schedule_tab)
        actions.pack(fill="x")
        self.complete_button = ttk.Button(
            actions, text="完成", command=partial(self.guard, partial(self.act, "done"))
        )
        for label, action in (("推迟 15 分钟", "postpone"), ("取消", "cancel")):
            ttk.Button(
                actions, text=label, command=partial(self.guard, partial(self.act, action))
            ).pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="查看原话", command=partial(self.guard, self.show_source)).pack(
            side="left"
        )
        memo_bar = ttk.Frame(memo_tab)
        memo_bar.pack(fill="x", pady=(0, 10))
        ttk.Entry(memo_bar, textvariable=self.memo_query, width=30).pack(side="left")
        self.memo_tag_box = ttk.Combobox(
            memo_bar, textvariable=self.memo_tag, state="readonly", width=15
        )
        self.memo_tag_box.pack(side="left", padx=8)
        ttk.Button(
            memo_bar, text="按标题 / 标签查找", command=partial(self.guard, self.refresh_memos)
        ).pack(side="left")
        self.memos_tree = ttk.Treeview(
            memo_tab, columns=("title", "date", "tags"), show="headings", selectmode="browse"
        )
        for key, label, width in (
            ("title", "原始备忘", 450),
            ("date", "记录时间", 140),
            ("tags", "标签", 200),
        ):
            self.memos_tree.heading(key, text=label)
            self.memos_tree.column(key, width=width)
        self.memos_tree.pack(fill="both", expand=True)
        self.memos_tree.bind("<Double-Button-1>", self._memo_opened)
        ttk.Button(memo_tab, text="读取选中备忘", command=partial(self.guard, self.show_memo)).pack(
            anchor="w", pady=8
        )

    def _build_settings(self) -> None:
        self.settings_window = tk.Toplevel(self.root)
        self.settings_window.withdraw()
        self.settings_window.title("Experience Core 设置")
        self.settings_window.geometry("760x570")
        self.settings_window.configure(bg=self.theme.background)
        self.settings_window.protocol("WM_DELETE_WINDOW", self.close_settings)
        page = tk.Frame(self.settings_window, bg=self.theme.background)
        page.pack(fill="both", expand=True, padx=24, pady=20)
        self.pages["settings"] = page
        self._heading(page, "设置与记录", "配置一次，回到日程继续使用")
        box = tk.Frame(page, bg=self.theme.paper, padx=24, pady=24)
        box.pack(fill="x")
        tk.Label(
            box,
            text="DeepSeek 官方 API",
            bg=self.theme.paper,
            fg=self.theme.ink,
            font=("Microsoft YaHei UI", 13, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 16))
        tk.Label(box, text="API Key", bg=self.theme.paper, fg=self.theme.muted).grid(
            row=1, column=0, sticky="w", padx=(0, 20)
        )
        ttk.Entry(box, textvariable=self.api_key, show="●", width=45).grid(
            row=1, column=1, sticky="w", pady=6
        )
        tk.Label(box, text="模型", bg=self.theme.paper, fg=self.theme.muted).grid(
            row=2, column=0, sticky="w"
        )
        ttk.Entry(box, textvariable=self.model, width=30).grid(row=2, column=1, sticky="w", pady=6)
        tk.Label(
            box,
            text="Key 只保留在进程内。对话只发送当前输入、有限历史和相关事项摘要。",
            bg=self.theme.paper,
            fg=self.theme.muted,
            wraplength=750,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=14)
        ttk.Button(
            box,
            text="应用设置",
            style="Primary.TButton",
            command=partial(self.guard, self.apply_settings),
        ).grid(row=4, column=0, columnspan=2, sticky="w")
        tk.Label(
            page,
            text="提醒",
            bg=self.theme.background,
            fg=self.theme.ink,
            font=("Microsoft YaHei UI", 14, "bold"),
        ).pack(anchor="w", pady=(26, 8))
        tk.Label(
            page,
            text="默认提前 5 分钟；明确指定的提醒按该时刻触发。\n关闭日程小组件后，后台继续运行并提醒；退出后台或休眠错过的提醒不补发。",
            bg=self.theme.background,
            fg=self.theme.muted,
            justify="left",
        ).pack(anchor="w")
        actions = tk.Frame(page, bg=self.theme.background)
        actions.pack(fill="x", pady=22)
        ttk.Button(actions, text="查看运行记录", command=self.show_logs).pack(side="left")
        ttk.Button(actions, text="备份到文件夹", command=partial(self.guard, self.backup)).pack(
            side="left", padx=10
        )
        tk.Label(
            page,
            text="数据保存在本机 SQLite。技能只在你审核后发布，不会因为查看而执行。",
            bg=self.theme.background,
            fg=self.theme.muted,
            wraplength=900,
        ).pack(anchor="w")

    def open_settings(self, return_focus: tk.Misc | None = None) -> None:
        if self.settings_opener is not None:
            self.settings_opener(return_focus)
            return
        self._settings_return_focus = return_focus or self.root.focus_get()
        self.settings_window.deiconify()
        self.settings_window.lift()

    def close_settings(self) -> None:
        self.settings_window.withdraw()
        target = self._settings_return_focus
        if target is not None and target.winfo_exists() and target.winfo_viewable():
            target.focus_set()

    def apply_settings(self, close_window: bool = True) -> None:
        key, model = self.api_key.get().strip(), self.model.get().strip()
        interpreter = DeepSeekClient(key, model).converse if key else None
        self.backend.configure(interpreter, model=model)
        self.status.set(self.backend.status)
        self.ai_status.set("DeepSeek · 已配置" if self.backend.configured else "配置 AI 开始对话")
        if close_window:
            self.close_settings()

    def show_page(self, page: str) -> None:
        if page == "settings":
            self.open_settings()
            return
        self.current_page = page
        self.pages[page].tkraise()
        for key, button in self.nav_buttons.items():
            active = page == key or (page == "management" and key == "schedule")
            button.configure(
                bg=self.theme.soft if active else self.theme.nav,
                fg=self.theme.accent if active else self.theme.ink,
            )
        self.ai_status.set(
            "DeepSeek · 已配置" if self.api_key.get().strip() else "配置 AI 开始对话  →"
        )
        if page == "skills":
            self.guard(self.refresh_skills)
        elif page == "management":
            self.guard(self.refresh_memos)
        elif page == "schedule":
            self.render_calendar()

    def guard(self, action: Callable[[], None]) -> None:
        try:
            action()
        except ExperienceCoreError as exc:
            self.status.set(exc.message)
            messagebox.showerror("操作未完成", exc.message, parent=self.root)
        except Exception as exc:
            self.status.set("操作未完成：" + type(exc).__name__)
            messagebox.showerror(
                "操作未完成",
                "发生 " + type(exc).__name__ + "；已保存的输入仍在本地。",
                parent=self.root,
            )

    def _send_key(self, event: tk.Event[tk.Misc]) -> str | None:
        if int(event.state) & 1 or input_method_active(self.input_box):
            return None
        self.guard(self.submit)
        return "break"

    def submit(self) -> None:
        text = self.input_box.get("1.0", "end-1c")
        input_id = self.backend.submit(text, selected_entry_id=self.selected_entry_id)
        self._submitted_views[input_id] = (self.selected_day, self.selected_entry_id)
        self.input_box.delete("1.0", "end")
        self.refresh(force=True)
        self.chat_text.see("end")
        self.status.set(self.backend.status)

    def start_processing(self, input_id: str, selected: str | None = None) -> None:
        self.backend.enqueue(input_id, selected_entry_id=selected)
        self._submitted_views[input_id] = (self.selected_day, self.selected_entry_id)
        self.status.set(self.backend.status)
        if not self.backend.configured:
            self.open_settings(self.input_box)

    def retry(self, input_id: str) -> None:
        self.start_processing(input_id, self.selected_entry_id)

    def refresh(self, *, force: bool = False) -> None:
        entries, inbox = self.service.entries(), self.service.inbox()
        snapshot = (entries, inbox)
        if not force and snapshot == self._snapshot:
            return
        self._snapshot = snapshot
        self.entries = {e.entry_id: e for e in entries}
        for entry_id, (start, _popup) in tuple(self.popups.items()):
            entry = self.entries.get(entry_id)
            if entry is None or entry.state is not EntryState.OPEN or entry.planned_start != start:
                self.dismiss(entry_id)
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for entry in sorted(
            entries,
            key=lambda e: (e.state is not EntryState.OPEN, e.planned_start or "9999", e.created_at),
        ):
            draft = entry.draft
            minutes = (
                "未知"
                if draft.minutes is None
                else f"{draft.minutes} 分钟" + (" · 估计" if draft.estimated else "")
            )
            state = (
                "备忘记录"
                if draft.kind is EntryKind.MEMO
                else "时间事件"
                if draft.kind is EntryKind.EVENT
                else "到点提醒"
                if draft.kind is EntryKind.REMINDER
                else "备忘事件 · " + _STATE[entry.state.value]
            )
            if entry.state is not EntryState.OPEN:
                state = _STATE[entry.state.value]
            self.tree.insert(
                "",
                "end",
                iid=entry.entry_id,
                values=(
                    state,
                    display_time(entry.planned_start),
                    minutes,
                    draft.title,
                    _REMINDER[entry.reminder.value]
                    if entry.state is EntryState.OPEN and entry.planned_start
                    else "—",
                ),
            )
        if selected and selected[0] in self.entries:
            self.tree.selection_set(selected[0])
        self.conversation_view.render(inbox)
        self.render_calendar()

    def _retry_clicked(self, input_id: str, event: tk.Event[tk.Misc]) -> None:
        self.guard(partial(self.retry, input_id))

    def _calendar_resized(self, event: tk.Event[tk.Misc]) -> None:
        self.render_calendar()

    def _calendar_wheel(self, event: tk.Event[tk.Misc]) -> str:
        self.calendar.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def move_day(self, direction: int) -> None:
        self.selected_day += timedelta(days=direction * (7 if self.calendar_mode == "week" else 1))
        self.render_calendar()

    def today(self) -> None:
        self.selected_day = date.today()
        self.render_calendar()

    def set_calendar_mode(self, mode: str) -> None:
        self.calendar_mode = mode
        self.render_calendar()

    def render_calendar(self) -> None:
        canvas = self.calendar
        canvas.delete("all")
        width = max(canvas.winfo_width(), 420)
        days = 7 if self.calendar_mode == "week" else 1
        first = (
            self.selected_day - timedelta(days=self.selected_day.weekday())
            if days == 7
            else self.selected_day
        )
        self.date_label.set(
            first.strftime("%m 月 %d 日")
            + (" 起" if days == 7 else " · 周" + WEEKDAYS[first.weekday()])
        )
        left, top, hour_height = 55, 42, 64
        column = (width - left - 12) / days
        height = top + 24 * hour_height
        canvas.configure(scrollregion=(0, 0, width, height))
        for index in range(days):
            day = first + timedelta(days=index)
            x = left + index * column
            canvas.create_text(
                x + column / 2,
                20,
                text=f"周{WEEKDAYS[day.weekday()]}  {day.day}",
                fill=self.theme.accent if day == date.today() else self.theme.muted,
                font=("Microsoft YaHei UI", 10, "bold"),
            )
            if index:
                canvas.create_line(x, top, x, height, fill=self.theme.line)
        for hour in range(24):
            y = float(top + hour * hour_height)
            canvas.create_text(
                14,
                y + 2,
                text=f"{hour:02}:00",
                fill=self.theme.muted,
                anchor="nw",
                font=("Segoe UI", 9),
            )
            canvas.create_line(left, y, width - 10, y, fill=self.theme.line)
        pending = 0
        shown: list[ScheduleEntry] = []
        for entry in self.entries.values():
            if entry.state is not EntryState.OPEN or entry.draft.kind is EntryKind.MEMO:
                continue
            if entry.planned_start is None:
                pending += 1
                continue
            local = instant(entry.planned_start).astimezone()
            index = (local.date() - first).days
            if not 0 <= index < days:
                continue
            x = left + index * column + 6
            y = top + (local.hour + local.minute / 60) * hour_height + 2
            duration = entry.draft.minutes or 20
            block_height = max(38, min(duration / 60 * hour_height - 4, 220))
            tag = "event-" + entry.entry_id
            selected = entry.entry_id == self.selected_entry_id
            fill = self.theme.selected if selected else self.theme.soft
            canvas.create_rectangle(
                x,
                y,
                x + column - 12,
                y + block_height,
                fill=fill,
                outline=self.theme.accent if selected else "",
                tags=(tag,),
            )
            canvas.create_rectangle(
                x, y, x + 3, y + block_height, fill=self.theme.accent, outline="", tags=(tag,)
            )
            max_chars = max(3, int((column - 24) / 13))
            title = entry.draft.title
            if len(title) > max_chars:
                title = title[: max_chars - 1] + "…"
            canvas.create_text(
                x + 10,
                y + 7,
                text=title,
                fill=self.theme.ink,
                anchor="nw",
                font=("Microsoft YaHei UI", 10, "bold"),
                tags=(tag,),
            )
            note = local.strftime("%H:%M") + (
                " · 提醒" if entry.draft.kind is EntryKind.REMINDER else ""
            )
            canvas.create_text(
                x + 10,
                y + 24,
                text=note,
                fill=self.theme.accent,
                anchor="nw",
                font=("Segoe UI", 8),
                tags=(tag,),
            )
            canvas.tag_bind(tag, "<Button-1>", partial(self._calendar_selected, entry.entry_id))
            canvas.tag_bind(
                tag, "<Double-Button-1>", partial(self._calendar_opened, entry.entry_id)
            )
            shown.append(entry)
        current = datetime.now().astimezone()
        if first <= current.date() < first + timedelta(days=days):
            index = (current.date() - first).days
            y = top + (current.hour + current.minute / 60) * hour_height
            canvas.create_line(
                left + index * column,
                y,
                left + (index + 1) * column,
                y,
                fill=self.theme.now_line,
                width=1,
            )
        self.unplanned.set(
            f"未排期 {pending} 条 · 在对话中补充信息即可继续安排"
            if pending
            else "点击安排可继续讨论 · 双击查看详情"
        )
        if not shown and not self.entries:
            canvas.create_text(
                left + (width - left) / 2,
                top + 9 * hour_height,
                text="日程还是空的\n在右侧说一句，开始安排",
                fill=self.theme.muted,
                justify="center",
                font=("Microsoft YaHei UI", 13),
            )
        if not getattr(self, "_calendar_scrolled", False):
            self._calendar_scrolled = True
            canvas.yview_moveto(max(0, (datetime.now().hour - 1) / 24))

    def _calendar_selected(self, entry_id: str, event: tk.Event[tk.Misc]) -> None:
        self.selected_entry_id = entry_id
        self.selection_label.set("正在讨论：" + self.entries[entry_id].draft.title)
        self.render_calendar()
        self.input_box.focus_set()

    def _calendar_opened(self, entry_id: str, event: tk.Event[tk.Misc]) -> None:
        self.selected_entry_id = entry_id
        self.show_entry(entry_id)

    def selection_changed(self, event: tk.Event[tk.Misc]) -> None:
        selected = self.tree.selection()
        entry = self.entries.get(selected[0]) if selected else None
        if entry and entry.draft.kind is EntryKind.TASK and entry.state is EntryState.OPEN:
            self.complete_button.pack(side="left", padx=(0, 8))
        else:
            self.complete_button.pack_forget()
        if entry:
            self.selected_entry_id = entry.entry_id
            self.detail.set(
                entry.reason
                + " · 截止："
                + display_time(entry.draft.deadline)
                + " · 标签："
                + " / ".join(entry.draft.tags)
            )

    def act(self, action: str, entry_id: str | None = None) -> None:
        target = entry_id or self.selected_entry_id
        current = next((e for e in self.service.entries() if e.entry_id == target), None)
        if current is None:
            raise InvalidInputError("请先选中一个事项。")
        self.service.act(current.entry_id, current.revision, action, uuid4().hex)
        self.refresh(force=True)
        self.status.set("已更新事项与相关提醒。")

    def show_entry(self, entry_id: str) -> None:
        entry = self.entries[entry_id]
        popup = tk.Toplevel(self.root)
        popup.title("事项详情")
        popup.configure(bg=self.theme.paper)
        popup.geometry("500x330")
        tk.Label(
            popup,
            text=entry.draft.title,
            font=("Microsoft YaHei UI", 16, "bold"),
            bg=self.theme.paper,
            fg=self.theme.ink,
            wraplength=450,
        ).pack(anchor="w", padx=24, pady=24)
        text = (
            "安排："
            + display_time(entry.planned_start)
            + "\n"
            + entry.reason
            + "\n标签："
            + " / ".join(entry.draft.tags)
        )
        tk.Label(
            popup,
            text=text,
            bg=self.theme.paper,
            fg=self.theme.muted,
            justify="left",
            wraplength=450,
        ).pack(anchor="w", padx=24)
        row = ttk.Frame(popup)
        row.pack(pady=25)
        for title, action in (("完成", "done"), ("推迟 15 分钟", "postpone"), ("取消", "cancel")):
            if action == "done" and entry.draft.kind is not EntryKind.TASK:
                continue
            ttk.Button(
                row, text=title, command=partial(self.guard, partial(self.act, action, entry_id))
            ).pack(side="left", padx=5)
        ttk.Button(
            popup, text="查看原话", command=partial(self.guard, partial(self.show_source, entry_id))
        ).pack()

    def show_source(self, entry_id: str | None = None) -> None:
        target = entry_id or self.selected_entry_id
        if target not in self.entries:
            raise InvalidInputError("请先选择一个事项。")
        messagebox.showinfo(
            "原始备忘",
            self.service.read_input(self.entries[target].input_id).text,
            parent=self.root,
        )

    def open_manual(self) -> None:
        popup = tk.Toplevel(self.root)
        popup.title("手工补录")
        popup.geometry("520x390")
        title = tk.StringVar()
        kind = tk.StringVar(popup, "备忘事件")
        ttk.Label(popup, text="事项类型").pack(anchor="w", padx=20, pady=(12, 3))
        ttk.Combobox(
            popup, textvariable=kind, values=("备忘事件", "时间事件"), state="readonly", width=20
        ).pack(anchor="w", padx=20)
        for label, variable in (
            ("事项", title),
            ("预计分钟，留空为未知", self.minutes),
            ("开始时间，可空：YYYY-MM-DD HH:MM", self.fixed_start),
        ):
            ttk.Label(popup, text=label).pack(anchor="w", padx=20, pady=(12, 3))
            ttk.Entry(popup, textvariable=variable, width=52).pack(padx=20)

        def save() -> None:
            self.add_manual(
                title.get(), EntryKind.EVENT if kind.get() == "时间事件" else EntryKind.TASK
            )
            popup.destroy()

        ttk.Button(
            popup, text="保存", style="Primary.TButton", command=partial(self.guard, save)
        ).pack(pady=20)

    def add_manual(self, text: str, kind: EntryKind = EntryKind.TASK) -> None:
        raw = self.minutes.get().strip()
        if raw and not raw.isdigit():
            raise InvalidInputError("预计分钟应为整数。")
        start: str | None = None
        if self.fixed_start.get().strip():
            try:
                start = (
                    datetime.fromisoformat(self.fixed_start.get().strip())
                    .astimezone(UTC)
                    .isoformat()
                )
            except ValueError as exc:
                raise InvalidInputError("时间应为 YYYY-MM-DD HH:MM（本机时区）。") from exc
        draft = ScheduleDraft(text, kind=kind, minutes=int(raw) if raw else None, fixed_start=start)
        input_id = uuid4().hex
        self.service.submit(text, input_id)
        self.service.process(input_id, lambda _: Extraction((draft,), "manual"))
        self.refresh(force=True)

    def manual(self) -> None:
        self.add_manual(self.input_box.get("1.0", "end-1c"))
        self.input_box.delete("1.0", "end")

    def _skill_filter_changed(self, event: tk.Event[tk.Misc]) -> None:
        self.guard(self.refresh_skills)

    def refresh_skills(self) -> None:
        tag = self.skill_tag.get()
        rows = self.catalog.skills(
            self.skill_query.get().strip(), None if tag == "全部标签" else tag
        )
        self.skill_rows = {r.asset_id: r for r in rows}
        selected = self.skills_tree.selection()
        self.skills_tree.delete(*self.skills_tree.get_children())
        for row in rows:
            state = "正式" if row.published_state.value == "published" else "待审"
            self.skills_tree.insert(
                "",
                "end",
                iid=row.asset_id,
                values=(
                    row.title,
                    f"v{row.revision} · {state}",
                    "  ".join("#" + tag for tag in row.tags),
                ),
            )
        self.skill_tag_box.configure(values=("全部标签", *self.catalog.tags()))
        if selected and selected[0] in self.skill_rows:
            self.skills_tree.selection_set(selected[0])
        else:
            self.skill_title.set("没有匹配技能" if not rows else "选择一个技能")
            self.skill_info.set(
                "可修改关键词或清除筛选。" if not rows else "选择后查看确切修订；不会执行技能。"
            )
            self.skill_body.configure(state="normal")
            self.skill_body.delete("1.0", "end")
            self.skill_body.configure(state="disabled")

    def clear_skill_filter(self) -> None:
        self.skill_query.set("")
        self.skill_tag.set("全部标签")
        self.guard(self.refresh_skills)

    def _skill_selected(self, event: tk.Event[tk.Misc]) -> None:
        self.guard(self.load_skill)

    def selected_skill(self) -> SkillSummary:
        selected = self.skills_tree.selection()
        if not selected:
            raise InvalidInputError("请先选择一个技能。")
        return self.skill_rows[selected[0]]

    def load_skill(self) -> None:
        if not self.skills_tree.selection():
            return
        row = self.selected_skill()
        detail = self.catalog.read_skill(row.asset_id, row.revision)
        self.skill_title.set(detail.metadata.title)
        current = (
            "无正式版本" if row.current_revision is None else f"当前正式 v{row.current_revision}"
        )
        self.skill_info.set(
            f"正在查看 v{row.revision} · {current}\n" + "  ".join("#" + tag for tag in row.tags)
        )
        self.skill_body.configure(state="normal")
        self.skill_body.delete("1.0", "end")
        self.skill_body.insert("1.0", detail.revision.statement)
        self.skill_body.configure(state="disabled")

    def edit_skill(
        self, existing: bool, *, imported_title: str = "", imported_body: str = ""
    ) -> None:
        def open_editor() -> None:
            row = self.selected_skill() if existing else None
            detail = self.catalog.read_skill(row.asset_id, row.revision) if row else None
            popup = tk.Toplevel(self.root)
            popup.title("编辑技能草稿" if existing else "新增技能")
            popup.geometry("720x600")
            popup.configure(bg=self.theme.background)
            title = tk.StringVar(value=detail.metadata.title if detail else imported_title)
            tags = tk.StringVar(value="，".join(detail.metadata.tags) if detail else "")
            ttk.Label(popup, text="名称").pack(anchor="w", padx=20, pady=(18, 3))
            ttk.Entry(popup, textvariable=title).pack(fill="x", padx=20)
            ttk.Label(popup, text="标签（逗号分隔）").pack(anchor="w", padx=20, pady=(12, 3))
            ttk.Entry(popup, textvariable=tags).pack(fill="x", padx=20)
            ttk.Label(popup, text="方法正文").pack(anchor="w", padx=20, pady=(12, 3))
            body = tk.Text(
                popup, wrap="word", font=("Microsoft YaHei UI", 11), padx=12, pady=12, relief="flat"
            )
            body.pack(fill="both", expand=True, padx=20, pady=(0, 12))
            body.insert("1.0", detail.revision.statement if detail else imported_body)

            def save() -> None:
                tag_names = tuple(p.strip() for p in re.split("[,，]", tags.get()) if p.strip())
                self.catalog.save_skill(
                    title.get(),
                    body.get("1.0", "end-1c"),
                    tag_names,
                    asset_id=row.asset_id if row else None,
                    expected_revision=row.revision if row else None,
                )
                popup.destroy()
                self.refresh_skills()
                self.status.set("技能已保存为待审修订，正式版本没有被覆盖。")

            ttk.Button(
                popup, text="保存草稿", style="Primary.TButton", command=partial(self.guard, save)
            ).pack(anchor="e", padx=20, pady=(0, 18))

        self.guard(open_editor)

    def import_skill(self) -> None:
        chosen = filedialog.askopenfilename(
            parent=self.root, title="选择技能文本", filetypes=[("文本 / Markdown", "*.md *.txt")]
        )
        if not chosen:
            return
        path = Path(chosen)
        if path.stat().st_size > 400000:
            raise InvalidInputError("首版单个技能导入上限为 400 KB。")
        self.edit_skill(
            False, imported_title=path.stem, imported_body=path.read_text(encoding="utf-8-sig")
        )

    def publish_skill(self) -> None:
        row = self.selected_skill()
        if not messagebox.askyesno(
            "审核发布", f"将“{row.title}”的 v{row.revision} 内容发布为正式修订？", parent=self.root
        ):
            return
        reviewer = WriteContext(
            self.service.context.subject_id,
            frozenset({Capability.READ, Capability.WRITE, Capability.REVIEW}),
            "desktop-review-" + uuid4().hex,
        )
        self.catalog.publish_skill(
            row.asset_id, row.revision, review_context=reviewer, request_id=uuid4().hex
        )
        self.refresh_skills()
        self.status.set("已发布，旧修订仍可追溯。")

    def refresh_memos(self) -> None:
        tag = self.memo_tag.get()
        rows = self.catalog.memos(self.memo_query.get().strip(), None if tag == "全部标签" else tag)
        self.memo_rows = {f"{r.source_id}:{r.version}": r for r in rows}
        self.memos_tree.delete(*self.memos_tree.get_children())
        for key, row in self.memo_rows.items():
            self.memos_tree.insert(
                "",
                "end",
                iid=key,
                values=(
                    row.title,
                    display_time(row.recorded_at),
                    "  ".join("#" + tag for tag in row.tags),
                ),
            )
        self.memo_tag_box.configure(values=("全部标签", *self.catalog.tags()))

    def _memo_opened(self, event: tk.Event[tk.Misc]) -> None:
        self.guard(self.show_memo)

    def show_memo(self) -> None:
        selected = self.memos_tree.selection()
        if not selected:
            raise InvalidInputError("请先选择一条备忘。")
        row = self.memo_rows[selected[0]]
        text = self.catalog.read_memo(row.source_id, row.version)
        popup = tk.Toplevel(self.root)
        popup.title(row.title[:40])
        popup.geometry("680x480")
        view = tk.Text(popup, wrap="word", font=("Microsoft YaHei UI", 11), padx=18, pady=18)
        view.pack(fill="both", expand=True)
        view.insert("1.0", text)
        view.configure(state="disabled")

    def show_logs(self) -> None:
        popup = tk.Toplevel(self.root)
        popup.title("运行记录")
        popup.geometry("900x520")
        view = tk.Text(popup, wrap="word", font=("Consolas", 10), padx=12, pady=12)
        view.pack(fill="both", expand=True)
        view.insert("1.0", "\n".join(self.service.logs()))
        view.configure(state="disabled")

    def backup(self) -> None:
        selected = filedialog.askdirectory(title="选择备份父文件夹", parent=self.root)
        if selected:
            target = Path(selected) / (
                "experience-core-" + datetime.now().strftime("%Y%m%d-%H%M%S")
            )
            BackupService(self.service.storage).create_backup(target)
            self.status.set("备份已保存：" + str(target))

    def notify(self, entry: ScheduleEntry) -> None:
        popup = tk.Toplevel(self.root)
        popup.title("日程提醒")
        popup.attributes("-topmost", True)
        popup.geometry("470x220")
        popup.configure(bg=self.theme.paper)
        tk.Label(
            popup,
            text=entry.draft.title,
            font=("Microsoft YaHei UI", 16, "bold"),
            bg=self.theme.paper,
            fg=self.theme.ink,
            wraplength=420,
        ).pack(padx=24, pady=24)
        label = "提醒时间：" if entry.draft.kind is EntryKind.REMINDER else "计划开始："
        tk.Label(
            popup,
            text=label + display_time(entry.planned_start),
            bg=self.theme.paper,
            fg=self.theme.muted,
        ).pack()
        actions = ttk.Frame(popup)
        actions.pack(pady=22)
        for title, action in (("完成", "done"), ("稍后 15 分钟", "snooze")):
            if action == "done" and entry.draft.kind is not EntryKind.TASK:
                continue
            ttk.Button(
                actions,
                text=title,
                command=partial(self.guard, partial(self.act, action, entry.entry_id)),
            ).pack(side="left", padx=5)
        ttk.Button(actions, text="知道了", command=partial(self.dismiss, entry.entry_id)).pack(
            side="left", padx=5
        )
        self.popups[entry.entry_id] = (entry.planned_start, popup)
        popup.protocol("WM_DELETE_WINDOW", partial(self.dismiss, entry.entry_id))
        self.root.bell()
        popup.update_idletasks()

    def dismiss(self, entry_id: str) -> None:
        existing = self.popups.pop(entry_id, None)
        if existing is not None and existing[1].winfo_exists():
            existing[1].destroy()

    def apply_backend_update(self, update: BackendUpdate | None) -> None:
        self.status.set(self.backend.status)
        if update is not None and update.succeeded:
            original_view = self._submitted_views.pop(update.input_id, None)
            if original_view == (self.selected_day, self.selected_entry_id):
                created = [
                    e
                    for e in self.service.entries()
                    if e.input_id == update.input_id and e.planned_start
                ]
                if created:
                    target = created[-1]
                    self.selected_day = instant(target.planned_start or "").astimezone().date()
                    self.selected_entry_id = target.entry_id
                    self.selection_label.set("正在讨论：" + target.draft.title)
        self.refresh()

    def tick(self) -> None:
        if self.closed:
            return
        update = self.backend.poll(self.notify)
        self.apply_backend_update(update)
        self.timer = self.root.after(1000, self.tick)

    def close(self) -> None:
        if self.hosted:
            self.root.withdraw()
            return
        self.dispose()

    def dispose(self) -> None:
        self.closed = True
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        if self._owns_backend:
            self.backend.stop()
        self.api_key.set("")
        # 清空尚未执行的主题/布局事件，再销毁其控件，避免悬空 Tcl 回调。
        self.root.update_idletasks()
        self.root.destroy()


def run_desktop(data_dir: Path) -> None:
    from experience_core.desktop_host import DesktopHost

    storage = StorageService(StoragePaths(data_dir=data_dir))
    storage.initialize()
    context = WriteContext(
        "local-user", frozenset({Capability.READ, Capability.WRITE}), "desktop-" + uuid4().hex
    )
    service = ScheduleService(storage, context)
    service.recover()
    root = tk.Tk()
    DesktopHost(root, service)
    root.mainloop()
