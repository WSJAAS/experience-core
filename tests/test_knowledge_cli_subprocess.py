"""以**真实子进程**验证 CLI 的对外协议（仅合成资料）。

为什么必须有这一层：``main(argv)`` 在进程内被显式传参调用时，走的是与真实进程不同的
代码路径——真实入口由 console script 调用 ``main()``（``argv=None``，argparse 自己去读
``sys.argv``）。Codex 复核 C1 正是只在安装后的可执行文件上复现、而进程内调用看不出来。
因此这里只通过 ``sys.executable -m experience_core.cli`` 启子进程，断言真实退出码、
stdout 单行 JSON 与 stderr 分离。

不联网、不读私人资料、只用临时目录与合成文本。
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from tests.support.temp_dirs import temp_work_dir

# 用 -m 调用模块入口：它走与本仓库 console script 相同的 `if __name__ == "__main__"`
# 分支，因此能覆盖 argv=None 这条真实路径。
_MODULE = ["-m", "experience_core.cli"]


class _Result:
    def __init__(self, code: int, stdout: str, stderr: str) -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr

    def json(self) -> dict[str, object]:
        lines = [line for line in self.stdout.splitlines() if line.strip()]
        if len(lines) != 1:
            raise AssertionError(
                f"期望 stdout 恰好一行 JSON，实际 {len(lines)} 行：{self.stdout!r}"
            )
        parsed = json.loads(lines[0])
        if not isinstance(parsed, dict):
            raise AssertionError(f"期望 JSON 对象，实际 {type(parsed).__name__}")
        return parsed


def _run(*argv: str) -> _Result:
    completed = subprocess.run(
        [sys.executable, *_MODULE, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return _Result(completed.returncode, completed.stdout, completed.stderr)


class SubprocessCliContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir = self._temp.__enter__()
        self.data_dir = self.work_dir / "data"
        result = _run("store", "init", "--data-dir", str(self.data_dir))
        self.assertEqual(result.code, 0, result.stderr)

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def test_parser_error_returns_structured_json(self) -> None:
        # 回归（Codex C1，真实进程）：非法枚举值在 --json 下必须给出结构化错误，
        # 而不是空 stdout 加一段 usage。
        result = _run(
            "knowledge",
            "search-index",
            "--data-dir",
            str(self.data_dir),
            "--json",
            "--partition",
            "unknown",
        )
        self.assertNotEqual(result.code, 0)
        self.assertTrue(result.stdout.strip(), "stdout 不能为空")
        payload = result.json()
        self.assertFalse(payload["ok"])
        error = payload["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], "INVALID_INPUT")

    def test_missing_required_argument_returns_structured_json(self) -> None:
        result = _run(
            "knowledge",
            "read-body",
            "--data-dir",
            str(self.data_dir),
            "--json",
            "--asset-id",
            "k-any",
        )
        self.assertNotEqual(result.code, 0)
        payload = result.json()
        self.assertFalse(payload["ok"])

    def test_non_json_mode_keeps_human_readable_failure(self) -> None:
        # 不加 --json 时仍应是给人看的用法信息，不能被迫变成 JSON。
        result = _run(
            "knowledge",
            "search-index",
            "--data-dir",
            str(self.data_dir),
            "--partition",
            "unknown",
        )
        self.assertNotEqual(result.code, 0)
        self.assertFalse(result.stdout.strip().startswith("{"))
        self.assertTrue(result.stderr.strip())

    def test_success_prints_exactly_one_json_line(self) -> None:
        body = self.work_dir / "b.md"
        body.write_text("真实子进程合成正文。\n", encoding="utf-8")
        submitted = _run(
            "knowledge",
            "submit",
            "--data-dir",
            str(self.data_dir),
            "--json",
            "--asset-id",
            "k-sub",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "子进程标题",
            "--summary",
            "子进程摘要",
            "--source-name",
            "合成材料",
            "--body-file",
            str(body),
        )
        self.assertEqual(submitted.code, 0, submitted.stderr)
        self.assertFalse(submitted.stdout.strip().startswith("usage"))
        payload = submitted.json()
        self.assertTrue(payload["ok"])

        index = _run("knowledge", "search-index", "--data-dir", str(self.data_dir), "--json")
        self.assertEqual(index.code, 0, index.stderr)
        index_payload = index.json()
        section = index_payload["index"]
        assert isinstance(section, dict)
        items = section["items"]
        assert isinstance(items, list)
        self.assertEqual(len(items), 1)

    def test_retire_restore_retire_over_subprocess(self) -> None:
        # 回归（Codex S1，真实进程）：三次调用各自独立起进程，默认幂等键必须让
        # 「再次停用」真的生效。
        body = self.work_dir / "b.md"
        body.write_text("合成正文", encoding="utf-8")
        _run(
            "knowledge",
            "submit",
            "--data-dir",
            str(self.data_dir),
            "--json",
            "--asset-id",
            "k-cycle",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "T",
            "--summary",
            "S",
            "--source-name",
            "合成",
            "--body-file",
            str(body),
        )
        for command in ("retire", "restore", "retire"):
            result = _run(
                "knowledge",
                command,
                "--data-dir",
                str(self.data_dir),
                "--json",
                "--asset-id",
                "k-cycle",
            )
            self.assertEqual(result.code, 0, result.stderr)
            payload = result.json()
            self.assertEqual(payload["status"], "applied", f"{command} 应真的执行")
        final = _run(
            "knowledge",
            "search-index",
            "--data-dir",
            str(self.data_dir),
            "--json",
            "--include-retired",
        )
        section = final.json()["index"]
        assert isinstance(section, dict)
        items = section["items"]
        assert isinstance(items, list)
        self.assertEqual([item["state"] for item in items], ["retired"])

    def test_profile_uses_eight_kib_and_still_truncates_multiple_items(self) -> None:
        body = self.work_dir / "profile.md"
        body.write_text("仅用于简介预算验证的合成正文。", encoding="utf-8")
        title = "📅" * 200
        summary = "📝" * 500
        tags = [chr(0x1F600 + index) * 40 for index in range(12)]
        tag_arguments = [argument for tag in tags for argument in ("--tag", tag)]
        for index in range(2):
            submitted = _run(
                "knowledge",
                "submit",
                "--data-dir",
                str(self.data_dir),
                "--json",
                "--asset-id",
                f"k-long-{index}",
                "--partition",
                "personal",
                "--origin",
                "faithful",
                "--title",
                title,
                "--summary",
                summary,
                "--source-name",
                "合成预算样例",
                "--body-file",
                str(body),
                *tag_arguments,
            )
            self.assertEqual(submitted.code, 0, submitted.stderr)
            result = _run("knowledge", "profile", "--data-dir", str(self.data_dir), "--json")
            self.assertEqual(result.code, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            profile = result.json()["profile"]
            assert isinstance(profile, dict)
            actual = len(result.stdout.rstrip("\r\n").encode("utf-8"))
            self.assertEqual(profile["budget_bytes"], 8192)
            self.assertEqual(profile["bytes_used"], actual)
            self.assertGreater(actual, 4096)
            self.assertLessEqual(actual, 8192)
            self.assertEqual(profile["truncated"], index == 1)
            sections = profile["sections"]
            assert isinstance(sections, list)
            self.assertEqual(len(sections), 1)
            self.assertEqual(sections[0]["partition"], "personal")
            items = sections[0]["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["title"], title)
            self.assertEqual(items[0]["summary"], summary)
            self.assertEqual(set(items[0]["tags"]), set(tags))
            self.assertEqual(items[0]["revision"], 1)
            self.assertEqual(items[0]["verification_state"], "unverified")

    def test_index_budget_holds_for_the_serialized_response(self) -> None:
        # 回归（Codex R3，真实进程）：按 stdout 的**实际字节数**核对声明上限。
        body = self.work_dir / "b.md"
        body.write_text("正文", encoding="utf-8")
        for index in range(10):
            _run(
                "knowledge",
                "submit",
                "--data-dir",
                str(self.data_dir),
                "--json",
                "--asset-id",
                f"k-b{index:02d}",
                "--partition",
                "personal",
                "--origin",
                "faithful",
                "--title",
                f"T{index:02d}",
                "--summary",
                "摘要" * 160,
                "--source-name",
                "合成",
                "--body-file",
                str(body),
            )
        result = _run("knowledge", "search-index", "--data-dir", str(self.data_dir), "--json")
        self.assertEqual(result.code, 0, result.stderr)
        actual = len(result.stdout.strip().encode("utf-8"))
        self.assertLessEqual(actual, 8192, f"实际响应 {actual} 字节超过声明上限")


if __name__ == "__main__":
    unittest.main()
