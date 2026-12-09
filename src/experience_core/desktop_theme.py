"""桌面应用的日间 / 夜间配色，不改变系统主题或业务数据。"""

import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk


@dataclass(frozen=True)
class DesktopPalette:
    background: str
    paper: str
    nav: str
    ink: str
    muted: str
    line: str
    accent: str
    soft: str
    selected: str
    active: str
    now_line: str
    button_text: str
    # 需要注意的问题（当前是日程时间重叠）。与 ink/muted 分开成一个角色：冲突是
    # 需要用户处理的状态，用正文色显示会和普通说明混在一起看不见（评审 P2）。
    warning: str


LIGHT = DesktopPalette(
    background="#EFEDE9",
    paper="#FDFCFB",
    nav="#F3F1EE",
    ink="#242322",
    muted="#77736E",
    line="#DFDCD7",
    accent="#484541",
    soft="#F0EEE9",
    selected="#E7E3DC",
    active="#625D56",
    now_line="#787168",
    button_text="#FFFFFF",
    warning="#A33A28",
)
DARK = DesktopPalette(
    background="#0E0E0E",
    paper="#181818",
    nav="#121212",
    ink="#E6E6E6",
    muted="#999999",
    line="#303030",
    accent="#C8C8C8",
    soft="#222222",
    selected="#363636",
    active="#484848",
    now_line="#B0B0B0",
    button_text="#F0F0F0",
    warning="#E2907C",
)


def configure_styles(root: tk.Misc, theme: DesktopPalette) -> None:
    """所有 ttk 控件共享当前配色；只改变本应用，不修改系统主题。"""
    style = ttk.Style(root)
    if style.theme_use() != "clam":
        style.theme_use("clam")
    style.configure(
        ".", font=("Microsoft YaHei UI", 10), background=theme.paper, foreground=theme.ink
    )
    style.configure("TFrame", background=theme.paper)
    style.configure("TLabel", background=theme.paper, foreground=theme.ink)
    style.configure(
        "TButton",
        padding=(12, 7),
        background=theme.paper,
        foreground=theme.ink,
        borderwidth=0,
        relief="flat",
        lightcolor=theme.paper,
        darkcolor=theme.paper,
        bordercolor=theme.paper,
        focuscolor=theme.line,
    )
    style.map(
        "TButton",
        background=[("disabled", theme.paper), ("pressed", theme.selected), ("active", theme.soft)],
        foreground=[("disabled", theme.muted)],
        lightcolor=[("active", theme.soft)],
        darkcolor=[("active", theme.soft)],
        bordercolor=[("active", theme.soft)],
    )
    style.configure(
        "Primary.TButton",
        background=theme.selected if theme is DARK else theme.accent,
        foreground=theme.button_text,
    )
    style.map(
        "Primary.TButton",
        background=[("active", theme.active)],
        foreground=[("active", theme.button_text), ("disabled", theme.muted)],
    )
    style.configure(
        "TEntry",
        padding=6,
        fieldbackground=theme.paper,
        foreground=theme.ink,
        insertcolor=theme.accent,
        bordercolor=theme.line,
        lightcolor=theme.line,
        darkcolor=theme.line,
    )
    style.configure(
        "TCombobox",
        padding=5,
        fieldbackground=theme.paper,
        background=theme.paper,
        foreground=theme.ink,
        arrowcolor=theme.muted,
        bordercolor=theme.line,
        lightcolor=theme.line,
        darkcolor=theme.line,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", theme.paper)],
        foreground=[("readonly", theme.ink)],
        selectbackground=[("readonly", theme.soft)],
        selectforeground=[("readonly", theme.ink)],
    )
    style.configure(
        "Treeview",
        rowheight=38,
        borderwidth=0,
        background=theme.paper,
        fieldbackground=theme.paper,
        foreground=theme.ink,
    )
    style.configure(
        "Treeview.Heading",
        padding=9,
        background=theme.background,
        foreground=theme.muted,
        relief="flat",
    )
    style.map(
        "Treeview",
        background=[("selected", theme.selected)],
        foreground=[("selected", theme.ink)],
    )
    style.map("Treeview.Heading", background=[("active", theme.soft)])
    style.configure(
        "TCheckbutton",
        background=theme.paper,
        foreground=theme.ink,
        indicatorbackground=theme.soft,
        indicatorforeground=theme.ink,
    )
    style.map(
        "TCheckbutton",
        background=[("active", theme.paper)],
        foreground=[("disabled", theme.muted)],
        indicatorbackground=[("selected", theme.selected), ("active", theme.line)],
    )
    style.configure(
        "TNotebook",
        background=theme.background,
        borderwidth=0,
        bordercolor=theme.paper,
        lightcolor=theme.paper,
        darkcolor=theme.paper,
    )
    style.configure(
        "TSeparator", background=theme.line, lightcolor=theme.line, darkcolor=theme.line
    )
    style.configure(
        "TNotebook.Tab",
        background=theme.background,
        foreground=theme.muted,
        padding=(14, 8),
        bordercolor=theme.paper,
        lightcolor=theme.paper,
        darkcolor=theme.paper,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", theme.paper), ("active", theme.soft)],
        foreground=[("selected", theme.ink)],
    )
    for name in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(
            name,
            background=theme.line,
            troughcolor=theme.background,
            arrowcolor=theme.muted,
            bordercolor=theme.background,
            lightcolor=theme.line,
            darkcolor=theme.line,
            borderwidth=0,
            arrowsize=11,
        )
        style.map(
            name,
            background=[
                ("disabled", theme.background),
                ("pressed", theme.active),
                ("active", theme.selected),
            ],
            lightcolor=[("disabled", theme.background), ("active", theme.selected)],
            darkcolor=[("disabled", theme.background), ("active", theme.selected)],
            arrowcolor=[("disabled", theme.background)],
        )
    # 新建的 Tk 弹窗、文本框及下拉列表也继承配色。
    for pattern, color in (
        ("*Background", theme.paper),
        ("*Foreground", theme.ink),
        ("*insertBackground", theme.accent),
        ("*selectBackground", theme.selected),
        ("*selectForeground", theme.ink),
        ("*highlightBackground", theme.line),
        ("*highlightColor", theme.muted),
        ("*TCombobox*Listbox.background", theme.paper),
        ("*TCombobox*Listbox.foreground", theme.ink),
        ("*TCombobox*Listbox.selectBackground", theme.selected),
        ("*TCombobox*Listbox.selectForeground", theme.ink),
    ):
        root.option_add(pattern, color)
    root.option_add("*Text.relief", "flat")
    root.option_add("*Text.borderWidth", 0)
    root.option_add("*Text.highlightThickness", 0)


