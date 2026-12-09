"""通过真实 Tk 拖动入口锁定负坐标跳到屏幕右侧的回归。"""

from __future__ import annotations

import tkinter as tk
import unittest
from unittest import mock

from experience_core.desktop_card import CardWindow
from experience_core.desktop_theme import LIGHT
from experience_core.desktop_widget import card_menu
from experience_core.desktop_windows import ScreenWorkArea


class CardGeometryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        self.window = tk.Toplevel(self.root)
        self.window.geometry("320x260+100+100")
        self.card = CardWindow(self.window, LIGHT, "合成拖动回归", self.window.withdraw)
        self.root.update_idletasks()

    def tearDown(self) -> None:
        self.root.update_idletasks()
        self.root.destroy()

    def drag_to(self, x: int, y: int) -> None:
        event: tk.Event[tk.Misc] = tk.Event()
        event.widget = self.card.title_label
        event.x_root = self.window.winfo_x() + 10
        event.y_root = self.window.winfo_y() + 10
        self.card._press(event)
        event.x_root, event.y_root = x + 10, y + 10
        self.card._motion(event)
        self.root.update_idletasks()

    def test_drag_across_left_edge_does_not_jump_to_right(self) -> None:
        self.drag_to(-8, 100)
        self.assertLessEqual(self.window.winfo_x(), 10)
        self.assertEqual(self.window.winfo_y(), 100)

    def test_window_has_one_paper_surface_without_shadow_layers(self) -> None:
        self.assertEqual(len(self.card.canvas.find_withtag("paper")), 1)

    def test_drag_snaps_to_each_work_area_edge(self) -> None:
        area = ScreenWorkArea(0, 0, 1200, 760)
        with mock.patch("experience_core.desktop_card.screen_work_area", return_value=area):
            for x, y, expected in (
                (6, 100, (0, 100)),
                (100, 7, (100, 0)),
                (873, 100, (880, 100)),
                (100, 491, (100, 500)),
                (70, 90, (70, 90)),
            ):
                with self.subTest(x=x, y=y):
                    self.drag_to(x, y)
                    self.assertEqual((self.window.winfo_x(), self.window.winfo_y()), expected)

    def test_negative_monitor_coordinates_and_release_stay_on_same_monitor(self) -> None:
        area = ScreenWorkArea(-1600, -200, 0, 700)
        with mock.patch("experience_core.desktop_card.screen_work_area", return_value=area):
            self.drag_to(-1593, -194)
            self.assertEqual((self.window.winfo_x(), self.window.winfo_y()), (-1600, -200))
            self.drag_to(-1640, -240)
            event: tk.Event[tk.Misc] = tk.Event()
            event.x_root, event.y_root = -1590, -190
            self.card._release(event)
            self.root.update_idletasks()
            self.assertEqual((self.window.winfo_x(), self.window.winfo_y()), (-1600, -200))

    def test_card_menu_stays_reachable_inside_work_area(self) -> None:
        """卡片菜单必须落在可用区域内，负坐标副屏上也不能跑到看不见的地方。

        吸附后卡片的左上角会贴着工作区边界，此时菜单若仍按屏幕原点约束，就会
        被摆到副屏之外而点不到——这正是「菜单仍需可达」要防的情况。
        """
        area = ScreenWorkArea(-1600, -200, 0, 700)
        with mock.patch("experience_core.desktop_widget.screen_work_area", return_value=area):
            self.window.geometry("-1600-200")
            self.root.update_idletasks()
            popup = card_menu(
                self.window,
                self.card.title_label,
                LIGHT,
                (("本卡设置", lambda: None),),
            )
            try:
                self.root.update_idletasks()
                self.assertGreaterEqual(popup.winfo_x(), area.left)
                self.assertGreaterEqual(popup.winfo_y(), area.top)
                self.assertLessEqual(popup.winfo_x() + popup.winfo_width(), area.right)
                self.assertLessEqual(popup.winfo_y() + popup.winfo_height(), area.bottom)
            finally:
                if popup.winfo_exists():
                    popup.grab_release()
                    popup.destroy()


if __name__ == "__main__":
    unittest.main()
