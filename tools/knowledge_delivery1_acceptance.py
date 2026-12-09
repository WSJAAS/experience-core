"""交付一验收：可靠更新与来源追溯的真实 CLI 闭环（仅合成资料）。

对应 [共享记忆更新项目书](../../docs/plans/KNOWLEDGE_EVOLUTION.md) §2「完成依据」六行。
每一步都经**真实入口**（``experience_core.cli.main``）执行，读回结果并断言，而不是
直接调用内部函数——本项要证明的正是「经共享 CLI 可读回正式版本、候选、来源与历史」。

序列：

    读正式全文 → 形成完整候选与差异 → 提交／待审 → 读回来源与历史
    → 来源撤回后受影响引用可发现且不再作为当前依据 → 备份恢复后一致

另核对：只提交增量被拒、无依据的删除被拒、长期约束未被静默丢弃、
修复方自测不被表述成独立验收、待审不抢占正式 current。

运行：
    &\\.\\.venv\\Scripts\\python.exe tools/knowledge_delivery1_acceptance.py
退出码 0 表示验收全部通过；1 表示存在失败项。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from experience_core.application.backup import BackupService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import main

_DIRECTORY_MODE = 0o755

# 合成材料：含必须保留项、否定、单位与适用范围，使「长期约束是否仍在」可核对。
BASE_BODY = (
    "用户偏好走地铁二号线通勤。\n"
    "重要：必须保留原始记录，不要删除历史版本。\n"
    "单程大约 30 分钟。\n"
    "不要在下雨天骑共享单车。\n"
    "适用范围：仅限工作日。\n"
)


@contextmanager
def scratch_directory() -> Iterator[Path]:
    """提供一个空的临时工作目录，退出时尽力清理。"""
    root = Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    work_dir = root / f"ec-delivery1-{uuid.uuid4().hex[:12]}"
    os.mkdir(work_dir, _DIRECTORY_MODE)
    try:
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def as_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError(f"期望 JSON 对象，实际得到 {type(value).__name__}")
    return value


def as_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise AssertionError(f"期望 JSON 数组，实际得到 {type(value).__name__}")
    return value


def as_text(value: object) -> str:
    if not isinstance(value, str):
        raise AssertionError(f"期望 JSON 字符串，实际得到 {type(value).__name__}")
    return value


def as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssertionError(f"期望 JSON 整数，实际得到 {type(value).__name__}")
    return value


def error_code(payload: dict[str, object]) -> str:
    return as_text(as_object(payload["error"])["code"])


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


class Recorder:
    """记录每一步的实际调用与结果，供验证记录引用。"""

    def __init__(self) -> None:
        self.steps: list[tuple[str, int, dict[str, object]]] = []

    def call(self, label: str, argv: list[str]) -> tuple[int, dict[str, object]]:
        out, err = io.StringIO(), io.StringIO()
        try:
            with (
                redirect_stdout(out),
                redirect_stderr(err),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                code = main(argv)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 2
        text = out.getvalue().strip()
        payload: dict[str, object] = {}
        if text:
            try:
                payload = as_object(json.loads(text))
            except json.JSONDecodeError:
                payload = {"raw": text}
        self.steps.append((label, code, payload))
        marker = "OK " if code == 0 else "ERR"
        print(f"[{marker}] {label}  (exit {code})")
        return code, payload

    def dump(self) -> None:
        print("\n" + "=" * 72)
        print("完整调用记录（label / exit code / 关键结果）")
        print("=" * 72)
        for label, code, payload in self.steps:
            if payload.get("ok") is False:
                summary: object = payload.get("error")
            elif "candidate" in payload:
                candidate = as_object(payload["candidate"])
                summary = {
                    "base_revision": candidate["base_revision"],
                    "counts": candidate["counts"],
                    "preserved": len(as_list(candidate["preserved_items"])),
                    "changed": len(as_list(candidate["changed_items"])),
                }
            elif "formal" in payload:
                formal = as_object(payload["formal"])
                summary = {"revision": formal["revision"], "len": len(as_text(formal["body"]))}
            elif "submit" in payload:
                submit = as_object(payload["submit"])
                summary = {
                    "revision": submit["revision"],
                    "requires_review": submit["requires_review"],
                    "status": submit["status"],
                }
            elif "sources" in payload:
                summary = [
                    {
                        "role": as_object(row)["role"],
                        "recorded": as_object(row)["role_recorded"],
                        "evidence_state": as_object(row)["evidence_state"],
                    }
                    for row in as_list(as_object(payload["sources"])["items"])
                ]
            elif "affected" in payload:
                summary = [
                    {
                        "asset_id": as_object(row)["asset_id"],
                        "revision": as_object(row)["revision"],
                        "evidence_state": as_object(row)["evidence_state"],
                    }
                    for row in as_list(payload["affected"])
                ]
            elif "index" in payload:
                summary = [
                    {
                        "asset_id": as_object(row)["asset_id"],
                        "revision": as_object(row)["revision"],
                        "evidence_state": as_object(row)["evidence_state"],
                    }
                    for row in as_list(as_object(payload["index"])["items"])
                ]
            elif "history" in payload:
                summary = [
                    as_text(as_object(event)["action"]) for event in as_list(payload["history"])
                ]
            elif "pending" in payload:
                summary = [
                    {
                        "asset_id": as_object(row)["asset_id"],
                        "revision": as_object(row)["revision"],
                    }
                    for row in as_list(payload["pending"])
                ]
            else:
                summary = {k: v for k, v in payload.items() if k not in {"ok", "contract_version"}}
            print(f"  {label:<52} exit={code}  {json.dumps(summary, ensure_ascii=False)}")


class Case:
    """收集断言结果；失败只记录不中断，跑完再统一汇报。"""

    def __init__(self) -> None:
        self.failures: list[str] = []

    def expect(self, label: str, condition: bool, detail: str = "") -> None:
        print(f"    {'PASS' if condition else 'FAIL'}  {label}{(' — ' + detail) if detail else ''}")
        if not condition:
            self.failures.append(label)


def _run(case: Case, recorder: Recorder, work: Path, data_dir: Path) -> None:
    base = ["--data-dir", str(data_dir), "--json"]
    recorder.call("store init", ["store", "init", "--data-dir", str(data_dir)])

    print("\n--- 1. 建立正式版（含必须保留项、否定、单位、适用范围）---")
    body1 = write(work / "r1.md", BASE_BODY)
    _, first = recorder.call(
        "submit k-commute r1",
        [
            "knowledge",
            "submit",
            *base,
            "--asset-id",
            "k-commute",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "通勤偏好",
            "--summary",
            "合成通勤偏好",
            "--source-name",
            "合成材料 A",
            "--assertion-basis",
            "user_direct",
            "--verification-scope",
            "本机合成验证",
            "--body-file",
            str(body1),
        ],
    )
    submit1 = as_object(first["submit"])
    case.expect("忠实无冲突内容直接入库", submit1["requires_review"] is False, str(submit1))

    print("\n--- 2. 读正式全文（组装候选的基准）---")
    _, formal_payload = recorder.call(
        "formal-text k-commute", ["knowledge", "formal-text", *base, "--asset-id", "k-commute"]
    )
    formal = as_object(formal_payload["formal"])
    case.expect("正式全文可读且带修订号", as_int(formal["revision"]) == 1, str(formal["revision"]))
    case.expect("正式全文同时返回最新修订号", as_int(formal["latest_revision"]) == 1)
    case.expect("正式全文与提交内容一致", as_text(formal["body"]) == BASE_BODY)

    print("\n--- 3. 【完成依据 1】只新增近期结果，长期约束必须保留 ---")
    candidate_r2 = BASE_BODY + "补充：本周五提前到 08:10 出门。\n"
    body2 = write(work / "r2.md", candidate_r2)
    changes2 = write(
        work / "changes2.json",
        json.dumps(
            [
                {
                    "kind": "added",
                    "anchor": "",
                    "replacement": "补充：本周五提前到 08:10 出门。",
                    "basis": "合成材料 B 的近期安排",
                }
            ],
            ensure_ascii=False,
        ),
    )
    _, assembled = recorder.call(
        "assemble-candidate k-commute",
        [
            "knowledge",
            "assemble-candidate",
            *base,
            "--asset-id",
            "k-commute",
            "--body-file",
            str(body2),
            "--changes-file",
            str(changes2),
            "--expected-revision",
            "1",
        ],
    )
    candidate = as_object(assembled["candidate"])
    preserved = {as_text(as_object(item)["text"]) for item in as_list(candidate["preserved_items"])}
    case.expect("组装基准为正式修订 r1", as_int(candidate["base_revision"]) == 1)
    case.expect(
        "长期约束逐项仍在（必须保留项）",
        any("必须保留" in text for text in preserved),
        str(sorted(preserved)),
    )
    case.expect(
        "长期约束逐项仍在（否定条件）",
        any("不要" in text for text in preserved),
        str(sorted(preserved)),
    )
    case.expect(
        "长期约束逐项仍在（适用范围）",
        any("适用范围" in text for text in preserved),
        str(sorted(preserved)),
    )
    changed = {as_text(as_object(item)["text"]) for item in as_list(candidate["changed_items"])}
    case.expect("无长期约束被改动", changed == set(), str(sorted(changed)))

    print("\n--- 3b. 只提交增量必须被拒（不能绕过候选组装）---")
    increment = write(work / "increment.md", "补充：本周五提前到 08:10 出门。\n")
    code, payload = recorder.call(
        "assemble-candidate（只给增量）",
        [
            "knowledge",
            "assemble-candidate",
            *base,
            "--asset-id",
            "k-commute",
            "--body-file",
            str(increment),
            "--changes-file",
            str(changes2),
        ],
    )
    case.expect(
        "只给增量返回结构化 INVALID_INPUT",
        code != 0 and error_code(payload) == "INVALID_INPUT",
        str(payload.get("error")),
    )
    case.expect(
        "错误说明未声明的删除",
        "删除" in as_text(as_object(payload["error"])["message"]),
        as_text(as_object(payload["error"])["message"])[:80],
    )

    print("\n--- 4. 提交候选并读回来源（证据角色）---")
    _, submitted2 = recorder.call(
        "submit k-commute r2（待审）",
        [
            "knowledge",
            "submit",
            *base,
            "--asset-id",
            "k-commute",
            "--partition",
            "personal",
            "--origin",
            "inference",
            "--title",
            "通勤偏好（补充）",
            "--summary",
            "补充周五安排",
            "--source-name",
            "合成材料 B",
            "--assertion-basis",
            "ai_inference",
            "--expected-revision",
            "1",
            "--expected-formal-revision",
            str(formal["revision"]),
            "--changes-file",
            str(changes2),
            "--body-file",
            str(body2),
        ],
    )
    submit2 = as_object(submitted2["submit"])
    case.expect("新推断进入待审", submit2["requires_review"] is True, str(submit2))
    pending_revision = as_int(submit2["revision"])

    _, sources_payload = recorder.call(
        "sources k-commute r1",
        ["knowledge", "sources", *base, "--asset-id", "k-commute", "--revision", "1"],
    )
    rows = [as_object(row) for row in as_list(as_object(sources_payload["sources"])["items"])]
    case.expect("来源可追溯并带证据角色", bool(rows), str(rows))
    case.expect(
        "证据角色区分自身存档与独立证据",
        all(as_text(row["role"]) == "self_archive" for row in rows),
        str([row["role"] for row in rows]),
    )

    print("\n--- 4b. 待审不抢占正式 current ---")
    _, index_payload = recorder.call("search-index（默认）", ["knowledge", "search-index", *base])
    items = [as_object(row) for row in as_list(as_object(index_payload["index"])["items"])]
    commute = [row for row in items if row["asset_id"] == "k-commute"]
    case.expect(
        "索引仍指向正式修订 r1",
        len(commute) == 1 and as_int(commute[0]["revision"]) == 1,
        str(commute),
    )
    _, formal_again = recorder.call(
        "formal-text（待审期间）", ["knowledge", "formal-text", *base, "--asset-id", "k-commute"]
    )
    case.expect(
        "正式全文未被待审覆盖", as_text(as_object(formal_again["formal"])["body"]) == BASE_BODY
    )

    print("\n--- 5. 【完成依据 3】修复方自测不得表述成独立验收 ---")
    code, payload = recorder.call(
        "submit（声明 independent 但不给范围）",
        [
            "knowledge",
            "submit",
            *base,
            "--asset-id",
            "k-selftest",
            "--partition",
            "general",
            "--origin",
            "faithful",
            "--title",
            "自测裁决",
            "--summary",
            "缺少验证范围",
            "--source-name",
            "合成材料 C",
            "--assertion-basis",
            "independent",
            "--body-file",
            str(write(work / "selftest.md", "合成自测内容。\n")),
        ],
    )
    case.expect(
        "独立验证缺范围被拒",
        code != 0 and error_code(payload) == "INVALID_INPUT",
        str(payload.get("error")),
    )

    _, selftest_ok = recorder.call(
        "submit（fixer_selftest + 范围）",
        [
            "knowledge",
            "submit",
            *base,
            "--asset-id",
            "k-selftest",
            "--partition",
            "general",
            "--origin",
            "faithful",
            "--title",
            "自测裁决",
            "--summary",
            "修复方自测范围明确",
            "--source-name",
            "合成材料 C",
            "--assertion-basis",
            "fixer_selftest",
            "--verification-scope",
            "修复方本机 3 项合成检查",
            "--body-file",
            str(work / "selftest.md"),
        ],
    )
    case.expect("自测内容可入库", selftest_ok.get("ok") is True, str(selftest_ok.get("error")))
    _, selftest_body = recorder.call(
        "read-body k-selftest",
        ["knowledge", "read-body", *base, "--asset-id", "k-selftest", "--revision", "1"],
    )
    selftest_row = as_object(selftest_body["body"])
    case.expect(
        "陈述主体与验证范围明确且非 independent",
        as_text(selftest_row["assertion_basis"]) == "fixer_selftest"
        and as_text(selftest_row["verification_scope"]) == "修复方本机 3 项合成检查"
        and as_text(selftest_row["verification_state"]) == "unverified",
        str(
            {
                k: selftest_row[k]
                for k in ("assertion_basis", "verification_scope", "verification_state")
            }
        ),
    )

    print("\n--- 6. 【完成依据 4】更正待审期间原正式版保持；竞争明确 ---")
    corrected = BASE_BODY.replace("单程大约 30 分钟。", "单程大约 45 分钟。")
    changes3 = write(
        work / "changes3.json",
        json.dumps(
            [
                {
                    "kind": "modified",
                    "anchor": "单程大约 30 分钟。",
                    "replacement": "单程大约 45 分钟。",
                    "basis": "合成材料 D 的更正",
                }
            ],
            ensure_ascii=False,
        ),
    )
    code, correction = recorder.call(
        "submit correction（待审）",
        [
            "knowledge",
            "submit",
            *base,
            "--asset-id",
            "k-commute",
            "--partition",
            "personal",
            "--origin",
            "correction",
            "--title",
            "通勤偏好（更正）",
            "--summary",
            "单程改为 45 分钟",
            "--source-name",
            "合成材料 D",
            "--expected-revision",
            str(pending_revision),
            "--expected-formal-revision",
            "1",
            "--supersedes-revision",
            "1",
            "--changes-file",
            str(changes3),
            "--body-file",
            str(write(work / "r3.md", corrected)),
        ],
    )
    case.expect("更正提交成功", code == 0, str(correction.get("error")))
    correction_submit = as_object(correction["submit"])
    case.expect(
        "更正必然待审", correction_submit["requires_review"] is True, str(correction_submit)
    )

    _, stale = recorder.call(
        "assemble-candidate（基于过期基准 r99）",
        [
            "knowledge",
            "assemble-candidate",
            *base,
            "--asset-id",
            "k-commute",
            "--body-file",
            str(write(work / "r4.md", corrected + "又一改动。\n")),
            "--changes-file",
            str(changes3),
            "--expected-revision",
            "99",
        ],
    )
    case.expect(
        "过期基准明确报冲突",
        as_text(as_object(stale["error"])["code"]) == "REVISION_CONFLICT",
        str(stale.get("error")),
    )

    print("\n--- 7. 【完成依据 5】来源撤回：受影响引用可发现，不再作为当前依据 ---")
    code, invalidated = recorder.call(
        "invalidate-source（合成材料 A 撤回）",
        [
            "knowledge",
            "invalidate-source",
            *base,
            "--source-id",
            "knowledge-source-k-commute",
            "--source-version",
            "1",
            "--reason",
            "合成材料 A 已被作者撤回",
        ],
    )
    case.expect(
        "来源撤回成功", code == 0 and invalidated.get("status") == "applied", str(invalidated)
    )

    _, affected_payload = recorder.call(
        "affected --source-version 1",
        [
            "knowledge",
            "affected",
            *base,
            "--source-id",
            "knowledge-source-k-commute",
            "--source-version",
            "1",
        ],
    )
    affected = [as_object(row) for row in as_list(affected_payload["affected"])]
    affected_revisions = sorted(as_int(row["revision"]) for row in affected)
    case.expect(
        "受影响修订可发现（含待审提案）",
        affected_revisions == [1, pending_revision, as_int(correction_submit["revision"])],
        str(affected_revisions),
    )
    case.expect(
        "受影响引用标记为 invalidated",
        all(as_text(row["evidence_state"]) == "invalidated" for row in affected),
        str([row["evidence_state"] for row in affected]),
    )

    _, index_after = recorder.call("search-index（撤回后）", ["knowledge", "search-index", *base])
    after_items = [as_object(row) for row in as_list(as_object(index_after["index"])["items"])]
    after_commute = [row for row in after_items if row["asset_id"] == "k-commute"]
    case.expect(
        "撤回后不再作为当前有效依据",
        not after_commute,
        str(after_commute),
    )

    _, history_index = recorder.call(
        "search-index（显式包含失效）",
        ["knowledge", "search-index", *base, "--include-invalidated"],
    )
    invalidated_items = [
        as_object(row) for row in as_list(as_object(history_index["index"])["items"])
    ]
    invalidated_commute = [row for row in invalidated_items if row["asset_id"] == "k-commute"]
    case.expect(
        "显式失效回查保留来源标记",
        len(invalidated_commute) == 1
        and as_text(invalidated_commute[0]["evidence_state"]) == "invalidated",
        str(invalidated_commute),
    )

    _, history_payload = recorder.call(
        "history k-commute", ["knowledge", "history", *base, "--asset-id", "k-commute"]
    )
    actions = [as_text(as_object(event)["action"]) for event in as_list(history_payload["history"])]
    case.expect(
        "资产历史可查到来源撤回事件",
        "knowledge.source.invalidate" in actions,
        str(actions),
    )

    _, body_after = recorder.call(
        "read-body k-commute r1（历史仍可回查）",
        ["knowledge", "read-body", *base, "--asset-id", "k-commute", "--revision", "1"],
    )
    body_row = as_object(body_after["body"])
    case.expect("撤回不删除历史正文", as_text(body_row["body"]) == BASE_BODY)
    case.expect(
        "正文读取带失效标记",
        as_text(body_row["evidence_state"]) == "invalidated",
        str(body_row["evidence_state"]),
    )

    print("\n--- 8. 【完成依据 6】同键重试复用，随后备份恢复一致 ---")
    idem_body = write(work / "idem.md", "合成幂等正文。\n")
    idem_argv = [
        "knowledge",
        "submit",
        *base,
        "--asset-id",
        "k-idem",
        "--partition",
        "general",
        "--origin",
        "faithful",
        "--title",
        "幂等试验",
        "--summary",
        "同键重试只写一次",
        "--source-name",
        "合成材料 E",
        "--body-file",
        str(idem_body),
        "--idempotency-key",
        "delivery1-idem",
    ]
    _, idem_first = recorder.call("submit k-idem（首次）", list(idem_argv))
    _, idem_second = recorder.call("submit k-idem（同键同载荷重提）", list(idem_argv))
    first_submit = as_object(idem_first["submit"])
    second_submit = as_object(idem_second["submit"])
    case.expect("首次为 applied", as_text(first_submit["status"]) == "applied", str(first_submit))
    case.expect("重提为 reused", as_text(second_submit["status"]) == "reused", str(second_submit))
    case.expect(
        "两次引用同一修订",
        as_int(first_submit["revision"]) == as_int(second_submit["revision"]),
        f"{first_submit['revision']} vs {second_submit['revision']}",
    )

    backup_dir = work / "backup"
    restore_dir = work / "restored"
    storage = StorageService(StoragePaths(data_dir=data_dir))
    manifest = BackupService(storage).create_backup(backup_dir)
    report = BackupService(storage).restore_backup(backup_dir, restore_dir)
    print(f"    备份 schema={manifest.schema_version} 原文文件={manifest.text_files}")
    print(f"    恢复 schema={report.schema_version} 一致={report.is_consistent}")
    case.expect("备份恢复报告一致", report.is_consistent)

    restored_base = ["--data-dir", str(restore_dir), "--json"]
    _, restored_index = recorder.call(
        "search-index（恢复目录）", ["knowledge", "search-index", *restored_base]
    )
    restored_items = [
        as_object(row) for row in as_list(as_object(restored_index["index"])["items"])
    ]
    restored_commute = [row for row in restored_items if row["asset_id"] == "k-commute"]
    case.expect(
        "恢复后失效状态一致",
        not restored_commute,
        str(restored_commute),
    )
    _, restored_pending = recorder.call(
        "list-pending（恢复目录）", ["knowledge", "list-pending", *restored_base]
    )
    restored_pending_ids = {
        (as_text(as_object(row)["asset_id"]), as_int(as_object(row)["revision"]))
        for row in as_list(restored_pending["pending"])
    }
    case.expect(
        "恢复后待审候选仍在",
        ("k-commute", pending_revision) in restored_pending_ids,
        str(sorted(restored_pending_ids)),
    )
    _, restored_body = recorder.call(
        "read-body（恢复目录）",
        [
            "knowledge",
            "read-body",
            *restored_base,
            "--asset-id",
            "k-commute",
            "--revision",
            "1",
        ],
    )
    case.expect("恢复后正文一致", as_text(as_object(restored_body["body"])["body"]) == BASE_BODY)
    case.expect(
        "恢复后历史正文仍带失效标记",
        as_text(as_object(restored_body["body"])["evidence_state"]) == "invalidated",
    )


def main_() -> int:
    case = Case()
    recorder = Recorder()
    with scratch_directory() as work:
        _run(case, recorder, work, work / "shared-knowledge")
        recorder.dump()

    print("\n" + "=" * 72)
    if case.failures:
        print(f"验收未通过：{len(case.failures)} 项失败")
        for item in case.failures:
            print(f"  - {item}")
        return 1
    print("验收全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_())
