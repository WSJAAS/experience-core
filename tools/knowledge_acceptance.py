"""节点二集中验收：用同一组合成资料跑完整读写维护闭环（仅合成资料）。

演示序列对应任务书 §「一次集中验收」：

    DSH 从材料提取并入库 → Codex 查简介／索引 → 按需读正文 → 提出冲突修订
    → 用户裁定 → 两边读取一致结果 → 停用后简介与检索不再引用 → 重启和恢复仍一致

另核对：两区过滤、两字中文查询、分页与体积预算、来源可追溯、重复提交。

**两侧都通过同一个 CLI 的同一实现执行**，模拟两个不同 Agent 的调用者。本脚本的输出
是 DSH 侧的回执素材；Codex 侧回执需其自行调用，不能由本脚本代跑——任务书明确
「不能由一边执行两遍再贴两个 Agent 名称」。

本脚本不写 `sys.path`：依赖已由工作树虚拟环境安装，导入路径与 `src/` 中的应用一致，
避免出现「脚本能跑但安装后的 CLI 不能跑」这种假通过。

临时目录按本仓库既有工具脚本的做法自行以 0755 创建：标准库 ``tempfile.mkdtemp()``
固定以 0700 建目录，在本项目的开发沙箱内无法写入；工具脚本也不跨包导入测试夹具
（docs/PYTHON_STYLE.md 第 2 节）。

运行：
    & .\\.venv\\Scripts\\python.exe tools/knowledge_acceptance.py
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

# 新建目录的权限；0755 保证同一沙箱内的写入方都能创建文件。
_DIRECTORY_MODE = 0o755


@contextmanager
def scratch_directory() -> Iterator[Path]:
    """提供一个空的临时工作目录，退出时尽力清理。"""
    root = Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    work_dir = root / f"ec-knowledge-{uuid.uuid4().hex[:12]}"
    os.mkdir(work_dir, _DIRECTORY_MODE)
    try:
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def as_object(value: object) -> dict[str, object]:
    """把 JSON 值收窄为对象；类型不符时直接失败。"""
    if not isinstance(value, dict):
        raise AssertionError(f"期望 JSON 对象，实际得到 {type(value).__name__}")
    return value


def as_list(value: object) -> list[object]:
    """把 JSON 值收窄为列表。"""
    if not isinstance(value, list):
        raise AssertionError(f"期望 JSON 数组，实际得到 {type(value).__name__}")
    return value


def as_text(value: object) -> str:
    """把 JSON 值收窄为字符串。"""
    if not isinstance(value, str):
        raise AssertionError(f"期望 JSON 字符串，实际得到 {type(value).__name__}")
    return value


def as_int(value: object) -> int:
    """把 JSON 值收窄为整数（``bool`` 不算整数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssertionError(f"期望 JSON 整数，实际得到 {type(value).__name__}")
    return value


def items_of(payload: dict[str, object], key: str) -> list[dict[str, object]]:
    """取出 ``payload[key]["items"]`` 并逐项收窄为对象。"""
    section = as_object(payload[key])
    return [as_object(item) for item in as_list(section["items"])]


def error_code(payload: dict[str, object]) -> str:
    """取出 ``payload["error"]["code"]``。"""
    return as_text(as_object(payload["error"])["code"])


def ids(items: list[dict[str, object]]) -> list[str]:
    """索引项的 asset_id 列表。"""
    return [as_text(item["asset_id"]) for item in items]


