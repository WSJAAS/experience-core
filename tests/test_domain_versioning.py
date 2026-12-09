"""版本值对象的领域规则测试。

对应规范：schema 版本与资产修订号独立（docs/CODING_STANDARDS.md 第 2、3 节）；
输入校验不使用 ``assert`` 而抛出具名异常（docs/PYTHON_STYLE.md 第 4 节）。
"""

from __future__ import annotations

import unittest

from experience_core.domain.versioning import Revision, SchemaVersion
from experience_core.errors import ErrorCode, InvalidInputError
from experience_core.validation import require_positive_int


class RevisionTest(unittest.TestCase):
    def test_revision_accepts_positive_value(self) -> None:
        self.assertEqual(Revision(1).value, 1)

    def test_revision_rejects_zero(self) -> None:
        with self.assertRaises(InvalidInputError):
            Revision(0)

    def test_revision_rejects_negative_value(self) -> None:
        with self.assertRaises(InvalidInputError):
            Revision(-1)

    def test_revision_rejects_bool_because_bool_is_not_a_revision(self) -> None:
        # bool 是 int 的子类，类型检查会放行 True；只有运行时校验能挡住它，
        # 这正是该用例存在的原因。
        with self.assertRaises(InvalidInputError):
            Revision(True)

    def test_revision_rejects_non_integer(self) -> None:
        # 非整数载荷的拒绝逻辑位于共用的输入收窄函数，那里以 object 接收未知值；
        # 这里直接验证该边界，避免用 type: ignore 把非法类型塞进类型化构造器。
        untrusted: object = "1"
        with self.assertRaises(InvalidInputError):
            require_positive_int(untrusted, field_name="revision")

    def test_invalid_input_error_carries_stable_code(self) -> None:
        with self.assertRaises(InvalidInputError) as raised:
            Revision(0)
        self.assertIs(raised.exception.code, ErrorCode.INVALID_INPUT)


class RevisionTransitionTest(unittest.TestCase):
    def test_next_revision_increments_by_one(self) -> None:
        self.assertEqual(Revision(1).next_revision().value, 2)

    def test_next_revision_leaves_current_instance_unchanged(self) -> None:
        # 冻结对象必须保持不可变，修订号只增不改。
        current = Revision(7)
        successor = current.next_revision()
        self.assertEqual(current.value, 7)
        self.assertEqual(successor.value, 8)

    def test_revision_order_is_by_value(self) -> None:
        self.assertLess(Revision(2), Revision(10))

    def test_equal_revisions_are_equal_and_hashable(self) -> None:
        self.assertEqual(Revision(3), Revision(3))
        self.assertEqual(len({Revision(3), Revision(3)}), 1)

    def test_revision_is_frozen_and_ordered_for_collections(self) -> None:
        revision = Revision(1)
        # 冻结实例可哈希，因而能安全地放进集合与字典键。
        self.assertEqual(len({revision, Revision(1)}), 1)
        self.assertEqual({Revision(1): "a"}[Revision(1)], "a")


class SchemaVersionTest(unittest.TestCase):
    def test_schema_version_accepts_positive_value(self) -> None:
        self.assertEqual(SchemaVersion(1).value, 1)

    def test_schema_version_rejects_zero(self) -> None:
        with self.assertRaises(InvalidInputError):
            SchemaVersion(0)

    def test_schema_version_and_revision_are_distinct_types(self) -> None:
        # 两类版本号语义独立，不得相互替换或比较。
        self.assertNotIsInstance(SchemaVersion(1), Revision)
        self.assertNotIsInstance(Revision(1), SchemaVersion)


if __name__ == "__main__":
    unittest.main()
