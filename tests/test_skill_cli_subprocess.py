"""技能 CLI 的真实进程契约：只使用临时磁盘库和合成技能。"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from dataclasses import dataclass

from experience_core.application.catalog import CatalogService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import PUBLISH_ASSET_ACTION, WriteCoordinator
from experience_core.domain.storage import AssetKind
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from tests.support.temp_dirs import temp_work_dir


@dataclass(frozen=True)
class _Result:
    code: int
    stdout: str
    stderr: str

    def json(self) -> dict[str, object]:
        lines = [line for line in self.stdout.splitlines() if line.strip()]
        if len(lines) != 1:
            raise AssertionError(f"stdout 应恰有一行 JSON，实际为 {self.stdout!r}")
        parsed = json.loads(lines[0])
        if not isinstance(parsed, dict):
            raise AssertionError("stdout 必须返回 JSON 对象")
        return parsed


class SkillCliSubprocessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = temp_work_dir()
        self.path = self.work.__enter__()
        self.data_dir = self.path / "技能 合成磁盘库"
        self.storage = StorageService(StoragePaths(self.data_dir))
        self.storage.initialize()
        self.context = WriteContext(
            "local-user", frozenset({Capability.READ, Capability.WRITE}), "skill-cli-test"
        )
        self.catalog = CatalogService(self.storage, self.context)

    def tearDown(self) -> None:
        self.work.__exit__(None, None, None)

    def run_cli(self, command: str, *arguments: str) -> _Result:
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "experience_core.cli",
                "skill",
                command,
                "--data-dir",
                str(self.data_dir),
                "--json",
                *arguments,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        return _Result(completed.returncode, completed.stdout, completed.stderr)

    def save(
        self,
        asset_id: str,
        *,
        expected_revision: int | None = None,
        title: str = "合成技能",
        tags: tuple[str, ...] = ("合成",),
    ) -> int:
        return self.catalog.save_skill(
            title,
            f"不可出现在元信息中的合成正文 {asset_id} {expected_revision}",
            tags,
            asset_id=asset_id,
            expected_revision=expected_revision,
            request_id=f"save-{asset_id}-{expected_revision}",
        ).revision

    def section(self, result: _Result, name: str) -> dict[str, object]:
        self.assertEqual(result.code, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        payload = result.json()
        self.assertTrue(payload["ok"])
        section = payload[name]
        assert isinstance(section, dict)
        return section

    def assert_error(self, result: _Result, *, code: int, error_code: str) -> None:
        self.assertEqual(result.code, code, result.stdout + result.stderr)
        payload = result.json()
        self.assertFalse(payload["ok"])
        error = payload["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], error_code)
        self.assertNotIn("Traceback", result.stderr)

    def review(self, asset_id: str, revision: int, decision: str, reason: str, key: str) -> _Result:
        return self.run_cli(
            "review",
            "--asset-id",
            asset_id,
            "--revision",
            str(revision),
            "--decision",
            decision,
            "--reason",
            reason,
            "--idempotency-key",
            key,
        )

    def test_submit_file_is_pending_and_retries_without_publishing(self) -> None:
        body_file = self.path / "技能正文.md"
        body = "---\r\nname: synthetic\r\n---\r\n合成修复内容。\r\n"
        body_file.write_bytes(body.encode("utf-8"))
        arguments = (
            "--asset-id",
            "skill-submit",
            "--title",
            "合成技能",
            "--tag",
            "合成",
            "--body-file",
            str(body_file),
            "--idempotency-key",
            "submit-file",
        )
        submitted = self.section(self.run_cli("submit", *arguments), "submit")
        self.assertTrue(submitted["requires_review"])
        self.assertEqual(submitted["revision"], 1)
        repeated = self.section(self.run_cli("submit", *arguments), "submit")
        self.assertEqual(repeated["status"], "reused")
        loaded = self.section(
            self.run_cli(
                "read-body", "--asset-id", "skill-submit", "--revision", "1", "--confirm-load"
            ),
            "body",
        )
        self.assertEqual(loaded["body"], body)
        self.assertEqual(loaded["published_state"], "pending_review")
        self.assertFalse(loaded["is_current"])
        self.assertIsNone(loaded["formal_base_revision"])
        body_file.write_text("不同的合成内容", encoding="utf-8")
        self.assert_error(
            self.run_cli("submit", *arguments), code=5, error_code="IDEMPOTENCY_CONFLICT"
        )

    def test_submit_rejects_unreadable_or_invalid_body_files(self) -> None:
        body_file = self.path / "invalid-body.md"
        arguments = (
            "--asset-id",
            "skill-invalid",
            "--title",
            "合成技能",
            "--body-file",
            str(body_file),
            "--idempotency-key",
            "invalid-file",
        )
        self.assert_error(self.run_cli("submit", *arguments), code=2, error_code="INVALID_INPUT")
        body_file.write_bytes(b"\xff")
        self.assert_error(self.run_cli("submit", *arguments), code=2, error_code="INVALID_INPUT")
        body_file.write_text("  ", encoding="utf-8")
        self.assert_error(self.run_cli("submit", *arguments), code=2, error_code="INVALID_INPUT")
        self.assertFalse(self.catalog.pending_skills().items)

    def test_cli_blocks_old_candidate_after_repair_is_published(self) -> None:
        original = self.save("skill-regression")
        repaired = self.save("skill-regression", expected_revision=original)
        self.section(
            self.review("skill-regression", repaired, "approved", "发布修复", "repair"), "review"
        )
        self.assert_error(
            self.review("skill-regression", original, "approved", "旧候选不得覆盖", "stale"),
            code=5,
            error_code="REVISION_CONFLICT",
        )
        current = self.section(
            self.run_cli(
                "read-body", "--asset-id", "skill-regression", "--revision", "3", "--confirm-load"
            ),
            "body",
        )
        self.assertTrue(current["is_current"])
        self.assertIn("skill-regression 1", str(current["body"]))

    def test_pending_pages_obey_limit_and_actual_byte_budget_without_losing_revisions(self) -> None:
        expected: set[tuple[str, int]] = set()
        for number in range(25):
            asset_id = f"skill-page-{number:02d}"
            revision = self.save(
                asset_id,
                title="题" * 200,
                tags=tuple(f"{tag}签" + "标" * 37 for tag in range(12)),
            )
            expected.add((asset_id, revision))
        expected.add(("skill-page-00", self.save("skill-page-00", expected_revision=1)))

        for limit in (2, 100):
            with self.subTest(limit=limit):
                found: list[tuple[str, int]] = []
                seen_cursors: set[str] = set()
                cursor: str | None = None
                pages = 0
                while True:
                    arguments: tuple[str, ...] = ("--limit", str(limit))
                    if cursor is not None:
                        arguments += ("--cursor", cursor)
                    result = self.run_cli("list-pending", *arguments)
                    page = self.section(result, "pending")
                    actual_bytes = len(result.stdout.rstrip("\r\n").encode("utf-8"))
                    self.assertEqual(page["bytes_used"], actual_bytes)
                    self.assertEqual(page["budget_bytes"], 8192)
                    self.assertLessEqual(actual_bytes, 8192)
                    self.assertNotIn("不可出现在元信息中的合成正文", result.stdout)
                    items = page["items"]
                    assert isinstance(items, list)
                    self.assertTrue(items)
                    self.assertLessEqual(len(items), limit)
                    for item in items:
                        assert isinstance(item, dict)
                        self.assertNotIn("body", item)
                        self.assertNotIn("statement", item)
                        asset_id = item["asset_id"]
                        revision = item["revision"]
                        assert isinstance(asset_id, str)
                        assert isinstance(revision, int)
                        found.append((asset_id, revision))
                    pages += 1
                    next_cursor = page["next_cursor"]
                    self.assertEqual(page["truncated"], next_cursor is not None)
                    if next_cursor is None:
                        break
                    assert isinstance(next_cursor, str)
                    self.assertNotIn(next_cursor, seen_cursors)
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                    self.assertLessEqual(pages, len(expected))
                self.assertGreater(pages, 1)
                self.assertEqual(set(found), expected)
                self.assertEqual(len(found), len(expected))

    def test_body_requires_confirmation_and_returns_exact_revision_source_and_state(self) -> None:
        first = self.save("skill-body")
        second = self.save("skill-body", expected_revision=first)
        rejected = self.run_cli("read-body", "--asset-id", "skill-body", "--revision", str(first))
        self.assert_error(rejected, code=2, error_code="INVALID_INPUT")
        self.assertNotIn("不可出现在元信息中的合成正文", rejected.stdout)
        for revision, expected in ((first, None), (second, first)):
            with self.subTest(revision=revision):
                result = self.run_cli(
                    "read-body",
                    "--asset-id",
                    "skill-body",
                    "--revision",
                    str(revision),
                    "--confirm-load",
                )
                body = self.section(result, "body")
                self.assertEqual(body["asset_id"], "skill-body")
                self.assertEqual(body["revision"], revision)
                self.assertEqual(
                    body["body"], f"不可出现在元信息中的合成正文 skill-body {expected}"
                )
                self.assertEqual(
                    body["source"],
                    {"source_id": "skill-source-skill-body", "source_version": revision},
                )
                self.assertEqual(body["published_state"], "pending_review")
                self.assertEqual(body["verification_state"], "unverified")
                self.assertFalse(body["is_current"])
                self.assertFalse(body["body_truncated"])

    def test_review_retries_reuse_and_changed_reason_or_decision_conflicts(self) -> None:
        for decision, opposite in (("approved", "rejected"), ("rejected", "approved")):
            with self.subTest(decision=decision):
                asset_id = "skill-review-" + decision
                revision = self.save(asset_id)
                key = "cli-review-" + decision
                first = self.section(
                    self.review(asset_id, revision, decision, "合成裁定理由", key), "review"
                )
                history_before_retry = self.section(
                    self.run_cli("history", "--asset-id", asset_id), "history"
                )
                repeated = self.section(
                    self.review(asset_id, revision, decision, "合成裁定理由", key), "review"
                )
                self.assertEqual(first["status"], "applied")
                self.assertEqual(repeated["status"], "reused")
                self.assertEqual(repeated["reference"], first["reference"])
                self.assertTrue(first["event_id"])
                self.assertIsNone(repeated["event_id"])
                self.assertEqual(repeated["revision"], first["revision"])
                for changed_decision, changed_reason in (
                    (decision, "变更后的理由"),
                    (opposite, "合成裁定理由"),
                ):
                    conflict = self.review(
                        asset_id, revision, changed_decision, changed_reason, key
                    )
                    self.assert_error(conflict, code=5, error_code="IDEMPOTENCY_CONFLICT")
                self.assertEqual(
                    self.section(self.run_cli("history", "--asset-id", asset_id), "history"),
                    history_before_retry,
                )
                if decision == "approved":
                    approved = self.section(
                        self.run_cli(
                            "read-body",
                            "--asset-id",
                            asset_id,
                            "--revision",
                            str(first["revision"]),
                            "--confirm-load",
                        ),
                        "body",
                    )
                    self.assertEqual(approved["published_state"], "published")
                    self.assertTrue(approved["is_current"])
        pending = self.section(self.run_cli("list-pending"), "pending")
        self.assertEqual(pending["items"], [])

    def test_history_pagination_retains_approval_and_rejection_reasons(self) -> None:
        asset_id = "skill-history"
        first = self.save(asset_id)
        approved = self.section(
            self.review(asset_id, first, "approved", "批准的合成依据", "history-approve"),
            "review",
        )
        published_revision = approved["revision"]
        assert isinstance(published_revision, int)
        next_revision = self.save(asset_id, expected_revision=published_revision)
        self.section(
            self.review(asset_id, next_revision, "rejected", "驳回的合成依据", "history-reject"),
            "review",
        )
        events: list[dict[str, object]] = []
        seen_cursors: set[int] = set()
        after: int | None = None
        while True:
            arguments: tuple[str, ...] = ("--asset-id", asset_id, "--limit", "1")
            if after is not None:
                arguments += ("--after", str(after))
            result = self.run_cli("history", *arguments)
            page = self.section(result, "history")
            self.assertNotIn("不可出现在元信息中的合成正文", result.stdout)
            entries = page["events"]
            assert isinstance(entries, list)
            self.assertEqual(len(entries), 1)
            for entry in entries:
                assert isinstance(entry, dict)
                events.append(entry)
            next_after = page["next_after"]
            if next_after is None:
                break
            assert isinstance(next_after, int)
            self.assertNotIn(next_after, seen_cursors)
            seen_cursors.add(next_after)
            after = next_after
            self.assertLess(len(events), 20)
        full = self.section(
            self.run_cli("history", "--asset-id", asset_id, "--limit", "100"), "history"
        )
        self.assertEqual(events, full["events"])
        self.assertEqual(len({entry["sequence"] for entry in events}), len(events))
        decisions = [entry["decision"] for entry in events if "decision" in entry]
        self.assertEqual(len(decisions), 2)
        reasons: set[tuple[str, str, int]] = set()
        for decision in decisions:
            assert isinstance(decision, dict)
            self.assertEqual(decision["subject_id"], "local-user")
            self.assertTrue(decision["decided_at"])
            reasons.add((decision["decision"], decision["reason"], decision["revision"]))
        self.assertEqual(
            reasons,
            {("approved", "批准的合成依据", first), ("rejected", "驳回的合成依据", next_revision)},
        )

    def test_invalid_arguments_return_json_and_input_exit_code(self) -> None:
        invalid_commands = (
            ("list-pending", "--limit", "not-an-integer"),
            ("list-pending", "--limit", "0"),
            ("list-pending", "--limit", "101"),
            ("list-pending", "--cursor", "malformed"),
            ("read-body", "--asset-id", "skill-missing", "--confirm-load"),
            (
                "review",
                "--asset-id",
                "skill-missing",
                "--revision",
                "1",
                "--decision",
                "unknown",
                "--reason",
                "合成理由",
            ),
            ("history", "--asset-id", "skill-missing", "--after", "not-an-integer"),
        )
        for command, *arguments in invalid_commands:
            with self.subTest(command=command, arguments=arguments):
                self.assert_error(
                    self.run_cli(command, *arguments), code=2, error_code="INVALID_INPUT"
                )

    def test_non_skill_asset_cannot_be_read_reviewed_or_given_skill_history(self) -> None:
        self.save("skill-source-fixture")
        WriteCoordinator(self.storage).publish_asset_revision(
            context=self.context,
            key=IdempotencyKey(self.context.subject_id, PUBLISH_ASSET_ACTION, "knowledge-fixture"),
            asset_id="knowledge-not-skill",
            kind=AssetKind.KNOWLEDGE,
            statement="非技能合成材料",
            source_id="skill-source-skill-source-fixture",
            source_version=1,
            expected_revision=None,
        )
        failures = (
            self.run_cli(
                "read-body",
                "--asset-id",
                "knowledge-not-skill",
                "--revision",
                "1",
                "--confirm-load",
            ),
            self.review("knowledge-not-skill", 1, "approved", "不应裁定", "non-skill"),
            self.run_cli("history", "--asset-id", "knowledge-not-skill"),
        )
        for result in failures:
            self.assert_error(result, code=2, error_code="INVALID_INPUT")
            self.assertNotIn("非技能合成材料", result.stdout)


if __name__ == "__main__":
    unittest.main()
