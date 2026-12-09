"""Experience Core 正式测试套件。

以包形式组织，使 ``python -m unittest discover -s tests -t .`` 能够按
``tests.test_xxx`` 导入测试模块，并与 ``tests/support`` 共享同一导入根。
"""

from __future__ import annotations