class Recorder:
    """记录每一步的实际调用与结果，供验证记录引用。"""

    def __init__(self) -> None:
        self.steps: list[tuple[str, int, dict[str, object]]] = []

    def call(self, label: str, argv: list[str]) -> tuple[int, dict[str, object]]:
        """调用真实入口并记录结果。

        ``argparse`` 在参数非法时抛 ``SystemExit``，若不在捕获范围内会让整个验收脚本
        直接终止——那正好绕过了「解析失败也要看结构化输出」这条要验证的契约，因此这里
        把它收成退出码。
        """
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
                # 少数子命令（如 store init）输出人类可读文本而不是 JSON；这是正常的，
                # 保留原文以便记录里能看到它实际打印了什么，不当作失败。
                payload = {"raw": text}
        self.steps.append((label, code, payload))
        marker = "OK " if code == 0 else "ERR"
        print(f"[{marker}] {label}  (exit {code})")
        return code, payload

    def dump(self) -> None:
        """打印紧凑的完整调用记录，便于人工核对每一步的真实结果。"""
        print("\n" + "=" * 72)
        print("完整调用记录（label / exit code / 关键结果）")
        print("=" * 72)
        for label, code, payload in self.steps:
            if payload.get("ok") is False:
                summary: object = payload.get("error")
            elif "index" in payload:
                section = as_object(payload["index"])
                summary = {
                    "items": ids([as_object(i) for i in as_list(section["items"])]),
                    "next_cursor": section["next_cursor"],
                    "bytes_used": section["bytes_used"],
                }
            elif "profile" in payload:
                profile = as_object(payload["profile"])
                summary = {
                    as_text(as_object(s)["partition"]): len(as_list(as_object(s)["items"]))
                    for s in as_list(profile["sections"])
                }
            elif "submit" in payload:
                submit = as_object(payload["submit"])
                summary = {
                    "asset_id": submit["asset_id"],
                    "revision": submit["revision"],
                    "requires_review": submit["requires_review"],
                    "status": submit["status"],
                }
            elif "review" in payload:
                review = as_object(payload["review"])
                summary = {"revision": review["revision"], "action": review["action"]}
            elif "body" in payload:
                body = as_object(payload["body"])
                summary = {
                    "asset_id": body["asset_id"],
                    "revision": body["revision"],
                    "len": len(as_text(body["body"])),
                    "published_state": body["published_state"],
                }
            elif "pending" in payload:
                summary = [
                    as_text(as_object(item)["asset_id"]) for item in as_list(payload["pending"])
                ]
            elif "history" in payload:
                summary = [
                    as_text(as_object(event)["action"]) for event in as_list(payload["history"])
                ]
            else:
                summary = {k: v for k, v in payload.items() if k not in {"ok", "contract_version"}}
            print(f"  {label:<46} exit={code}  {json.dumps(summary, ensure_ascii=False)}")


