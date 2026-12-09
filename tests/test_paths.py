"""跨层路径比较辅助的单元测试。

这些函数同时被原文存储（包含校验、定位推导）与备份恢复（独立位置校验）使用，
且专门用来规避 Windows 上 ``resolve()`` 间歇返回扩展长度形式 ``\\\\?\\C:\\...``
导致的误判，因此单独锁定其行为。

UNC 的词法比较使用合成解析结果，不连接占位网络共享；真实目录别名由磁盘测试覆盖。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from experience_core.paths import comparable_path, paths_overlap, paths_within


class ComparablePathTest(unittest.TestCase):
    def test_plain_path_is_unchanged_in_normcase(self) -> None:
        self.assertEqual(
            comparable_path(Path("C:/Temp/data")), comparable_path(Path("C:/Temp/data"))
        )

    def test_extended_prefix_is_stripped(self) -> None:
        plain = Path("C:/Temp/data")
        extended = Path("\\\\?\\C:\\Temp\\data")
        self.assertEqual(comparable_path(plain), comparable_path(extended))

    def test_extended_unc_prefix_is_normalised(self) -> None:
        unc = Path("\\\\?\\UNC\\server\\share\\x")
        plain = Path("\\\\server\\share\\x")
        # 这里检验解析结果的前缀归一化，不依赖名为 server 的真实网络主机。
        with mock.patch("experience_core.paths.os.path.realpath", side_effect=lambda value: value):
            self.assertEqual(comparable_path(unc), comparable_path(plain))

    def test_separators_are_normalised(self) -> None:
        self.assertEqual(
            comparable_path(Path("C:/Temp/a/b")), comparable_path(Path("C:\\Temp\\a\\b"))
        )

    def test_case_is_ignored(self) -> None:
        self.assertEqual(
            comparable_path(Path("C:/Temp/Data")), comparable_path(Path("c:/temp/data"))
        )


class PathsWithinTest(unittest.TestCase):
    def test_same_path_is_within(self) -> None:
        root = Path("C:/Temp/data")
        self.assertTrue(paths_within(root, root))

    def test_child_is_within(self) -> None:
        self.assertTrue(paths_within(Path("C:/Temp/data"), Path("C:/Temp/data/text/ab/x")))

    def test_sibling_is_not_within(self) -> None:
        self.assertFalse(paths_within(Path("C:/Temp/data"), Path("C:/Temp/other")))

    def test_prefix_sibling_is_not_within(self) -> None:
        # 关键边界：目录名只是前缀相同（data vs data-evil）不构成包含关系。
        self.assertFalse(paths_within(Path("C:/Temp/data"), Path("C:/Temp/data-evil/x")))

    def test_parent_is_not_within(self) -> None:
        self.assertFalse(paths_within(Path("C:/Temp/data"), Path("C:/Temp")))

    def test_extended_form_child_is_within_plain_root(self) -> None:
        # 回归：两侧路径形式不一致时 is_relative_to 恒为假。
        root = Path("C:/Temp/data")
        child = Path("\\\\?\\C:\\Temp\\data\\text\\ab\\x")
        self.assertTrue(paths_within(root, child))

    def test_plain_child_is_within_extended_root(self) -> None:
        root = Path("\\\\?\\C:\\Temp\\data")
        child = Path("C:/Temp/data/text/ab/x")
        self.assertTrue(paths_within(root, child))

    def test_traversal_that_escapes_is_not_within(self) -> None:
        self.assertFalse(paths_within(Path("C:/Temp/data"), Path("C:/Temp/data/../outside")))


class PathsOverlapTest(unittest.TestCase):
    def test_identical_paths_overlap(self) -> None:
        path = Path("C:/Temp/data")
        self.assertTrue(paths_overlap(path, path))

    def test_child_overlaps_parent(self) -> None:
        self.assertTrue(paths_overlap(Path("C:/Temp/data"), Path("C:/Temp/data/backup")))

    def test_parent_overlaps_child(self) -> None:
        # 顺序无关：目标在源目录内、或源目录在目标内，都不是独立位置。
        self.assertTrue(paths_overlap(Path("C:/Temp/data/inner"), Path("C:/Temp/data")))

    def test_siblings_do_not_overlap(self) -> None:
        self.assertFalse(paths_overlap(Path("C:/Temp/data"), Path("C:/Temp/backup")))

    def test_prefix_siblings_do_not_overlap(self) -> None:
        self.assertFalse(paths_overlap(Path("C:/Temp/data"), Path("C:/Temp/data-backup")))

    def test_mixed_path_forms_overlap(self) -> None:
        self.assertTrue(paths_overlap(Path("C:/Temp/data"), Path("\\\\?\\C:\\Temp\\data\\inner")))


if __name__ == "__main__":
    unittest.main()
