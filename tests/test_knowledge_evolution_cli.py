"""中文检索与项目摘要经真实 CLI 的组合回归；只用独立合成材料。"""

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


class KnowledgeEvolutionCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir: Path = self._temp.__enter__()
        self.data_dir = self.work_dir / "组合合成库"
        StorageService(StoragePaths(self.data_dir)).initialize()

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def call(self, *arguments: str) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        error = io.StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(error),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            status = main(["knowledge", *arguments, "--data-dir", str(self.data_dir), "--json"])
        return status, _object(json.loads(output.getvalue()))

    def succeed(self, *arguments: str) -> dict[str, object]:
        status, payload = self.call(*arguments)
        self.assertEqual(status, 0, payload)
        self.assertIs(payload["ok"], True)
        return payload

    def material(self, asset_id: str, body: str, *time_arguments: str) -> None:
        source_id = f"original-{asset_id}"
        body_file = self.work_dir / f"{asset_id}.md"
        body_file.write_text(body, encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            source_id,
            "--source-name",
            "合成项目材料",
            "--source-file",
            str(body_file),
            *time_arguments,
        )
        citation_file = self.work_dir / f"{asset_id}-citations.json"
        citation_file.write_text(
            json.dumps(
                [
                    {
                        "source_id": source_id,
                        "source_version": 1,
                        "statement_start": 0,
                        "statement_end": len(body),
                        "source_start": 0,
                        "source_end": len(body),
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.succeed(
            "submit",
            "--asset-id",
            asset_id,
            "--partition",
            "general",
            "--origin",
            "faithful",
            "--title",
            "合成项目记录",
            "--summary",
            "所选项目材料",
            "--source-name",
            "正文存档",
            "--body-file",
            str(body_file),
            "--evidence-role",
            f"{source_id}:1:primary",
            "--citations-file",
            str(citation_file),
            "--assertion-basis",
            "author",
        )

    def test_recall_returns_exact_read_quote_and_complete_budgets(self) -> None:
        body = "显卡型号 RTX-4060，显存 8GB；仅用于 Windows 11 合成测试。"
        self.material("k-device", body)
        result = self.succeed("recall", "--query", "RTX-4060 8GB", "--asset-id", "k-device")
        page = _object(result["recall"])
        context = _object(page["context"])
        evidence = context["evidence"]
        self.assertIsInstance(evidence, list)
        assert isinstance(evidence, list)
        self.assertEqual(len(evidence), 1)
        item = _object(evidence[0])
        self.assertEqual((item["asset_id"], item["revision"]), ("k-device", 1))
        start, end = item["statement_start"], item["statement_end"]
        assert isinstance(start, int) and isinstance(end, int)
        self.assertEqual(item["quote"], body[start:end])
        self.assertEqual(item["verification_state"], "unverified")
        self.assertTrue(item["citations"])
        self.assertEqual(
            page["bytes_used"],
            len(json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8")),
        )
        self.assertEqual(
            page["context_bytes"],
            len(json.dumps(context, ensure_ascii=False, sort_keys=True).encode("utf-8")),
        )
        self.assertIsNone(page["model_request_bytes"])
        self.assertEqual(_object(page["usage"])["status"], "not_called")

    def test_unresolved_relative_time_and_semantic_fallback_are_explicit(self) -> None:
        self.material("k-time", "接口A故障，日期未知。")
        unresolved = _object(self.succeed("recall", "--query", "昨晚接口A故障")["recall"])
        self.assertEqual(unresolved["status"], "unknown")
        self.assertEqual(unresolved["unknown_reason"], "unresolved_time")
        fallback = _object(
            self.succeed("recall", "--query", "接口A", "--mode", "semantic")["recall"]
        )
        self.assertEqual(fallback["effective_mode"], "literal")
        self.assertTrue(fallback["fallback_reason"])
        self.assertIs(fallback["semantic_attempted"], False)

    def test_source_times_are_independent_and_empty_mention_is_invalid(self) -> None:
        self.material(
            "k-timed",
            "接口A故障。",
            "--occurred-at",
            "2026-10-03T20:00:00+08:00",
            "--mentioned-at",
            "2026-10-04T07:00:00+08:00",
        )
        sources = _object(
            self.succeed("sources", "--asset-id", "k-timed", "--revision", "1")["sources"]
        )["items"]
        assert isinstance(sources, list)
        original = next(
            _object(row)
            for row in sources
            if _object(_object(row)["source"])["source_id"] == "original-k-timed"
        )
        self.assertEqual(original["occurred_at"], "2026-10-03T20:00:00+08:00")
        self.assertEqual(original["mentioned_at"], "2026-10-04T07:00:00+08:00")
        self.assertNotEqual(original["imported_at"], original["mentioned_at"])
        status, invalid = self.call(
            "register-source",
            "--source-id",
            "bad-time",
            "--source-name",
            "合成",
            "--source-file",
            str(self.work_dir / "k-timed.md"),
            "--mentioned-at",
            "",
        )
        self.assertEqual(status, 2)
        self.assertEqual(_object(invalid["error"])["code"], "INVALID_INPUT")

    def test_unsupported_relative_dates_do_not_return_an_unfiltered_event(self) -> None:
        self.material(
            "dated-event",
            "接口A故障由输入不完整引起。",
            "--occurred-at",
            "2026-10-03T20:00:00+08:00",
        )
        for phrase in ("去年", "本周", "前晚", "明天"):
            with self.subTest(phrase=phrase):
                page = _object(
                    self.succeed(
                        "recall",
                        "--query",
                        phrase + "接口A故障",
                        "--reference-at",
                        "2026-10-04T10:00:00+08:00",
                        "--timezone",
                        "+08:00",
                        "--asset-id",
                        "dated-event",
                    )["recall"]
                )
                self.assertEqual(page["status"], "unknown")
                self.assertEqual(page["unknown_reason"], "unsupported_time")
                self.assertEqual(_object(page["context"])["evidence"], [])

    def test_duplicate_match_preserves_the_object_of_each_negation(self) -> None:
        body = "允许保存备份，不允许上传资料。"
        self.material("dual-permissions", body)
        candidate = self.work_dir / "待比对正文.md"
        for selected, expected in (
            ("不允许保存备份，允许上传资料。", []),
            (body, ["dual-permissions"]),
        ):
            with self.subTest(selected=selected):
                candidate.write_text(selected, encoding="utf-8")
                page = _object(
                    self.succeed(
                        "match-duplicates",
                        "--text-file",
                        str(candidate),
                        "--partition",
                        "general",
                        "--asset-id",
                        "dual-permissions",
                    )["duplicates"]
                )
                evidence = _object(page["context"])["evidence"]
                assert isinstance(evidence, list)
                self.assertEqual([_object(item)["asset_id"] for item in evidence], expected)

    def test_loaded_receipt_is_rechecked_after_scope_and_source_changes(self) -> None:
        self.material("k-first", "正式当前版本保留甲项目资料。")
        self.material("k-second", "正式当前版本保留乙项目资料。")
        first = _object(
            self.succeed("recall", "--query", "正式当前版本", "--asset-id", "k-first")["recall"]
        )
        loaded_file = self.work_dir / "已加载定位.json"
        loaded_file.write_text(json.dumps(first["loaded_references"]), encoding="utf-8")
        other = _object(
            self.succeed(
                "recall",
                "--query",
                "正式当前版本",
                "--asset-id",
                "k-second",
                "--loaded-file",
                str(loaded_file),
            )["recall"]
        )
        self.assertEqual(other["unchanged_references"], [])
        evidence = _object(other["context"])["evidence"]
        assert isinstance(evidence, list)
        self.assertEqual([_object(item)["asset_id"] for item in evidence], ["k-second"])
        self.succeed(
            "invalidate-source",
            "--source-id",
            "original-k-first",
            "--source-version",
            "1",
            "--reason",
            "本次合成撤回",
        )
        withdrawn = _object(
            self.succeed(
                "recall",
                "--query",
                "正式当前版本",
                "--asset-id",
                "k-first",
                "--loaded-file",
                str(loaded_file),
            )["recall"]
        )
        self.assertEqual(withdrawn["status"], "unknown")
        self.assertEqual(withdrawn["unchanged_references"], [])
        self.assertEqual(_object(withdrawn["context"])["evidence"], [])

    def test_summary_is_generated_from_scoped_formal_inputs_and_reused(self) -> None:
        self.material(
            "project-book",
            "# 合成项目书\n\n## 当前决定\n\n- 使用 SQLite 保存正式知识。\n\n"
            "## 未决问题\n\n- 远程提供方仍待确认。\n",
        )
        definition_file = self.work_dir / "摘要范围.json"
        definition_file.write_text(
            json.dumps(
                {
                    "question": "本项目当前决定与未决问题",
                    "scope": [{"asset_id": "project-book", "role": "project_book"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.succeed(
            "summary-configure",
            "--summary-id",
            "project-status",
            "--definition-file",
            str(definition_file),
        )
        first = _object(
            self.succeed("summary-refresh", "--summary-id", "project-status")["summary_refresh"]
        )
        self.assertEqual(first["status"], "published")
        second = _object(
            self.succeed("summary-refresh", "--summary-id", "project-status")["summary_refresh"]
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["formal_revision"], first["formal_revision"])
        read = _object(self.succeed("summary-read", "--summary-id", "project-status")["summary"])
        self.assertEqual(read["state"], "current")
        self.assertIn("使用 SQLite 保存正式知识。", str(read["body"]))
        self.assertIn("远程提供方仍待确认。", str(read["body"]))
        self.succeed(
            "invalidate-source",
            "--source-id",
            "original-project-book",
            "--source-version",
            "1",
            "--reason",
            "合成来源撤回",
        )
        fallback = _object(
            self.succeed("summary-read", "--summary-id", "project-status")["summary"]
        )
        self.assertEqual(fallback["state"], "fallback")
        self.assertNotIn("使用 SQLite 保存正式知识。", str(fallback["body"]))

    def test_summary_definition_does_not_accept_generated_body_as_an_input(self) -> None:
        definition_file = self.work_dir / "错误摘要.json"
        definition_file.write_text(
            json.dumps({"question": "当前决定", "scope": [], "body": "自报结论"}), encoding="utf-8"
        )
        status, invalid = self.call(
            "summary-configure",
            "--summary-id",
            "bad-summary",
            "--definition-file",
            str(definition_file),
        )
        self.assertEqual(status, 2)
        self.assertEqual(_object(invalid["error"])["code"], "INVALID_INPUT")
