"""按 Codex 报告的原始复现步骤，在**修复后**的代码上逐项重放（非交付物）。

用途：独立复核，不依赖我自己的回归用例措辞。每项都用 Codex 描述的调用顺序与数据形状，
断言「修复后」的实际表现。并发项重复多次运行，因为它是时序相关的。
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, ".")
sys.path.insert(0, "src")

from tests.support.temp_dirs import temp_work_dir

from experience_core.application.knowledge import KnowledgeService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import main
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.knowledge import (
    INDEX_MAX_BYTES,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
)
from experience_core.domain.storage import CandidateChangeKind
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import ExperienceCoreError

NOW = "2026-09-21T00:00:00+00:00"
RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{('  — ' + detail) if detail else ''}")


def cli(args: list[str]) -> tuple[int, str]:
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
    return code, out.getvalue().strip()


def ctx(*caps: Capability) -> WriteContext:
    return WriteContext("local-user", frozenset(caps), "t")


def seed(data_dir: Path) -> KnowledgeService:
    service = StorageService(StoragePaths(data_dir=data_dir))
    service.initialize(now=NOW)
    return KnowledgeService(service)


def submit(
    k: KnowledgeService,
    aid: str,
    origin: KnowledgeOrigin,
    body: str,
    expected: int | None = None,
    supersedes: int | None = None,
    scope: str | None = None,
) -> None:
    """保留原复现顺序；已有正文更新按当前契约明确声明全文更正。"""
    changes: tuple[CandidateChange, ...] = ()
    if expected is not None:
        formal = k.formal_text(aid)
        if formal is not None and formal[1] != body:
            changes = (
                CandidateChange(
                    kind=CandidateChangeKind.MODIFIED,
                    anchor=formal[1],
                    replacement=body,
                    basis="本次合成复现明确更正全文",
                ),
            )
    k.submit(
        context=ctx(Capability.WRITE, Capability.INGEST),
        key=IdempotencyKey("local-user", "knowledge.submit", scope or f"s-{body}"),
        asset_id=aid,
        partition=KnowledgePartition.PERSONAL,
        origin=origin,
        metadata=KnowledgeMetadata(title=body, summary=body),
        body=body,
        source_display_name="synthetic",
        expected_revision=expected,
        supersedes_revision=supersedes,
        changes=changes,
        now=NOW,
    )


# ---- S1：Codex 的原始 CLI 顺序 ----
print("=== S1 复现：retire → 原样重试 → restore → 再次 retire ===")
with temp_work_dir() as w:
    d = str(Path(w) / "lib")
    cli(["store", "init", "--data-dir", d])
    body = Path(w) / "b.md"
    body.write_text("合成正文", encoding="utf-8")
    cli(
        [
            "knowledge",
            "submit",
            "--data-dir",
            d,
            "--json",
            "--asset-id",
            "cx-review",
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
        ]
    )

    def state() -> str:
        _, out = cli(
            [
                "knowledge",
                "search-index",
                "--data-dir",
                d,
                "--json",
                "--include-retired",
                "--limit",
                "50",
            ]
        )
        items = json.loads(out)["index"]["items"]
        return next((i["state"] for i in items if i["asset_id"] == "cx-review"), "(无)")

    seq = []
    for cmd in ("retire", "retire", "restore", "retire"):
        code, out = cli(["knowledge", cmd, "--data-dir", d, "--json", "--asset-id", "cx-review"])
        payload = json.loads(out) if out else {}
        seq.append((cmd, code, payload.get("status") or payload.get("error", {}).get("code")))
    print(f"    序列: {seq}")
    print(f"    最终状态: {state()}")
    record("S1 再次停用真的生效", state() == "retired", f"实际 {state()}")
    record("S1 三次都返回 applied", all(s == "applied" for _, _, s in seq), str(seq))

# ---- S2：Codex 的显式幂等键重试 ----
print("\n=== S2 复现：批准后同键原样重发 ===")
with temp_work_dir() as w:
    k = seed(Path(w) / "d")
    submit(k, "k", KnowledgeOrigin.FAITHFUL, "正式内容")
    submit(k, "k", KnowledgeOrigin.INFERENCE, "候选内容", expected=1, scope="p")
    cand = k.pending()[0].revision
    key = IdempotencyKey("local-user", "knowledge.review", "cx-review-r2")
    first = k.review(
        context=ctx(Capability.WRITE, Capability.REVIEW),
        key=key,
        asset_id="k",
        revision=cand,
        decision=ReviewDecision.APPROVED,
        reason="批准",
        now=NOW,
    )
    try:
        second = k.review(
            context=ctx(Capability.WRITE, Capability.REVIEW),
            key=key,
            asset_id="k",
            revision=cand,
            decision=ReviewDecision.APPROVED,
            reason="批准",
            now=NOW,
        )
        status = second.outcome.status.value
        detail = f"首次 {first.outcome.status.value} / 重发 {status}"
        record("S2 同键重发复用而非报错", status == "reused", detail)
    except ExperienceCoreError as exc:
        record("S2 同键重发复用而非报错", False, f"报错 {exc.code.value}")

# ---- S3：Codex 的并发相反裁定（多次运行，时序相关）----
print("\n=== S3 复现：并发批准与驳回（重复 6 次）===")
s3_ok = 0
s3_detail: list[str] = []
for round_index in range(6):
    with temp_work_dir() as w:
        data_dir = Path(w) / "d"
        k = seed(data_dir)
        submit(k, "cx-race", KnowledgeOrigin.FAITHFUL, "正式内容")
        submit(k, "cx-race", KnowledgeOrigin.INFERENCE, "候选", expected=1, scope=f"p{round_index}")
        cand = k.pending()[0].revision
        barrier = threading.Barrier(2)

        def run(
            decision: ReviewDecision,
            *,
            revision: int = cand,
            index: int = round_index,
            shared_barrier: threading.Barrier = barrier,
            target: Path = data_dir,
        ) -> None:
            """在一个新服务实例上提交相反裁定。

            可变值一律做成带默认值的仅关键字参数，使每次循环的线程绑定**当轮**的值：
            闭包直接引用外层循环变量时，所有线程可能读到最后一轮的值（B023），
            那样并发实验就测不到预期的对象。
            """
            local = KnowledgeService(StorageService(StoragePaths(data_dir=target)))
            try:
                shared_barrier.wait(timeout=5)
                local.review(
                    context=ctx(Capability.WRITE, Capability.REVIEW),
                    key=IdempotencyKey(
                        "local-user", "knowledge.review", f"r{index}-{decision.value}"
                    ),
                    asset_id="cx-race",
                    revision=revision,
                    decision=decision,
                    reason=f"并发 {decision.value}",
                    now=NOW,
                )
            except (ExperienceCoreError, sqlite3.Error):
                pass

        threads = [
            threading.Thread(target=run, args=(choice,))
            for choice in (ReviewDecision.APPROVED, ReviewDecision.REJECTED)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        with k.storage.open() as connection:
            rows = connection.raw.execute(
                "SELECT decision FROM knowledge_review_decision "
                "WHERE asset_id='cx-race' AND revision=?",
                (cand,),
            ).fetchall()
        kinds = sorted(str(r[0]) for r in rows)
        s3_detail.append(str(kinds))
        if len(kinds) <= 1:
            s3_ok += 1
print(f"    每轮裁定记录: {s3_detail}")
record("S3 六轮并发均至多一条裁定", s3_ok == 6, f"{s3_ok}/6")

# ---- R1：Codex 的多提案场景 ----
print("\n=== R1 复现：同一知识两个待审提案 r2、r3 ===")
with temp_work_dir() as w:
    d = str(Path(w) / "lib")
    cli(["store", "init", "--data-dir", d])
    body = Path(w) / "b.md"
    body.write_text("提案正文", encoding="utf-8")
    common = [
        "knowledge",
        "submit",
        "--data-dir",
        d,
        "--json",
        "--partition",
        "personal",
        "--source-name",
        "合成",
        "--body-file",
        str(body),
    ]
    cli(
        [
            *common,
            "--asset-id",
            "cx-multi",
            "--origin",
            "faithful",
            "--title",
            "正式版",
            "--summary",
            "正式版",
        ]
    )
    cli(
        [
            *common,
            "--asset-id",
            "cx-multi",
            "--origin",
            "inference",
            "--title",
            "提案一",
            "--summary",
            "提案一",
            "--expected-revision",
            "1",
        ]
    )
    cli(
        [
            *common,
            "--asset-id",
            "cx-multi",
            "--origin",
            "inference",
            "--title",
            "提案二",
            "--summary",
            "提案二",
            "--expected-revision",
            "2",
        ]
    )
    _, out = cli(["knowledge", "list-pending", "--data-dir", d, "--json"])
    pend = sorted(i["revision"] for i in json.loads(out)["pending"] if i["asset_id"] == "cx-multi")
    print(f"    待审可见修订: {pend}")
    record("R1 两个提案都可见", pend == [2, 3], str(pend))
    code, out = cli(
        [
            "knowledge",
            "review",
            "--data-dir",
            d,
            "--json",
            "--asset-id",
            "cx-multi",
            "--revision",
            "2",
            "--decision",
            "approved",
            "--reason",
            "批准较早提案",
        ]
    )
    ok = code == 0
    print(f"    批准 r2 exit={code}")
    record("R1 较早提案可批准", ok, out[:120] if not ok else "")

# ---- R2：简介范围与标记 ----
print("\n=== R2 复现：简介是否混入 general、是否带标记 ===")
with temp_work_dir() as w:
    d = str(Path(w) / "lib")
    cli(["store", "init", "--data-dir", d])
    body = Path(w) / "b.md"
    body.write_text("正文", encoding="utf-8")
    for aid, part, title in (
        ("cx-personal", "personal", "通勤偏好"),
        ("cx-general", "general", "工作树技巧"),
    ):
        cli(
            [
                "knowledge",
                "submit",
                "--data-dir",
                d,
                "--json",
                "--asset-id",
                aid,
                "--partition",
                part,
                "--origin",
                "faithful",
                "--title",
                title,
                "--summary",
                title,
                "--source-name",
                "合成",
                "--body-file",
                str(body),
            ]
        )
    _, out = cli(["knowledge", "profile", "--data-dir", d, "--json"])
    prof = json.loads(out)["profile"]
    parts = [s["partition"] for s in prof["sections"]]
    ids = [i["asset_id"] for s in prof["sections"] for i in s["items"]]
    first = prof["sections"][0]["items"][0]
    print(f"    分区: {parts}  条目: {ids}")
    record("R2 默认不含 general", parts == ["personal"] and "cx-general" not in ids, str(parts))
    record(
        "R2 保留验证与陈述类型",
        first.get("verification_state") == "unverified" and first.get("statement_type") == "fact",
        f"{first.get('verification_state')}/{first.get('statement_type')}",
    )

# ---- R3：Codex 的 10 条 460 字摘要 ----
print("\n=== R3 复现：10 条 460 字 ASCII 摘要的实际序列化体积 ===")
with temp_work_dir() as w:
    d = str(Path(w) / "lib")
    cli(["store", "init", "--data-dir", d])
    body = Path(w) / "b.md"
    body.write_text("正文", encoding="utf-8")
    for i in range(10):
        cli(
            [
                "knowledge",
                "submit",
                "--data-dir",
                d,
                "--json",
                "--asset-id",
                f"k{i}",
                "--partition",
                "personal",
                "--origin",
                "faithful",
                "--title",
                f"T{i}",
                "--summary",
                "A" * 460,
                "--source-name",
                "合成",
                "--body-file",
                str(body),
            ]
        )
    _, out = cli(["knowledge", "search-index", "--data-dir", d, "--json"])
    actual = len(out.encode("utf-8"))
    declared = json.loads(out)["index"]["bytes_used"]
    print(f"    实际 {actual} / 声明 {declared} / 上限 {INDEX_MAX_BYTES}")
    record("R3 实际不超声明上限", actual <= INDEX_MAX_BYTES, f"{actual}")
    record("R3 声明值与实际一致（差额 ≤3）", abs(actual - declared) <= 3, f"差 {actual - declared}")

# ---- C1：Codex 的非法分区参数 ----
print("\n=== C1 复现：search-index --json --partition unknown ===")
with temp_work_dir() as w:
    d = str(Path(w) / "lib")
    cli(["store", "init", "--data-dir", d])
    code, out = cli(
        ["knowledge", "search-index", "--data-dir", d, "--json", "--partition", "unknown"]
    )
    print(f"    exit={code} stdout={out[:150]!r}")
    ok = False
    try:
        parsed = json.loads(out)
        ok = parsed.get("ok") is False and parsed["error"]["code"] == "INVALID_INPUT"
    except (json.JSONDecodeError, KeyError, TypeError):
        ok = False
    record("C1 解析错误返回结构化 JSON", code != 0 and ok, "")

print("\n" + "=" * 72)
failed = [name for name, ok, _ in RESULTS if not ok]
print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
for name in failed:
    print(f"  - {name}")
sys.exit(1 if failed else 0)
