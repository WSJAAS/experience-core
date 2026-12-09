"""固定合成样本的中文检索与去重 CLI 评估；不调用模型或正式知识库。

问答基线经原 search-index 查询标题、摘要、标签；去重基线复用原提交消费者调用的
find_duplicate_candidates，将选定文本作为旧 summary 参数（只匹配标题／摘要）。
增强查询均经真实 recall / match-duplicates 入口。两项分别计算目标在前五项的位置、
禁配、无答案、实际引用及 JSON／上下文体积；不据此声称通过真实语义模型验证。

运行：python tools/knowledge_retrieval_acceptance.py [--output metrics.json]
退出码 0 表示增强结果达到冻结 gold 的目标且引用／预算核对通过。
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import SourceRepository
from experience_core.application.knowledge import KnowledgeService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import WriteCoordinator
from experience_core.cli import main
from experience_core.domain.evidence import EvidenceCitationInput
from experience_core.domain.knowledge import (
    INDEX_MAX_BYTES,
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
)
from experience_core.domain.storage import AssertionBasis, EvidenceRole
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.validation import compute_fingerprint

_GOLD = Path(__file__).resolve().parents[1] / "tests/fixtures/knowledge_retrieval_gold.json"
_IMPORTED = "2026-10-04T09:10:00+08:00"
_LIMIT = 5


def obj(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError("期望 JSON 对象")
    return value


def rows(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise AssertionError("期望 JSON 对象数组")
    return [obj(item) for item in value]


def text(value: object) -> str:
    if not isinstance(value, str):
        raise AssertionError("期望 JSON 字符串")
    return value


def strings(value: object) -> list[str]:
    if not isinstance(value, list):
        raise AssertionError("期望 JSON 字符串数组")
    return [text(item) for item in value]


def integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssertionError("期望 JSON 整数")
    return value


def optional_text(value: object) -> str | None:
    return None if value is None else text(value)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def json_bytes(value: dict[str, object]) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


@contextmanager
def scratch() -> Iterator[Path]:
    temp_root = Path(tempfile.gettempdir()).resolve()
    work = (temp_root / f"ec-retrieval-{uuid4().hex}").resolve()
    require(work.parent == temp_root, "合成目录必须位于系统临时根下")
    work.mkdir(mode=0o755)
    try:
        yield work
    finally:
        try:
            shutil.rmtree(work)
        except OSError as exc:
            print(f"合成临时目录清理失败，已保留：{work}（{exc}）", file=sys.stderr)


@dataclass(frozen=True, slots=True)
class CliResult:
    code: int
    payload: dict[str, object]
    actual_bytes: int


def cli(storage: StorageService, command: str, args: list[str]) -> CliResult:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(
            ["knowledge", command, "--data-dir", str(storage.paths.data_dir), "--json", *args]
        )
    raw = out.getvalue().strip()
    return CliResult(code, obj(json.loads(raw)), len(raw.encode("utf-8")))


def seed(storage: StorageService, materials: list[dict[str, object]]) -> None:
    storage.initialize(now=_IMPORTED)
    context = WriteContext(
        "local-user", frozenset({Capability.WRITE, Capability.INGEST}), "gold-seed"
    )
    writer, knowledge = WriteCoordinator(storage), KnowledgeService(storage)
    for material in materials:
        asset_id, body = text(material["id"]), text(material["body"])
        source_id = f"gold-source-{asset_id}"
        imported_at = text(material.get("imported_at", _IMPORTED))
        outcome = writer.register_source(
            context=context,
            key=IdempotencyKey("local-user", "source.register", source_id),
            source_id=source_id,
            display_name=f"固定合成材料 {asset_id}",
            payload=body.encode("utf-8"),
            occurred_at=optional_text(material.get("occurred_at")),
            mentioned_at=optional_text(material.get("mentioned_at")),
            now=imported_at,
        )
        result = knowledge.submit(
            context=context,
            key=IdempotencyKey("local-user", "knowledge.submit", asset_id),
            asset_id=asset_id,
            partition=KnowledgePartition(text(material.get("partition", "general"))),
            origin=KnowledgeOrigin.FAITHFUL,
            metadata=KnowledgeMetadata(
                title=text(material["title"]),
                summary=text(material["summary"]),
                tags=tuple(strings(material["tags"])),
            ),
            body=body,
            source_display_name=f"合成正文存档 {asset_id}",
            evidence_roles=(
                EvidenceRoleRecordInput(source_id, outcome.revision, EvidenceRole.PRIMARY),
            ),
            citations=(
                EvidenceCitationInput(source_id, outcome.revision, 0, len(body), 0, len(body)),
            ),
            assertion_basis=AssertionBasis(text(material.get("assertion_basis", "unknown"))),
            verification_scope=optional_text(material.get("verification_scope")),
            now=imported_at,
        )
        require(result.revision == 1 and not result.requires_review, "合成种子必须是正式 r1")


def match_result(case: dict[str, object], returned: list[str]) -> dict[str, object]:
    expected = strings(case["expected"])
    maximum = integer(case.get("max_rank", _LIMIT))
    ranks = {
        asset_id: returned.index(asset_id) + 1 if asset_id in returned else None
        for asset_id in expected
    }
    forbidden = strings(case.get("forbidden", []))
    forbidden_hits = [asset_id for asset_id in returned if asset_id in forbidden]
    missing = [asset_id for asset_id, rank in ranks.items() if rank is None or rank > maximum]
    unsupported = not expected and bool(returned)
    return {
        "expected": expected,
        "expected_ranks": ranks,
        "max_rank": maximum,
        "returned": returned,
        "missing_or_outside_rank": missing,
        "forbidden": forbidden,
        "forbidden_hits": forbidden_hits,
        "unexpected": [asset_id for asset_id in returned if asset_id not in expected],
        "expected_no_answer": not expected,
        "unsupported_answer": unsupported,
        "passed": not missing and not forbidden_hits and not unsupported,
    }


def validate_evidence(storage: StorageService, evidence: list[dict[str, object]]) -> int:
    knowledge = KnowledgeService(storage)
    citation_count = 0
    for item in evidence:
        asset_id, revision = text(item["asset_id"]), integer(item["revision"])
        body = knowledge.read_body(asset_id, revision)
        start, end = integer(item["statement_start"]), integer(item["statement_end"])
        require(0 <= start < end <= len(body.body), f"{asset_id} 摘录范围越界")
        require(text(item["quote"]) == body.body[start:end], f"{asset_id} 摘录与实际修订不符")
        require(revision == 1 and body.published_state == "published", "必须读取合成正式 r1")
        for field, actual in (
            ("published_state", body.published_state),
            ("verification_state", body.verification_state),
            ("assertion_basis", body.assertion_basis),
            ("verification_scope", body.verification_scope),
            ("state", body.state),
        ):
            require(item[field] == actual, f"{asset_id} 丢失实际 {field} 标记")
        require(
            item["evidence_state"] == "current" and not body.has_invalidated_source,
            "依据必须有效",
        )
        citations = rows(item["citations"])
        require(bool(citations), f"{asset_id} 缺少实际结论引用")
        for citation in citations:
            source_id, version = text(citation["source_id"]), integer(citation["source_version"])
            require(
                source_id == f"gold-source-{asset_id}" and version == 1, "引用须指向实际选定材料"
            )
            with storage.open() as connection:
                sources = SourceRepository(connection.raw)
                source = sources.get_source(source_id, version)
                locator = sources.get_source_text(source_id, version)
            source_body = storage.text_store().read_bytes(locator.locator).decode(locator.encoding)
            source_start, source_end = (
                integer(citation["source_start"]),
                integer(citation["source_end"]),
            )
            statement_start = integer(citation["statement_start"])
            statement_end = integer(citation["statement_end"])
            require(0 <= source_start < source_end <= len(source_body), "来源原文范围越界")
            require(start <= statement_start < statement_end <= end, "结论引用超出本次实际摘录")
            require(
                body.body[statement_start:statement_end] == source_body[source_start:source_end],
                "合成结论与源原文不符",
            )
            for time_field, time_value in (
                ("occurred_at", source.occurred_at),
                ("occurred_at_known", source.occurred_at_known),
                ("mentioned_at", source.mentioned_at),
                ("imported_at", source.imported_at),
            ):
                require(citation[time_field] == time_value, f"引用丢失实际 {time_field}")
            require(
                citation["role"] == "primary" and citation["role_recorded"] is True, "材料角色不符"
            )
            require(
                citation["evidence_state"] == "current" and citation["source_state"] == "active",
                "材料依据状态不符",
            )
            citation_count += 1
    return citation_count


def validate_page(
    storage: StorageService, result: CliResult, key: str
) -> tuple[list[dict[str, object]], dict[str, object]]:
    require(
        result.code == 0 and result.payload.get("ok") is True,
        f"CLI 失败：{result.payload.get('error')}",
    )
    page = obj(result.payload[key])
    context = obj(page["context"])
    evidence = rows(context["evidence"])
    actual_context_bytes = json_bytes(context)
    require(integer(page["bytes_used"]) == result.actual_bytes, "整份 JSON 字节声明与实际不符")
    require(integer(page["context_bytes"]) == actual_context_bytes, "上下文字节声明与实际不符")
    require(integer(page["loaded_bytes"]) == actual_context_bytes, "已加载字节未按完整上下文计量")
    require(page["budget_bytes"] == INDEX_MAX_BYTES, "JSON 预算契约不符")
    require(page["context_budget_bytes"] == INDEX_MAX_BYTES, "上下文预算契约不符")
    oversized = page["oversized_item"] is True
    within = result.actual_bytes <= INDEX_MAX_BYTES and actual_context_bytes <= INDEX_MAX_BYTES
    require(
        within or (oversized and page["truncated"] is True and len(evidence) == 1),
        "超预算且未明确单条例外",
    )
    require(not oversized or not within, "单条例外标记与实际大小不符")
    require(page["semantic_attempted"] is False, "评估不能调用语义模型")
    require(page["model_request_bytes"] is None, "未调用模型时模型请求量应未知")
    usage = obj(page["usage"])
    require(
        usage == {"status": "not_called", "input_tokens": None, "output_tokens": None},
        "未知用量不能补成零",
    )
    count = validate_evidence(storage, evidence)
    return evidence, {
        "json_actual_bytes": result.actual_bytes,
        "context_actual_bytes": actual_context_bytes,
        "budget_bytes": INDEX_MAX_BYTES,
        "oversized_item": oversized,
        "quotes_checked": len(evidence),
        "citations_checked": count,
        "requested_mode": page["requested_mode"],
        "effective_mode": page["effective_mode"],
        "fallback_reason": page["fallback_reason"],
        "status": page["status"],
        "unknown_reason": page["unknown_reason"],
        "usage": usage,
        "model_request_bytes": None,
    }


def retrieval_args(case: dict[str, object], *, mode: str | None = None) -> list[str]:
    args = ["--query", text(case["query"]), "--limit", str(_LIMIT), "--candidate-limit", "100"]
    args.extend(["--mode", mode or text(case.get("mode", "local-expanded"))])
    for field in ("partition", "time_field", "time_start", "time_end", "reference_at", "timezone"):
        if field in case:
            args.extend(["--" + field.replace("_", "-"), text(case[field])])
    return args


def enhanced(
    storage: StorageService, case: dict[str, object], command: str, args: list[str]
) -> dict[str, object]:
    errors: list[str] = []
    result = cli(storage, command, args)
    checked: dict[str, object] = {"json_actual_bytes": result.actual_bytes}
    evidence: list[dict[str, object]] = []
    try:
        key = "recall" if command == "recall" else "duplicates"
        evidence = rows(obj(obj(result.payload[key])["context"])["evidence"])
        evidence, checked = validate_page(storage, result, key)
        if command == "match-duplicates":
            require(
                all(item["identity_relation"] == "unknown" for item in evidence),
                "未选定查询来源时不能推定同一经历",
            )
        quotes = "\n".join(text(item["quote"]) for item in evidence)
        require(
            all(term in quotes for term in strings(case.get("quote_contains", []))),
            "摘录遗漏固定否定／范围目标",
        )
        expected = strings(case["expected"])
        require(checked["status"] == ("matched" if expected else "unknown"), "匹配／未知状态不符")
        if "unknown_reason" in case:
            require(checked["unknown_reason"] == case["unknown_reason"], "无答案原因不符")
    except (AssertionError, KeyError, TypeError, ValueError) as exc:
        errors.append(str(exc))
    scored = match_result(case, [text(item["asset_id"]) for item in evidence])
    scored.update(checked)
    scored["errors"] = errors
    scored["passed"] = scored["passed"] is True and not errors
    return scored


def baseline_answer(storage: StorageService, case: dict[str, object]) -> dict[str, object]:
    args = ["--query", text(case["query"]), "--limit", str(_LIMIT)]
    if "partition" in case:
        args.extend(["--partition", text(case["partition"])])
    result = cli(storage, "search-index", args)
    require(result.code == 0, f"基线 search-index 失败：{result.payload.get('error')}")
    page = obj(result.payload["index"])
    items = rows(page["items"])
    require(page["bytes_used"] == result.actual_bytes, "基线 JSON 字节声明与实际不符")
    require(
        result.actual_bytes <= INDEX_MAX_BYTES or (len(items) == 1 and page["truncated"] is True),
        "基线超预算",
    )
    scored = match_result(case, [text(item["asset_id"]) for item in items])
    scored.update(
        {
            "json_actual_bytes": result.actual_bytes,
            "context_actual_bytes": None,
            "context_status": "not_loaded",
        }
    )
    return scored


def baseline_duplicate(storage: StorageService, case: dict[str, object]) -> dict[str, object]:
    with storage.open() as connection:
        candidates = KnowledgeRepository(connection.raw).find_duplicate_candidates(
            partition=KnowledgePartition.GENERAL, summary=text(case["text"]), limit=_LIMIT
        )
    return match_result(case, [candidate.asset_id for candidate in candidates])


def summarize(cases: list[dict[str, object]], key: str) -> dict[str, object]:
    results = [obj(case[key]) for case in cases]
    json_sizes = [
        integer(result["json_actual_bytes"]) for result in results if "json_actual_bytes" in result
    ]
    context_sizes = [
        integer(result["context_actual_bytes"])
        for result in results
        if result.get("context_actual_bytes") is not None
    ]
    expected_total = sum(len(strings(result["expected"])) for result in results)
    found = sum(
        integer(rank) <= _LIMIT
        for result in results
        for rank in obj(result["expected_ranks"]).values()
        if rank is not None
    )
    return {
        "cases": len(results),
        "expected_targets": expected_total,
        "targets_found_at_5": found,
        "recall_at_5": found / expected_total if expected_total else None,
        "forbidden_matches": sum(len(strings(result["forbidden_hits"])) for result in results),
        "unsupported_answers": sum(result["unsupported_answer"] is True for result in results),
        "passed_cases": sum(result["passed"] is True for result in results),
        "no_answer_cases": sum(result["expected_no_answer"] is True for result in results),
        "max_json_bytes": max(json_sizes, default=None),
        "max_context_bytes": max(context_sizes, default=None),
        "quotes_checked": sum(integer(result.get("quotes_checked", 0)) for result in results),
        "citations_checked": sum(integer(result.get("citations_checked", 0)) for result in results),
    }


def fallback_probes(
    storage: StorageService,
    work: Path,
    questions: list[dict[str, object]],
    duplicates: list[dict[str, object]],
) -> list[dict[str, object]]:
    """复用既有目标核对未配置语义通道的真实入口，不加入固定样本指标。"""
    question = next(case for case in questions if case["id"] == "q-literal")
    duplicate = next(case for case in duplicates if case["id"] == "d-exact")
    path = work / "semantic-duplicate.txt"
    path.write_text(text(duplicate["text"]), encoding="utf-8")
    probes: list[dict[str, object]] = [
        {
            "command": "recall",
            "result": enhanced(
                storage, question, "recall", retrieval_args(question, mode="semantic")
            ),
        },
        {
            "command": "match-duplicates",
            "result": enhanced(
                storage,
                duplicate,
                "match-duplicates",
                ["--text-file", str(path), "--partition", "general", "--mode", "semantic"],
            ),
        },
    ]
    for probe in probes:
        result = obj(probe["result"])
        result["passed"] = (
            result["passed"] is True
            and result.get("requested_mode") == "semantic"
            and result.get("effective_mode") == "literal"
            and result.get("fallback_reason") == "semantic_not_configured"
        )
    return probes


def run(gold: dict[str, object], work: Path) -> dict[str, object]:
    materials, questions, duplicates = (
        rows(gold["materials"]),
        rows(gold["questions"]),
        rows(gold["duplicates"]),
    )
    require((len(materials), len(questions), len(duplicates)) == (16, 14, 6), "冻结样本数量不符")
    storage = StorageService(StoragePaths(data_dir=work / "synthetic-data"))
    seed(storage, materials)
    qa_cases: list[dict[str, object]] = []
    duplicate_cases: list[dict[str, object]] = []
    for case in questions:
        qa_cases.append(
            {
                "id": case["id"],
                "input": case["query"],
                "baseline": baseline_answer(storage, case),
                "enhanced": enhanced(storage, case, "recall", retrieval_args(case)),
            }
        )
    for case in duplicates:
        path = work / f"{text(case['id'])}.txt"
        path.write_text(text(case["text"]), encoding="utf-8")
        args = [
            "--text-file",
            str(path),
            "--partition",
            "general",
            "--limit",
            str(_LIMIT),
            "--candidate-limit",
            "100",
        ]
        duplicate_cases.append(
            {
                "id": case["id"],
                "input": case["text"],
                "baseline": baseline_duplicate(storage, case),
                "enhanced": enhanced(storage, case, "match-duplicates", args),
            }
        )
    qa_summary = {key: summarize(qa_cases, key) for key in ("baseline", "enhanced")}
    duplicate_summary = {key: summarize(duplicate_cases, key) for key in ("baseline", "enhanced")}
    probes = fallback_probes(storage, work, questions, duplicates)
    targets = obj(gold["targets"])
    passed = (
        qa_summary["enhanced"]["recall_at_5"] == targets["answer_recall_at_5"]
        and duplicate_summary["enhanced"]["recall_at_5"] == targets["duplicate_recall_at_5"]
        and all(obj(case["enhanced"])["passed"] is True for case in [*qa_cases, *duplicate_cases])
        and sum(
            integer(summary["enhanced"]["forbidden_matches"])
            for summary in (qa_summary, duplicate_summary)
        )
        == targets["forbidden_matches"]
        and sum(
            integer(summary["enhanced"]["unsupported_answers"])
            for summary in (qa_summary, duplicate_summary)
        )
        == targets["unsupported_answers"]
        and all(obj(probe["result"])["passed"] is True for probe in probes)
    )
    return {
        "fixture_version": gold["version"],
        "fixture_commit": "5221ee7",
        "fixture_sha256": compute_fingerprint(_GOLD.read_bytes()),
        "kind": "fixed_synthetic_cli_evaluation",
        "semantic_model_validation": "not_performed",
        "targets": targets,
        "limits": {
            "result_limit": _LIMIT,
            "candidate_limit": 100,
            "json_budget_bytes": INDEX_MAX_BYTES,
            "context_budget_bytes": INDEX_MAX_BYTES,
        },
        "baseline_answer_method": "原 search-index：原 query/partition，标题、摘要和标签字面查询，不提供正文／时间解释",
        "baseline_duplicate_method": "原提交消费者 find_duplicate_candidates：gold 文本作为 summary，前40字符匹配同区标题／摘要；不写探针资产",
        "qa": {"summary": qa_summary, "cases": qa_cases},
        "duplicates": {"summary": duplicate_summary, "cases": duplicate_cases},
        "fallback_probes": probes,
        "usage": {"status": "not_called", "input_tokens": None, "output_tokens": None},
        "model_request_bytes": None,
        "passed": passed,
    }


def main_() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None, help="写入本次实际 JSON 指标")
    args = parser.parse_args()
    gold = obj(json.loads(_GOLD.read_text(encoding="utf-8")))
    with scratch() as work:
        report = run(gold, work)
    for group in ("qa", "duplicates"):
        block = obj(report[group])
        print(f"\n{group}:")
        for case in rows(block["cases"]):
            before, after = obj(case["baseline"]), obj(case["enhanced"])
            print(
                f"  {case['id']}: expected={after['expected']} "
                f"baseline={before['expected_ranks']} enhanced={after['expected_ranks']} "
                f"baseline_forbidden={before['forbidden_hits']} forbidden={after['forbidden_hits']} "
                f"no_answer_expected={after['expected_no_answer']} status={after.get('status')} "
                f"unknown_reason={after.get('unknown_reason')} errors={after['errors']}"
            )
        print(json.dumps(block["summary"], ensure_ascii=False))
    print("\n未配置语义通道的降级入口（单列，不改变固定指标）:")
    for probe in rows(report["fallback_probes"]):
        result = obj(probe["result"])
        print(
            f"  {probe['command']}: {result.get('requested_mode')} -> "
            f"{result.get('effective_mode')} reason={result.get('fallback_reason')} "
            f"ranks={result['expected_ranks']} passed={result['passed']} errors={result['errors']}"
        )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"\n{'PASS' if report['passed'] else 'FAIL'}；usage=not_called/null；语义模型未验证")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main_())
