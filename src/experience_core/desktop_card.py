"""无系统标题栏的卡纸窗口；只负责外观、拖动和尺寸，不管理后台。"""

from __future__ import annotations

import os
import tkinter as tk
from collections.abc import Callable

from experience_core.desktop_theme import DesktopPalette, apply_widget_palette
from experience_core.desktop_windows import register_frontend_window, screen_work_area

_TRANSPARENT = "#010203"


class CardWindow:
    def __init__(
        self,
        root: tk.Toplevel,
        palette: DesktopPalette,
        title: str,
        close: Callable[[], None],
        *,
        menu: Callable[[tk.Widget], None] | None = None,
        task_window: bool = True,
    ) -> None:
        self.root, self.palette = root, palette
        self._task_window = task_window
        self._drag: tuple[int, int, int, int] | None = None
        self._resize: tuple[int, int, int, int] | None = None
        root.overrideredirect(True)
        root.configure(borderwidth=0, highlightthickness=0, bg=_TRANSPARENT)
        root.protocol("WM_DELETE_WINDOW", close)
        if os.name == "nt":
            root.wm_attributes("-transparentcolor", _TRANSPARENT)
        self.canvas = tk.Canvas(root, bg=_TRANSPARENT, highlightthickness=0, borderwidth=0)
        self.canvas.pack(fill="both", expand=True)
        self.body = tk.Frame(self.canvas, bg=palette.paper)
        self.body.grid_columnconfigure(0, weight=1)
        self.body.grid_rowconfigure(1, weight=1)
        self._body_item = self.canvas.create_window(22, 20, window=self.body, anchor="nw")
        self.header = tk.Frame(self.body, bg=palette.paper)
        self.header.grid(row=0, column=0, sticky="ew", pady=(0, 16))
        self.title = tk.StringVar(root, title)
        self.title_label = tk.Label(
            self.header,
            textvariable=self.title,
            bg=palette.paper,
            fg=palette.ink,
            font=("Microsoft YaHei UI", 14, "bold"),
            anchor="w",
        )
        self.title_label.pack(side="left", fill="x", expand=True)
        self.close_button = tk.Button(
            self.header,
            text="×",
            command=close,
            bg=palette.paper,
            fg=palette.muted,
            activebackground=palette.soft,
            activeforeground=palette.ink,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=("Segoe UI", 14),
            takefocus=True,
            width=2,
        )
        self.close_button.pack(side="right")
        if menu is not None:
            self.menu_button = tk.Button(
                self.header,
                text="⋯",
                bg=palette.paper,
                fg=palette.muted,
                activebackground=palette.soft,
                activeforeground=palette.ink,
                relief="flat",
                borderwidth=0,
                highlightthickness=0,
                font=("Segoe UI", 14),
                takefocus=True,
                width=2,
            )
            self.menu_button.configure(command=lambda: menu(self.menu_button))
            self.menu_button.pack(side="right")
        self.content = tk.Frame(self.body, bg=palette.paper)
        self.content.grid(row=1, column=0, sticky="nsew")
        self.grip = tk.Label(
            root,
            text="◢",
            bg=palette.paper,
            fg=palette.line,
            cursor="size_nw_se",
            font=("Segoe UI", 8),
        )
        self.grip.place(relx=1, rely=1, x=-14, y=-14, anchor="se")
        self.canvas.bind("<Configure>", self._resized)
        root.bind("<Map>", self._mapped, add=True)
        root.bind("<ButtonPress-1>", self._press, add=True)
        root.bind("<B1-Motion>", self._motion, add=True)
        root.bind("<ButtonRelease-1>", self._release, add=True)
        self.draw()

    def _rounded(self, x: int, y: int, width: int, height: int, color: str) -> None:
        radius = 15
        points = (
            x + radius,
            y,
            x + width - radius,
            y,
            x + width,
            y,
            x + width,
            y + radius,
            x + width,
            y + height - radius,
            x + width,
            y + height,
            x + width - radius,
            y + height,
            x + radius,
            y + height,
            x,
            y + height,
            x,
            y + height - radius,
            x,
            y + radius,
            x,
            y,
        )
        self.canvas.create_polygon(
            points, smooth=True, splinesteps=24, fill=color, outline="", tags="paper"
        )

    def draw(self) -> None:
        width, height = max(self.root.winfo_width(), 100), max(self.root.winfo_height(), 100)
        self.canvas.delete("paper")
        self._rounded(0, 0, width, height, self.palette.paper)
        self.canvas.tag_lower("paper")
        self.canvas.itemconfigure(
            self._body_item, width=max(50, width - 47), height=max(40, height - 47)
        )

    def apply_palette(self, palette: DesktopPalette) -> None:
        previous, self.palette = self.palette, palette
        apply_widget_palette(self.root, previous, palette)
        self.draw()

    def _resized(self, event: tk.Event[tk.Misc]) -> None:
        self.draw()

    def _mapped(self, event: tk.Event[tk.Misc]) -> None:
        if event.widget is self.root and self._task_window:
            register_frontend_window(self.root)

    def _press(self, event: tk.Event[tk.Misc]) -> None:
        if event.widget is self.grip:
            self._resize = (
                event.x_root,
                event.y_root,
                self.root.winfo_width(),
                self.root.winfo_height(),
            )
        elif event.widget in (self.header, self.title_label, self.canvas):
            self._drag = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())

    def _motion(self, event: tk.Event[tk.Misc]) -> None:
        if self._resize is not None:
            x, y, width, height = self._resize
            min_width, min_height = self.root.minsize()
            self.root.geometry(
                f"{max(min_width, width + event.x_root - x)}x{max(min_height, height + event.y_root - y)}"
            )
        elif self._drag is not None:
            x, y, left, top = self._drag
            self._move(left + event.x_root - x, top + event.y_root - y, event)

    def _move(
        self, left: int, top: int, event: tk.Event[tk.Misc], *, contain: bool = False
    ) -> None:
        area = screen_work_area(self.root, event.x_root, event.y_root)
        right = max(area.left, area.right - self.root.winfo_width())
        bottom = max(area.top, area.bottom - self.root.winfo_height())
        if abs(left - area.left) <= 12:
            left = area.left
        elif abs(left - right) <= 12:
            left = right
        if abs(top - area.top) <= 12:
            top = area.top
        elif abs(top - bottom) <= 12:
            top = bottom
        if contain:
            left, top = max(area.left, min(left, right)), max(area.top, min(top, bottom))
        # Tk 的 -8 表示距右侧 8；+-8 才是左侧绝对坐标 -8（含左侧副屏）。
        self.root.geometry(f"+{left}+{top}")

    def _release(self, event: tk.Event[tk.Misc]) -> None:
        if self._drag is not None:
            self._move(self.root.winfo_x(), self.root.winfo_y(), event, contain=True)
        self._drag = self._resize = None
