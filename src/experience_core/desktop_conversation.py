"""连续对话的展示：保留阅读锚点，给失败项提供本地恢复入口。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from functools import partial

from experience_core.adapters.sqlite.schedule import InboxItem
from experience_core.desktop_theme import DesktopPalette
from experience_core.domain.schedule import instant


class ConversationView:
    def __init__(
        self,
        text: tk.Text,
        palette: DesktopPalette,
        retry: Callable[[str], None],
    ) -> None:
        self.text, self.palette, self.retry = text, palette, retry
        self._snapshot: tuple[InboxItem, ...] | None = None
        self._bindings: dict[str, str] = {}
        self._message_tags: set[str] = set()
        self.apply_palette(palette)

    def apply_palette(self, palette: DesktopPalette) -> None:
        self.palette = palette
        self.text.tag_configure(
            "user", foreground=palette.accent, spacing1=9, font=("Microsoft YaHei UI", 9, "bold")
        )
        self.text.tag_configure(
            "assistant",
            foreground=palette.muted,
            spacing1=8,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.text.tag_configure("body", spacing1=3, spacing3=10)
        for tag in self._bindings:
            self.text.tag_configure(tag, foreground=palette.accent)

    def _retry_clicked(self, input_id: str, event: tk.Event[tk.Misc]) -> None:
        self.retry(input_id)

    def render(self, items: tuple[InboxItem, ...]) -> bool:
        """返回是否有新消息留在用户当前阅读位置下方。"""
        if items == self._snapshot:
            return False
        first, last = self.text.yview()
        follow = self._snapshot is None or last >= 0.98
        top = self.text.index("@0,0")
        anchor = next((tag for tag in self.text.tag_names(top) if tag in self._message_tags), None)
        offset = 0
        if anchor is not None:
            count = self.text.count(anchor + ".first", top, "chars")
            offset = count[0] if count else 0
        for tag, binding in self._bindings.items():
            self.text.tag_unbind(tag, "<Button-1>", binding)
        self._bindings.clear()
        for tag in self._message_tags:
            self.text.tag_delete(tag)
        self._message_tags.clear()
        self._snapshot = items
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        if not items:
            self.text.insert(
                "end",
                "可以说：“明天下午三点开会，半小时。”\n也可以接着说：“改到后天同一时间。”",
                "body",
            )
        for item in reversed(items):
            start = self.text.index("end-1c")
            time_label = instant(item.created_at).astimezone().strftime("%m-%d %H:%M")
            self.text.insert("end", "你 · " + time_label + "\n", "user")
            self.text.insert(
                "end",
                ("疑似凭据，仅本地保留。" if item.status == "restricted" else item.text) + "\n",
                "body",
            )
            if item.reply:
                self.text.insert("end", "助手\n", "assistant")
                self.text.insert("end", item.reply + "\n", "body")
            elif item.status == "running":
                self.text.insert("end", "正在处理…\n", "assistant")
            elif item.status in {"pending", "failed"}:
                tag = "retry-" + item.input_id
                label = "处理这条输入" if item.status == "pending" else "重试这条输入"
                self.text.insert(
                    "end",
                    ("已保存 · " if item.status == "pending" else "本次未完成 · "),
                    "assistant",
                )
                self.text.insert("end", label + "\n", tag)
                self.text.tag_configure(tag, foreground=self.palette.accent, underline=True)
                self._bindings[tag] = self.text.tag_bind(
                    tag, "<Button-1>", partial(self._retry_clicked, item.input_id)
                )
            message_tag = "message-" + item.input_id
            self.text.tag_add(message_tag, start, "end-1c")
            self._message_tags.add(message_tag)
        self.text.configure(state="disabled")
        if follow:
            self.text.see("end")
        elif anchor in self._message_tags:
            self.text.yview(f"{anchor}.first + {offset} chars")
        else:
            self.text.yview_moveto(first)
        return not follow