def apply_widget_palette(widget: tk.Misc, old: DesktopPalette, new: DesktopPalette) -> None:
    # 主按钮文字单独由 ttk 样式处理；浅色文字白色与纸面白色不可混为一个角色。
    before = (
        old.background,
        old.paper,
        old.nav,
        old.ink,
        old.muted,
        old.line,
        old.accent,
        old.soft,
        old.selected,
        old.active,
        old.now_line,
        old.warning,
    )
    after = (
        new.background,
        new.paper,
        new.nav,
        new.ink,
        new.muted,
        new.line,
        new.accent,
        new.soft,
        new.selected,
        new.active,
        new.now_line,
        new.warning,
    )
    colors = dict(zip((color.lower() for color in before), after, strict=True))
    options = widget.keys()
    text_background = str(widget.cget("background")).lower() if isinstance(widget, tk.Text) else ""
    for option in (
        "background",
        "foreground",
        "activebackground",
        "activeforeground",
        "highlightbackground",
        "highlightcolor",
        "insertbackground",
        "selectbackground",
        "selectforeground",
        "inactiveselectbackground",
    ):
        if option in options:
            color = colors.get(str(widget.cget(option)).lower())
            if color is not None:
                widget.configure(**{option: color})
    if isinstance(widget, tk.Text):
        widget.configure(
            background=colors.get(text_background, new.paper),
            foreground=new.ink,
            insertbackground=new.accent,
            selectbackground=new.selected,
            selectforeground=new.ink,
            highlightbackground=new.line,
            highlightcolor=new.accent,
        )
        if "inactiveselectbackground" in options:
            widget.configure(inactiveselectbackground=new.selected)
    elif isinstance(widget, tk.Button):
        widget.configure(activeforeground=new.ink, disabledforeground=new.muted)
    for child in widget.winfo_children():
        apply_widget_palette(child, old, new)
