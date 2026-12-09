"""共享记忆交付一入口回归：真实参数、角色与幂等语义。"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import main
from tests.support.temp_dirs import temp_work_dir


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise AssertionError("CLI 应返回 JSON 对象")
    return {key: item for key, item in value.items()}


class KnowledgeDeliveryCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir: Path = self._temp.__enter__()
        self.data_dir = self.work_dir / "独立合成库"
        StorageService(StoragePaths(self.data_dir)).initialize()
        self.body_file = self.work_dir / "正文.md"
        self.body_file.write_text("只能说明本机合成测试通过。", encoding="utf-8")

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def cli(self, *arguments: str) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        error = io.StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(error),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            status = main(["knowledge", *arguments, "--data-dir", str(self.data_dir), "--json"])
        payload: object = json.loads(output.getvalue())
        return status, _object(payload)

    def submit(self, *arguments: str) -> tuple[int, dict[str, object]]:
        return self.cli(
            "submit",
            "--asset-id",
            "k-cli-guard",
            "--partition",
            "general",
            "--origin",
            "inference",
            "--title",
            "合成核验",
            "--summary",
            "保留验证范围",
            "--source-name",
            "本轮合成测试",
            "--body-file",
            str(self.body_file),
            *arguments,
        )

    def test_default_archive_role_is_not_primary(self) -> None:
        status, result = self.submit()
        self.assertEqual(status, 0, result)
        status, result = self.cli("sources", "--asset-id", "k-cli-guard", "--revision", "1")
        self.assertEqual(status, 0, result)
        page = _object(result["sources"])
        rows = page["items"]
        self.assertIsInstance(rows, list)
        assert isinstance(rows, list)
        self.assertEqual(len(rows), 1)
        self.assertEqual(_object(rows[0])["role"], "self_archive")
        self.assertEqual(
            page["bytes_used"],
            len(
                json.dumps({"ok": True, **result}, ensure_ascii=False, sort_keys=True).encode(
                    "utf-8"
                )
            ),
        )

    def test_new_request_metadata_does_not_reuse_default_key(self) -> None:
        status, original = self.submit("--assertion-basis", "fixer_selftest")
        self.assertEqual(status, 0, original)
        status, reused = self.submit("--assertion-basis", "fixer_selftest")
        self.assertEqual(status, 0, reused)
        self.assertEqual(_object(reused["submit"])["status"], "reused")
        status, changed = self.submit(
            "--expected-revision",
            "1",
            "--assertion-basis",
            "independent",
            "--verification-scope",
            "另一位审查者的合成环境",
        )
        self.assertEqual(status, 0, changed)
        self.assertEqual(_object(changed["submit"])["revision"], 2)
        self.assertEqual(_object(changed["submit"])["status"], "applied")

    def test_duplicate_source_role_is_invalid_input(self) -> None:
        status, result = self.submit(
            "--evidence-role",
            "fixture:1:primary",
            "--evidence-role",
            "fixture:1:summary",
        )
        self.assertEqual(status, 2, result)
        self.assertEqual(_object(result["error"])["code"], "INVALID_INPUT")

    def test_invalid_citations_file_is_structured_error(self) -> None:
        invalid = self.work_dir / "引用.json"
        invalid.write_text("[", encoding="utf-8")
        status, result = self.submit("--citations-file", str(invalid))
        self.assertEqual(status, 2, result)
        self.assertEqual(_object(result["error"])["code"], "INVALID_INPUT")

    def test_selected_material_lineage_and_citations_round_trip(self) -> None:
        for source_id, parent in (("original-note", None), ("summary-note", "original-note")):
            lineage = (
                []
                if parent is None
                else ["--derived-from-source-id", parent, "--derived-from-source-version", "1"]
            )
            status, result = self.cli(
                "register-source",
                "--source-id",
                source_id,
                "--source-name",
                "选定的合成材料",
                "--source-file",
                str(self.body_file),
                *lineage,
            )
            self.assertEqual(status, 0, result)
            self.assertEqual(_object(result["source"])["source_version"], 1)
        length = len(self.body_file.read_text(encoding="utf-8"))
        citations = self.work_dir / "citations.json"
        citations.write_text(
            json.dumps(
                [
                    {
                        "source_id": "summary-note",
                        "source_version": 1,
                        "statement_start": 0,
                        "statement_end": length,
                        "source_start": 0,
                        "source_end": length,
                    }
                ]
            ),
            encoding="utf-8",
        )
        status, result = self.submit(
            "--evidence-role",
            "summary-note:1:summary",
            "--citations-file",
            str(citations),
        )
        self.assertEqual(status, 0, result)
        status, result = self.cli("sources", "--asset-id", "k-cli-guard", "--revision", "1")
        self.assertEqual(status, 0, result)
        items = _object(result["sources"])["items"]
        assert isinstance(items, list)
        summary = next(_object(item) for item in items if _object(item)["role"] == "summary")
        self.assertEqual(_object(summary["derived_from"])["source_id"], "original-note")
        self.assertTrue(summary["locator_resolved"])
        status, result = self.cli("citations", "--asset-id", "k-cli-guard", "--revision", "1")
        self.assertEqual(status, 0, result)
        self.assertIsNone(_object(result["citations"])["next_cursor"])
        status, result = self.cli(
            "invalidate-source",
            "--source-id",
            "original-note",
            "--source-version",
            "1",
            "--reason",
            "合成上游材料撤回",
        )
        self.assertEqual(status, 0, result)
        status, result = self.cli(
            "review",
            "--asset-id",
            "k-cli-guard",
            "--revision",
            "1",
            "--decision",
            "approved",
            "--reason",
            "应被失效检查阻止",
        )
        self.assertEqual(status, 5, result)
        self.assertEqual(_object(result["error"])["code"], "SOURCE_CHANGED")


if __name__ == "__main__":
    unittest.main()
