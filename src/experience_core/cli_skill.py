"""技能待审、确切修订读取与裁定的统一 CLI；普通读取不授予审核能力。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import uuid4

from experience_core.application.catalog import CatalogService
from experience_core.application.config import load_config
from experience_core.application.knowledge import serialize_response
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli_integrity import verify_cli_storage
from experience_core.domain.knowledge import (
    BODY_MAX_BYTES,
    CONTRACT_VERSION,
    ReviewDecision,
    truncate_text,
)
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import InvalidInputError
from experience_core.exitcodes import EXIT_OK


def _path_argument(raw: str) -> Path:
    if not raw.strip():
        raise argparse.ArgumentTypeError("路径不能为空")
    return Path(raw)


def add_skill_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """声明技能命令；不读取配置、正文或数据库。"""
    parser = subparsers.add_parser("skill", help="技能待审、指定修订读取、裁定与历史")
    commands = parser.add_subparsers(dest="skill_command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", type=_path_argument, default=None)
    common.add_argument("--config-file", type=_path_argument, default=None)
    common.add_argument("--json", action="store_true", dest="as_json")

    pending = commands.add_parser("list-pending", parents=[common], help="分页发现未裁定修订")
    pending.add_argument("--limit", type=int, default=20)
    pending.add_argument("--cursor", default=None)

    submit = commands.add_parser("submit", parents=[common], help="从文件提交待审技能候选")
    submit.add_argument("--asset-id", required=True)
    submit.add_argument("--title", required=True)
    submit.add_argument("--tag", action="append", default=[])
    submit.add_argument("--body-file", type=_path_argument, required=True)
    submit.add_argument("--expected-revision", type=int, default=None)
    submit.add_argument("--idempotency-key", required=True)

    body = commands.add_parser("read-body", parents=[common], help="确认加载某个确切修订的正文")
    body.add_argument("--asset-id", required=True)
    body.add_argument("--revision", type=int, required=True)
    body.add_argument(
        "--confirm-load", action="store_true", help="确认加载指定 ID 与修订；不授权执行技能"
    )

    review = commands.add_parser("review", parents=[common], help="按用户裁定批准或驳回候选")
    review.add_argument("--asset-id", required=True)
    review.add_argument("--revision", type=int, required=True)
    review.add_argument(
        "--decision", choices=[item.value for item in ReviewDecision], required=True
    )
    review.add_argument("--reason", required=True)
    review.add_argument("--idempotency-key", default=None)

    history = commands.add_parser("history", parents=[common], help="分页读取历史与裁定依据")
    history.add_argument("--asset-id", required=True)
    history.add_argument("--limit", type=int, default=20)
    history.add_argument("--after", type=int, default=None)


def _emit(args: argparse.Namespace, key: str, payload: dict[str, object], human: str) -> None:
    if args.as_json:
        print(serialize_response({"contract_version": CONTRACT_VERSION, key: payload}))
    else:
        print(human)


def _read_skill_body(path: Path) -> str:
    """正文保留 UTF-8 文件中的换行，不把读取失败当成空候选。"""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidInputError(f"技能正文文件必须是 UTF-8 编码：{path}") from exc
    except OSError as exc:
        raise InvalidInputError(f"技能正文文件无法读取：{path}") from exc


def run_skill(args: argparse.Namespace) -> int:
    """执行技能用例；错误由主入口映射为既有 JSON 契约和退出码。"""
    command = args.skill_command
    # 在开库前落实针对确切修订的加载确认，避免失败命令产生读取副作用。
    if command == "read-body" and not args.confirm_load:
        raise InvalidInputError("加载技能正文须确认指定 ID／修订，并提供 --confirm-load。")
    config = load_config(data_dir=args.data_dir, config_file=args.config_file)
    storage = StorageService(StoragePaths(config.data_dir))
    # 与 knowledge 入口共用同一只读预检：损坏结构或版本历史矛盾不得因本命令
    # 只查询部分表而返回成功。
    verify_cli_storage(storage)
    capabilities = {Capability.READ}
    if command == "review":
        capabilities.update((Capability.WRITE, Capability.REVIEW))
    elif command == "submit":
        capabilities.add(Capability.WRITE)
    context = WriteContext(
        subject_id="local-user",
        capabilities=frozenset(capabilities),
        trace_id="skill-" + uuid4().hex,
    )
    service = CatalogService(storage, context)
    if command == "list-pending":
        page = service.pending_skills(limit=args.limit, cursor=args.cursor)
        lines = ["待审技能修订："]
        lines.extend(f"  {item.asset_id} r{item.revision}  {item.title}" for item in page.items)
        if not page.items:
            lines.append("  （无待审修订）")
        if page.next_cursor:
            lines.append(f"续查：--cursor {page.next_cursor}")
        _emit(args, "pending", page.to_dict(), "\n".join(lines))
    elif command == "submit":
        if not args.idempotency_key.strip():
            raise InvalidInputError("幂等键不能为空。")
        outcome = service.save_skill(
            args.title,
            _read_skill_body(args.body_file),
            tuple(args.tag),
            asset_id=args.asset_id,
            expected_revision=args.expected_revision,
            request_id=args.idempotency_key,
        )
        _emit(
            args,
            "submit",
            {
                "asset_id": args.asset_id,
                "revision": outcome.revision,
                "reference": outcome.reference,
                "requires_review": True,
                "status": outcome.status.value,
                "action": outcome.action,
                "event_id": outcome.event_id,
                "trace_id": outcome.trace_id,
            },
            f"待审技能已保存：{outcome.reference}（{outcome.status.value}）。",
        )
    elif command == "read-body":
        detail = service.read_skill(args.asset_id, args.revision)
        record = detail.revision
        body, truncated = truncate_text(record.statement, max_bytes=BODY_MAX_BYTES)
        payload: dict[str, object] = {
            "asset_id": record.asset_id,
            "revision": record.revision,
            "title": detail.metadata.title,
            "tags": list(detail.metadata.tags),
            "body": body,
            "body_truncated": truncated,
            "source": {"source_id": record.source_id, "source_version": record.source_version},
            "published_state": record.published_state.value,
            "verification_state": record.verification_state.value,
            "statement_type": record.statement_type.value,
            "is_current": record.is_current,
            "formal_base_revision": record.formal_base_revision,
        }
        _emit(
            args,
            "body",
            payload,
            f"{record.asset_id} r{record.revision} · {record.published_state.value}"
            f" · {record.verification_state.value}\n{body}"
            + ("\n（正文已按上限截断）" if truncated else ""),
        )
    elif command == "review":
        request_id = args.idempotency_key
        if request_id is None:
            request_id = f"skill-review:{args.asset_id}:r{args.revision}"
        elif not request_id.strip():
            raise InvalidInputError("幂等键不能为空。")
        outcome = service.review_skill(
            args.asset_id,
            args.revision,
            review_context=context,
            request_id=request_id,
            decision=ReviewDecision(args.decision),
            reason=args.reason,
        )
        _emit(
            args,
            "review",
            {
                "asset_id": args.asset_id,
                "reviewed_revision": args.revision,
                "decision": args.decision,
                "status": outcome.status.value,
                "revision": outcome.revision,
                "reference": outcome.reference,
                "action": outcome.action,
                "event_id": outcome.event_id,
                "trace_id": outcome.trace_id,
            },
            f"裁定已记录：{args.asset_id} r{args.revision} → {args.decision}；"
            f"结果 {outcome.reference}（{outcome.status.value}）。",
        )
    elif command == "history":
        history = service.skill_history(args.asset_id, limit=args.limit, after=args.after)
        payload = history.to_dict()
        _emit(
            args,
            "history",
            payload,
            "技能审计历史：\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        )
    else:
        raise InvalidInputError(f"未知技能子命令：{command}")
    return EXIT_OK
