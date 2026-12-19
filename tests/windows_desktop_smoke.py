"""用安装包内的 Python 在交互式 Windows 桌面独立运行，不参与常规测试发现。"""

from __future__ import annotations

import os
import sys
import tkinter as tk
from pathlib import Path
from tempfile import TemporaryDirectory

import experience_core
from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.desktop_host import DesktopHost
from experience_core.domain.writes import Capability, WriteContext


def check_desktop(data_dir: Path) -> None:
    """在空库中操作真实卡片和托盘绑定，退出后重新打开数据库核对输入。"""
    os.environ.pop("DEEPSEEK_API_KEY", None)
    os.environ.pop("DEEPSEEK_MODEL", None)
    paths = StoragePaths(data_dir)
    storage = StorageService(paths)
    storage.initialize()
    context = WriteContext("local-user", frozenset({Capability.READ, Capability.WRITE}), "smoke")
    service = ScheduleService(storage, context)
    service.recover()
    root = tk.Tk()
    host = DesktopHost(root, service)
    message = "离线安装测试，明天整理合成笔记。"
    try:
        root.update()
        tray = host.tray
        if tray is None or not tray.available:
            raise RuntimeError("Windows 托盘图标创建失败")
        if root.winfo_viewable() or host.backend.configured:
            raise RuntimeError("后台宿主应隐藏且未配置模型")
        agenda, dialogue = host.agenda, host.conversation
        if not (agenda.root.winfo_viewable() and dialogue.root.winfo_viewable()):
            raise RuntimeError("启动后双卡未同时显示")
        dialogue.input_box.insert("1.0", message)
        dialogue.send_button.invoke()
        agenda.chrome.close_button.invoke()
        root.update()
        if agenda.root.winfo_viewable() or not dialogue.root.winfo_viewable():
            raise RuntimeError("关闭日程卡时未保持对话卡可见")
        dialogue.chrome.close_button.invoke()
        root.update()
        if dialogue.root.winfo_viewable() or host.backend.stopped or not tray.available:
            raise RuntimeError("隐藏双卡后应保留后台和托盘")
        actions = dict(tray.actions)
        actions["打开日程卡"]()
        actions["打开输入与对话卡"]()
        root.update()
        if not (agenda.root.winfo_viewable() and dialogue.root.winfo_viewable()):
            raise RuntimeError("托盘绑定未能重新显示双卡")
    finally:
        host.shutdown()
    if not host.backend.stopped or tray.available:
        raise RuntimeError("退出后未正常停止后台或移除托盘")
    reopened = ScheduleService(StorageService(paths), context)
    inbox = reopened.inbox()
    if len(inbox) != 1 or inbox[0].text != message or inbox[0].status != "pending":
        raise RuntimeError("重新打开数据库后未找到完整的离线输入")
    logs = reopened.logs()
    if not any("desktop_stopped" in event for event in logs):
        raise RuntimeError("缺少正常退出记录")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("用法：windows_desktop_smoke.py <临时工作目录>")
    if not Path(experience_core.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("未从安装包中的 Python 环境加载 Experience Core")
    base = Path(sys.argv[1]).resolve()
    base.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=base, prefix="桌面冒烟 ") as temp:
        check_desktop(Path(temp))
    print("通过：双卡显示、托盘注册、隐藏与恢复、正常退出、离线输入持久化")


if __name__ == "__main__":
    main()
