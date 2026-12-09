"""复现并复核 Codex 复验报告（logs/CODEX_KNOWLEDGE_RECHECK_20260922.md）的两处 P2。

保留为受维护工具：Codex 或用户复验这两处修复时可直接运行，不必重写复现步骤。
退出码 0 表示两处都符合预期（P2-1 分类失败且证据保留；P2-2 实际响应不超预算）。

P2-1：含旧并发裁定的 v11 库升级 v12 时抛出未分类异常（应分类为 STORAGE_FAILED/3）。
P2-2：简介预算按紧凑单项累计，实际响应超限；当前按用户调整后的 8 KiB 复核。
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, ".")
sys.path.insert(0, "src")

from tests.support.temp_dirs import temp_work_dir

from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.knowledge import (
    KnowledgeEntryRecord,
    KnowledgeRepository,
    KnowledgeReviewDecisionRecord,
)
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    SourceRecord,
    SourceRepository,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import main
from experience_core.domain.knowledge import (
    PROFILE_MAX_BYTES,
    KnowledgeMetadata,
    KnowledgePartition,
    KnowledgeState,
    ReviewDecision,
)
from experience_core.domain.storage import (
    AssetKind,
    PublishedState,
    Sensitivity,
    VerificationState,
)
from experience_core.errors import ExperienceCoreError
from experience_core.validation import compute_fingerprint

NOW = "2026-09-21T00:00:00+00:00"


def cli(args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    try:
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            code = main(args)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 2
    return code, out.getvalue().strip(), err.getvalue().strip()


def build_v11_with_duplicate_decisions(data_dir: Path) -> None:
    """造一个 v11 库，并写入同一修订的两条相反裁定（旧 S3 能留下的状态）。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "experience_core.db"
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        schema.migrate(connection, target_version=11, applied_at=NOW)
        with transaction(connection):
            SourceRepository(connection).add_source(
                SourceRecord(
                    source_id="s1",
                    source_version=1,
                    content_fingerprint=compute_fingerprint(b"synthetic"),
                    display_name="合成来源",
                    origin_uri=None,
                    sensitivity=Sensitivity.NORMAL,
                    imported_at=NOW,
                    occurred_at=None,
                    occurred_at_known=False,
                )
            )
            AssetRepository(connection).add_asset("k-dup", kind=AssetKind.KNOWLEDGE, created_at=NOW)
            # 旧库夹具只写 v11 当时具备的列；当前仓储写入口面向当前 schema。
            connection.execute(
                "INSERT INTO asset_revision "
                "(asset_id, revision, statement, scope, published_state, verification_state, "
                "source_id, source_version, base_revision, is_current, created_at, "
                "schema_version, statement_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "k-dup",
                    1,
                    "合成正文",
                    "personal",
                    PublishedState.PENDING_REVIEW.value,
                    VerificationState.UNVERIFIED.value,
                    "s1",
                    1,
                    None,
                    0,
                    NOW,
                    1,
                    "fact",
                ),
            )
            knowledge = KnowledgeRepository(connection)
            knowledge.add_entry(
                KnowledgeEntryRecord(
                    asset_id="k-dup",
                    partition=KnowledgePartition.PERSONAL,
                    state=KnowledgeState.ACTIVE,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            knowledge.save_revision_metadata("k-dup", 1, KnowledgeMetadata(title="T", summary="S"))
            for index, decision in enumerate((ReviewDecision.APPROVED, ReviewDecision.REJECTED)):
                knowledge.add_review_decision(
                    KnowledgeReviewDecisionRecord(
                        decision_id=f"dup-{index}",
                        asset_id="k-dup",
                        revision=1,
                        decision=decision,
                        reason="旧 S3 并发留下的相反裁定",
                        decided_at=NOW,
                        subject_id="local-user",
                    )
                )
    finally:
        connection.close()


print("=== P2-1 复现：含旧重复裁定的 v11 库升级 ===")
with temp_work_dir() as w:
    data_dir = Path(w) / "lib"
    build_v11_with_duplicate_decisions(data_dir)

    # (a) 直接调用 initialize，观察异常是否被分类
    service = StorageService(StoragePaths(data_dir=data_dir))
    try:
        service.initialize(now=NOW)
        print("  (a) 直接调用: 未报错（异常！）")
    except ExperienceCoreError as exc:
        print(f"  (a) 直接调用: 已分类 {exc.code.value}")
    except Exception as exc:
        print(f"  (a) 直接调用: 未分类 {type(exc).__name__}: {str(exc)[:90]}")

    # (b) 真实 CLI 调用，观察退出码
    code, out, err = cli(["store", "init", "--data-dir", str(data_dir)])
    print(f"  (b) store init exit={code}")
    if out:
        print(f"      stdout={out[:120]!r}")
    if err:
        print(f"      stderr={err[:120]!r}")

    # (c) 证据是否保留、schema 是否未变
    connection = sqlite3.connect(data_dir / "experience_core.db")
    connection.row_factory = sqlite3.Row
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    decisions = connection.execute(
        "SELECT COUNT(*) FROM knowledge_review_decision WHERE asset_id='k-dup'"
    ).fetchone()[0]
    indexes = {
        r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    connection.close()
    print(
        f"  (c) schema={version} 裁定行数={decisions} 唯一索引={'有' if 'ux_knowledge_review_one_decision' in indexes else '无'}"
    )
    expected_ok = code == 3 and version == 11 and decisions == 2
    print(f"  判定: {'PASS' if expected_ok else 'FAIL'}（期望 exit=3、schema 仍 11、两条证据保留）")
    if not expected_ok:
        raise SystemExit(1)

print("\n=== P2-2 回归：简介 8 KiB 预算 ===")
with temp_work_dir() as w:
    profile_dir = str(Path(w) / "lib")
    cli(["store", "init", "--data-dir", profile_dir])
    body = Path(w) / "b.md"
    body.write_text("正文", encoding="utf-8")
    for index in range(12):
        cli(
            [
                "knowledge",
                "submit",
                "--data-dir",
                profile_dir,
                "--json",
                "--asset-id",
                f"p{index:03d}",
                "--partition",
                "personal",
                "--origin",
                "faithful",
                "--title",
                f"p{index:03d}",
                "--summary",
                "A" * 490,
                "--source-name",
                "合成",
                "--body-file",
                str(body),
            ]
        )
    code, out, _ = cli(["knowledge", "profile", "--data-dir", profile_dir, "--json"])
    payload = json.loads(out)
    prof = payload["profile"]
    actual_stdout = len(out.encode("utf-8"))
    print(
        f"  items={len(prof['sections'][0]['items'])} bytes_used={prof['bytes_used']} "
        f"budget={prof['budget_bytes']} actual_stdout={actual_stdout} truncated={prof['truncated']}"
    )
    # 声明值必须等于真实响应：计量与输出共用同一序列化路径。
    declared_matches = prof["bytes_used"] == actual_stdout
    ok = actual_stdout <= PROFILE_MAX_BYTES and declared_matches and prof["truncated"]
    print(
        f"  判定: {'PASS' if ok else 'FAIL'}"
        f"（期望 actual_stdout ≤ {PROFILE_MAX_BYTES}、bytes_used == actual_stdout 且确实截断）"
    )
    if not ok:
        raise SystemExit(1)