class Case:
    """收集断言结果；失败只记录不中断，跑完再统一汇报。"""

    def __init__(self) -> None:
        self.failures: list[str] = []

    def expect(self, label: str, condition: bool, detail: str = "") -> None:
        print(f"    {'PASS' if condition else 'FAIL'}  {label}{(' — ' + detail) if detail else ''}")
        if not condition:
            self.failures.append(label)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _run(case: Case, recorder: Recorder, work: Path) -> None:
    data_dir = work / "shared-knowledge"
    # 两个 Agent 共用同一个数据根；用同一组参数模拟两边调用同一实现。
    base = ["--data-dir", str(data_dir), "--json"]
    recorder.call("store init", ["store", "init", "--data-dir", str(data_dir)])

    material = _write(
        work / "material.md",
        "# 合成材料 A\n用户偏好：通勤固定走地铁二号线，常喝拿铁不加糖。\n",
    )
    general_material = _write(
        work / "material_b.md",
        "# 合成材料 B\n通用技巧：用 git switch -c 新建分支比 checkout -b 更直观。\n",
    )

    print("\n--- 1. 【DSH】从材料提取并入库（personal 两条 + general 一条）---")
    for asset_id, title, summary, tags, partition, source in (
        ("k-commute", "通勤偏好", "偏好地铁二号线通勤", ("通勤",), "personal", material),
        ("k-project", "当前项目", "主力项目蓝桥", ("项目",), "personal", material),
        ("k-git", "Git 技巧", "用 git switch 新建分支", ("技巧",), "general", general_material),
    ):
        _, payload = recorder.call(
            f"submit {asset_id}",
            [
                "knowledge",
                "submit",
                *base,
                "--asset-id",
                asset_id,
                "--partition",
                partition,
                "--origin",
                "faithful",
                "--title",
                title,
                "--summary",
                summary,
                "--tag",
                *tags,
                "--source-name",
                source.name,
                "--body-file",
                str(source),
            ],
        )
        submit = as_object(payload["submit"])
        case.expect(f"{asset_id} 忠实内容直接入库", submit["requires_review"] is False, str(submit))

    print("\n--- 2. 【Codex】查简介 ---")
    _, profile_payload = recorder.call("profile", ["knowledge", "profile", *base])
    profile = as_object(profile_payload["profile"])
    rendered_profile = json.dumps(profile, ensure_ascii=False)
    case.expect("简介不含正文字段", "body" not in rendered_profile)
    counts = {
        as_text(as_object(s)["partition"]): len(as_list(as_object(s)["items"]))
        for s in as_list(profile["sections"])
    }
    # 默认只聚合 personal（通用知识按任务查索引，不做常态注入）。
    case.expect("简介默认只聚合 personal 且含 2 条", counts == {"personal": 2}, str(counts))
    personal_first = as_object(as_list(as_object(as_list(profile["sections"])[0])["items"])[0])
    case.expect(
        "简介项保留验证与陈述类型标记",
        personal_first.get("verification_state") == "unverified"
        and bool(personal_first.get("statement_type")),
        str(personal_first),
    )
    _, profile_both = recorder.call(
        "profile --partition personal --partition general",
        ["knowledge", "profile", *base, "--partition", "personal", "--partition", "general"],
    )
    both = as_object(profile_both["profile"])
    both_counts = {
        as_text(as_object(s)["partition"]): len(as_list(as_object(s)["items"]))
        for s in as_list(both["sections"])
    }
    case.expect(
        "显式请求可同时聚合两区", both_counts == {"personal": 2, "general": 1}, str(both_counts)
    )

    print("\n--- 3. 【Codex】查索引（两区过滤 + 两字中文）---")
    _, personal_index = recorder.call(
        "search-index --partition personal",
        ["knowledge", "search-index", *base, "--partition", "personal"],
    )
    personal_items = items_of(personal_index, "index")
    # 排序是 (created_at DESC, asset_id ASC)：同秒写入时按 ID 升序，因此只断言集合与
    # 分区归属，不断言创建先后。
    case.expect(
        "personal 分区只返回个人条目且分区字段一致",
        set(ids(personal_items)) == {"k-commute", "k-project"}
        and all(as_text(item["partition"]) == "personal" for item in personal_items),
        str(ids(personal_items)),
    )
    _, general_index = recorder.call(
        "search-index --partition general",
        ["knowledge", "search-index", *base, "--partition", "general"],
    )
    case.expect("general 分区只返回通用条目", ids(items_of(general_index, "index")) == ["k-git"])
    _, cn_query = recorder.call(
        "search-index --query 通勤", ["knowledge", "search-index", *base, "--query", "通勤"]
    )
    case.expect("两字中文子串命中", ids(items_of(cn_query, "index")) == ["k-commute"])
    case.expect("索引响应不含正文", "合成材料 A" not in json.dumps(cn_query, ensure_ascii=False))

    print("\n--- 4. 【Codex】按需读正文 ---")
    _, body_payload = recorder.call(
        "read-body k-commute r1",
        ["knowledge", "read-body", *base, "--asset-id", "k-commute", "--revision", "1"],
    )
    body = as_object(body_payload["body"])
    case.expect("读到正文", "地铁二号线" in as_text(body["body"]))
    case.expect("来源可追溯", as_object(body["source"])["source_id"] is not None)

    print("\n--- 4b. 停用→恢复→再停用（Codex S1 回归）---")
    for step_command in ("retire", "restore", "retire"):
        _, step_payload = recorder.call(
            f"{step_command} k-git",
            ["knowledge", step_command, *base, "--asset-id", "k-git"],
        )
        case.expect(
            f"{step_command} 真实执行（非静默跳过）",
            step_payload.get("status") == "applied",
            str(step_payload.get("status")),
        )
    _, retired_state = recorder.call(
        "search-index --include-retired（核对最终状态）",
        ["knowledge", "search-index", *base, "--include-retired", "--partition", "general"],
    )
    retired_items = [
        as_object(item)
        for item in as_list(as_object(retired_state["index"])["items"])
        if item["asset_id"] == "k-git"  # type: ignore[index]
    ]
    case.expect(
        "再次停用后状态确为 retired",
        bool(retired_items) and retired_items[0]["state"] == "retired",
        str(retired_items),
    )
    # 恢复回来，后续阶段仍按原预期（k-git 在 general 分区为 active）。
    recorder.call("restore k-git（复原）", ["knowledge", "restore", *base, "--asset-id", "k-git"])

    print("\n--- 4c. --json 下参数解析失败也返回结构化错误（Codex C1 回归）---")
    parse_code, parse_payload = recorder.call(
        "search-index --partition unknown",
        ["knowledge", "search-index", *base, "--partition", "unknown"],
    )
    case.expect(
        "非法枚举值返回结构化错误",
        parse_code != 0
        and parse_payload.get("ok") is False
        and as_object(parse_payload.get("error"))["code"] == "INVALID_INPUT",
        str(parse_payload),
    )

    print("\n--- 5. 重复提交（同键同载荷应复用，不产生第二个修订）---")
    idem = _write(work / "idem.md", "# 合成材料 D\n重复提交试验：同一份材料只累加一次。\n")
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
        "重复提交试验",
        "--summary",
        "同一份材料只累加一次",
        "--source-name",
        idem.name,
        "--body-file",
        str(idem),
        "--idempotency-key",
        "repeat-submit",
    ]
    _, first_payload = recorder.call("submit k-idem（首次）", list(idem_argv))
    first_submit = as_object(first_payload["submit"])
    case.expect("首次提交为 applied", first_submit["status"] == "applied", str(first_submit))
    _, again_payload = recorder.call("submit k-idem（同键同载荷重提）", list(idem_argv))
    again = as_object(again_payload["submit"])
    case.expect("同键同载荷重提被复用而非重复写入", again["status"] == "reused", str(again))
    case.expect(
        "两次引用同一修订",
        again["revision"] == first_submit["revision"],
        f"{first_submit['revision']} vs {again['revision']}",
    )
    changed = _write(work / "idem_changed.md", "# 合成材料 D（已改）\n换正文但沿用同一个键。\n")
    changed_code, changed_payload = recorder.call(
        "submit k-idem（同键换载荷）",
        [*idem_argv[:-2], "--body-file", str(changed), "--idempotency-key", "repeat-submit"],
    )
    case.expect(
        "同键换载荷明确冲突",
        changed_code != 0 and error_code(changed_payload) == "IDEMPOTENCY_CONFLICT",
        str(changed_payload.get("error")),
    )
    no_base_code, no_base_payload = recorder.call(
        "submit k-idem（省略 expected_revision）",
        [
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
            "无基础版本提交",
            "--summary",
            "不应静默追加",
            "--source-name",
            idem.name,
            "--body-file",
            str(idem),
        ],
    )
    case.expect(
        "已存在条目省略基础版本时报冲突",
        no_base_code != 0 and error_code(no_base_payload) == "REVISION_CONFLICT",
        str(no_base_payload.get("error")),
    )

    print("\n--- 6. 【DSH】提出冲突修订（更正 → 必然待审）---")
    correction = _write(
        work / "correction.md",
        "# 合成更正材料 C\n更正：通勤改为早上七点整出门，走公交专线。\n",
    )
    correction_changes = _write(
        work / "correction_changes.json",
        json.dumps(
            [
                {
                    "kind": "modified",
                    "anchor": material.read_text(encoding="utf-8"),
                    "replacement": correction.read_text(encoding="utf-8"),
                    "basis": "合成更正材料 C 明确替换原记录",
                }
            ],
            ensure_ascii=False,
        ),
    )
    _, corr_payload = recorder.call(
        "submit k-commute correction",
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
            "改为公交专线",
            "--source-name",
            correction.name,
            "--body-file",
            str(correction),
            "--changes-file",
            str(correction_changes),
            "--expected-revision",
            "1",
            "--expected-formal-revision",
            "1",
            "--supersedes-revision",
            "1",
        ],
    )
    corr = as_object(corr_payload["submit"])
    case.expect("更正进入待审", corr["requires_review"] is True, str(corr))
    pending_revision = as_int(corr["revision"])

    print("\n--- 7. 待审不污染正式读取 ---")
    _, idx_after = recorder.call(
        "search-index（默认，排除待审）",
        ["knowledge", "search-index", *base, "--partition", "personal"],
    )
    commute_rows = [
        item for item in items_of(idx_after, "index") if item["asset_id"] == "k-commute"
    ]
    case.expect("待审未挤掉正式版", len(commute_rows) == 1, str(commute_rows))
    case.expect(
        "索引仍指向正式修订 1",
        bool(commute_rows) and as_int(commute_rows[0]["revision"]) == 1,
        str(commute_rows),
    )
    _, formal_payload = recorder.call(
        "read-body k-commute r1（正式版仍可读）",
        ["knowledge", "read-body", *base, "--asset-id", "k-commute", "--revision", "1"],
    )
    formal = as_object(formal_payload["body"])
    case.expect("正式正文未被覆盖", "地铁二号线" in as_text(formal["body"]))
    _, pending_payload = recorder.call("list-pending", ["knowledge", "list-pending", *base])
    pending_ids = [
        as_text(as_object(item)["asset_id"]) for item in as_list(pending_payload["pending"])
    ]
    case.expect("待审候选可被发现", "k-commute" in pending_ids, str(pending_ids))

    print("\n--- 8. 用户裁定（批准）---")
    _, review_payload = recorder.call(
        "review approved",
        [
            "knowledge",
            "review",
            *base,
            "--asset-id",
            "k-commute",
            "--revision",
            str(pending_revision),
            "--decision",
            "approved",
            "--reason",
            "已核对合成更正材料 C",
        ],
    )
    review = as_object(review_payload["review"])
    approved_revision = as_int(review["revision"])
    case.expect("批准产生新的正式修订", approved_revision > pending_revision, str(review))

    print("\n--- 9. 两边读取一致结果 ---")
    for agent in ("DSH", "Codex"):
        _, same_index = recorder.call(
            f"{agent} search-index（同一库）",
            ["knowledge", "search-index", *base, "--partition", "personal"],
        )
        rows = [item for item in items_of(same_index, "index") if item["asset_id"] == "k-commute"]
        case.expect(
            f"{agent} 读到同一正式修订 {approved_revision}",
            bool(rows) and as_int(rows[0]["revision"]) == approved_revision,
            str(rows),
        )
    _, new_payload = recorder.call(
        "read-body 批准后的正式修订",
        [
            "knowledge",
            "read-body",
            *base,
            "--asset-id",
            "k-commute",
            "--revision",
            str(approved_revision),
        ],
    )
    case.expect(
        "新正式正文为更正后内容", "公交专线" in as_text(as_object(new_payload["body"])["body"])
    )
    _, old_payload = recorder.call(
        "read-body 旧正式修订（历史保留）",
        ["knowledge", "read-body", *base, "--asset-id", "k-commute", "--revision", "1"],
    )
    case.expect(
        "旧正式修订仍可回查", "地铁二号线" in as_text(as_object(old_payload["body"])["body"])
    )

    print("\n--- 10. 停用后简介与检索不再引用 ---")
    recorder.call("retire k-project", ["knowledge", "retire", *base, "--asset-id", "k-project"])
    _, retired_payload = recorder.call(
        "search-index（停用后）",
        ["knowledge", "search-index", *base, "--partition", "personal"],
    )
    retired_ids = ids(items_of(retired_payload, "index"))
    case.expect("停用条目不再出现在索引", "k-project" not in retired_ids, str(retired_ids))
    _, profile_retired = recorder.call("profile（停用后）", ["knowledge", "profile", *base])
    retired_profile = as_object(profile_retired["profile"])
    ids_in_profile = [
        as_text(as_object(item)["asset_id"])
        for section in as_list(retired_profile["sections"])
        if as_text(as_object(section)["partition"]) == "personal"
        for item in as_list(as_object(section)["items"])
    ]
    case.expect("停用条目不再出现在简介", "k-project" not in ids_in_profile, str(ids_in_profile))
    _, retired_body_payload = recorder.call(
        "read-body 停用条目（历史仍可回查）",
        ["knowledge", "read-body", *base, "--asset-id", "k-project", "--revision", "1"],
    )
    retired_body = as_object(retired_body_payload["body"])
    case.expect(
        "停用条目标记为 retired 且正文仍可回查",
        retired_body["state"] == "retired" and bool(as_text(retired_body["body"])),
    )
    _, hist_payload = recorder.call(
        "history k-project", ["knowledge", "history", *base, "--asset-id", "k-project"]
    )
    actions = [as_text(as_object(e)["action"]) for e in as_list(hist_payload["history"])]
    case.expect("历史记录含停用事件", "knowledge.retire" in actions, str(actions))

    print("\n--- 11. 分页与体积预算 ---")
    bulk = _write(work / "bulk.md", "批量合成正文内容。\n")
    for index in range(6):
        recorder.call(
            f"submit bulk-{index:02d}",
            [
                "knowledge",
                "submit",
                *base,
                "--asset-id",
                f"bulk-{index:02d}",
                "--partition",
                "general",
                "--origin",
                "faithful",
                "--title",
                f"批量标题{index:02d}",
                "--summary",
                f"批量摘要{index:02d}",
                "--source-name",
                bulk.name,
                "--body-file",
                str(bulk),
            ],
        )
    _, page1 = recorder.call("search-index page1", ["knowledge", "search-index", *base])
    page1_index = as_object(page1["index"])
    page1_items = [as_object(item) for item in as_list(page1_index["items"])]
    case.expect("默认返回 5 条", len(page1_items) == 5, str(len(page1_items)))
    cursor = page1_index["next_cursor"]
    case.expect("给出续查标记", bool(cursor), str(cursor))
    _, page2 = recorder.call(
        "search-index page2",
        ["knowledge", "search-index", *base, "--cursor", as_text(cursor)],
    )
    page2_items = items_of(page2, "index")
    case.expect("两页无重复", not (set(ids(page1_items)) & set(ids(page2_items))))
    case.expect("预算已报告", isinstance(page1_index["budget_bytes"], int))

    print("\n--- 12. 重启后一致 ---")
    _, reopened = recorder.call(
        "search-index（重新打开同一数据目录）",
        ["knowledge", "search-index", *base, "--partition", "personal"],
    )
    reopened_ids = ids(items_of(reopened, "index"))
    case.expect(
        "重启后 personal 索引一致（不含已停用项）",
        "k-project" not in reopened_ids and "k-commute" in reopened_ids,
        str(reopened_ids),
    )

    print("\n--- 13. 备份恢复后一致 ---")
    backup_dir = work / "backup"
    restore_dir = work / "restored"
    storage = StorageService(StoragePaths(data_dir=data_dir))
    manifest = BackupService(storage).create_backup(backup_dir)
    report = BackupService(storage).restore_backup(backup_dir, restore_dir)
    print(f"    备份 schema={manifest.schema_version} 原文文件={manifest.text_files}")
    print(f"    恢复 schema={report.schema_version} 一致={report.is_consistent}")
    case.expect("备份恢复报告一致", report.is_consistent)
    _, restored = recorder.call(
        "search-index（恢复目录）",
        [
            "knowledge",
            "search-index",
            "--data-dir",
            str(restore_dir),
            "--json",
            "--partition",
            "personal",
        ],
    )
    restored_ids = ids(items_of(restored, "index"))
    case.expect(
        "恢复后索引与源库一致", restored_ids == reopened_ids, f"{restored_ids} vs {reopened_ids}"
    )
    _, restored_body_payload = recorder.call(
        "read-body（恢复目录）",
        [
            "knowledge",
            "read-body",
            "--data-dir",
            str(restore_dir),
            "--json",
            "--asset-id",
            "k-commute",
            "--revision",
            str(approved_revision),
        ],
    )
    case.expect(
        "恢复后正文一致",
        "公交专线" in as_text(as_object(restored_body_payload["body"])["body"]),
    )


def main_() -> int:
    """跑完整闭环并返回进程退出码。"""
    case = Case()
    recorder = Recorder()
    with scratch_directory() as work:
        _run(case, recorder, work)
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
