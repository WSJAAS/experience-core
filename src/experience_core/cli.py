"""离线本地入口。

提供三类真实操作：报告版本、展示按固定优先级解析出的有效配置，以及本地存储的
建库/状态查询。存储与导入命令离线；desktop 窗口在用户配置 Key 并提交输入后调用模型。

退出码约定：0 成功，2 输入或配置错误，1 未预期失败。展示层自行生成中文文案，
不解析异常消息来判断业务分支（docs/PYTHON_STYLE.md 第 1 节）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import uuid4

from experience_core import __version__
from experience_core.adapters.files.source_reader import (
    CodexMemorySourceReader,
    TextFileSourceReader,
)
from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AuditRepository,
    HistoryCursor,
    ImportRepository,
    SourceRepository,
)
from experience_core.application.backup import BackupService
from experience_core.application.config import AppConfig, load_config
from experience_core.application.imports_service import ImportService, ScanSummary
from experience_core.application.storage import StoragePaths, StorageService, utc_now
from experience_core.cli_knowledge import add_knowledge_parser, run_knowledge
from experience_core.cli_skill import add_skill_parser, run_skill
from experience_core.domain.backup import (
    DEFAULT_RETENTION_DAYS,
    RetentionPolicy,
    RetentionVerdict,
    evaluate_retention,
)
from experience_core.domain.entries import ScreeningDecision
from experience_core.domain.imports import SourceSelection
from experience_core.domain.storage import SubjectKind
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import ErrorCode, ExperienceCoreError, InvalidInputError
from experience_core.exitcodes import (
    EXIT_CODES,
    EXIT_CONFLICT,
    EXIT_INVALID_INPUT,
    EXIT_OK,
    EXIT_PERMISSION_DENIED,
    EXIT_STORAGE_FAILED,
)

# 退出码取值只在 ``exitcodes`` 维护；这里以原名重新导出，使既有调用点与测试继续从
# ``cli`` 导入同一个对象，两个入口不会各有一套取值。
__all__ = [
    "EXIT_CODES",
    "EXIT_CONFLICT",
    "EXIT_INVALID_INPUT",
    "EXIT_OK",
    "EXIT_PERMISSION_DENIED",
    "EXIT_STORAGE_FAILED",
    "build_parser",
    "main",
]

_PROGRAM = "experience-core"
_logger = logging.getLogger(__name__)

# 本机单用户入口绑定的主体标识。身份由入口确定，载荷不能自报
# （docs/EXTENSION_CONTRACTS.md 第 2 节：可信上下文）。
LOCAL_SUBJECT_ID: Final = "local-user"


def _path_argument(raw: str) -> Path:
    """把命令行路径参数转为 ``Path``，并拒绝空白取值。

    必须在这里校验：``Path("")`` 会规范化为 ``"."``，等到配置层再检查时原始空值
    已经丢失，空参数会被静默当成当前目录并返回成功
    （docs/PYTHON_STYLE.md 第 4 节要求区分空值与合法默认值）。
    """
    if not raw.strip():
        raise argparse.ArgumentTypeError("路径不能为空")
    return Path(raw)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器；不在此处读取配置或接触外部资源。"""
    parser = argparse.ArgumentParser(
        prog=_PROGRAM,
        description="Experience Core 本地入口（版本、配置与本地存储操作）。",
    )
    parser.add_argument("--version", action="version", version=f"{_PROGRAM} {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("info", help="显示版本和有效配置")
    desktop_parser = subparsers.add_parser("desktop", help="启动本地日程窗口")
    desktop_parser.add_argument("--data-dir", type=_path_argument, default=None)
    desktop_parser.add_argument("--config-file", type=_path_argument, default=None)

    config_parser = subparsers.add_parser("config", help="配置相关操作")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)
    show_parser = config_subparsers.add_parser("show", help="显示解析后的有效配置")
    show_parser.add_argument(
        "--data-dir",
        type=_path_argument,
        default=None,
        help="显式指定数据目录，优先级高于环境变量和配置文件",
    )
    show_parser.add_argument(
        "--config-file",
        type=_path_argument,
        default=None,
        help="显式指定 TOML 配置文件；文件不存在时报错",
    )

    store_parser = subparsers.add_parser("store", help="本地存储操作（SQLite 底座）")
    store_subparsers = store_parser.add_subparsers(dest="store_command", required=True)
    init_parser = store_subparsers.add_parser("init", help="建库并迁移到最新 schema")
    init_parser.add_argument("--data-dir", type=_path_argument, default=None)
    init_parser.add_argument("--config-file", type=_path_argument, default=None)
    status_parser = store_subparsers.add_parser("status", help="显示 schema 版本与记录计数")
    status_parser.add_argument("--data-dir", type=_path_argument, default=None)
    status_parser.add_argument("--config-file", type=_path_argument, default=None)
    history_parser = store_subparsers.add_parser("history", help="读取某对象的审计历史（有界分页）")
    history_parser.add_argument("--data-dir", type=_path_argument, default=None)
    history_parser.add_argument("--config-file", type=_path_argument, default=None)
    history_parser.add_argument(
        "--kind", required=True, choices=[kind.value for kind in SubjectKind]
    )
    history_parser.add_argument("--subject-id", required=True)
    history_parser.add_argument("--limit", type=int, default=20)
    history_parser.add_argument(
        "--after",
        type=int,
        default=None,
        help="继续标记：上次输出末尾给出的序号，读取其后的记录",
    )
    backup_parser = store_subparsers.add_parser("backup", help="一致性备份到独立目录")
    backup_parser.add_argument("--data-dir", type=_path_argument, default=None)
    backup_parser.add_argument("--config-file", type=_path_argument, default=None)
    backup_parser.add_argument("--to", type=_path_argument, required=True, help="备份目标目录")
    restore_parser = store_subparsers.add_parser("restore", help="从备份恢复到新目录")
    restore_parser.add_argument(
        "--data-dir",
        type=_path_argument,
        default=None,
        help="当前数据目录；恢复目标不得与它重叠（默认取配置解析结果）",
    )
    restore_parser.add_argument("--config-file", type=_path_argument, default=None)
    restore_parser.add_argument("--from", dest="from_dir", type=_path_argument, required=True)
    restore_parser.add_argument("--to", type=_path_argument, required=True, help="恢复目标目录")
    retention_parser = store_subparsers.add_parser(
        "retention", help="检查原文保留期状态（不执行删除）"
    )
    retention_parser.add_argument("--data-dir", type=_path_argument, default=None)
    retention_parser.add_argument("--config-file", type=_path_argument, default=None)
    retention_parser.add_argument("--days", type=int, default=DEFAULT_RETENTION_DAYS)

    import_parser = subparsers.add_parser("import", help="批量导入：清点、登记与续跑")
    import_subparsers = import_parser.add_subparsers(dest="import_command", required=True)
    scan_parser = import_subparsers.add_parser("scan", help="清点选定范围并落可续跑清单")
    scan_parser.add_argument("--data-dir", type=_path_argument, default=None)
    scan_parser.add_argument("--config-file", type=_path_argument, default=None)
    scan_parser.add_argument(
        "--root",
        type=_path_argument,
        action="append",
        required=True,
        dest="roots",
        help="选定来源根或单个文件；可重复指定",
    )
    scan_parser.add_argument("--max-bytes", type=int, default=None)
    run_parser = import_subparsers.add_parser("run", help="登记某批次（可重复调用以续跑）")
    run_parser.add_argument("--data-dir", type=_path_argument, default=None)
    run_parser.add_argument("--config-file", type=_path_argument, default=None)
    run_parser.add_argument("--batch-id", required=True)
    list_parser = import_subparsers.add_parser("show", help="重新对账并显示某批次清单")
    list_parser.add_argument("--data-dir", type=_path_argument, default=None)
    list_parser.add_argument("--config-file", type=_path_argument, default=None)
    list_parser.add_argument("--batch-id", required=True)
    restricted_parser = import_subparsers.add_parser(
        "restricted", help="列出受限暂存项（元信息，不含正文）"
    )
    restricted_parser.add_argument("--data-dir", type=_path_argument, default=None)
    restricted_parser.add_argument("--config-file", type=_path_argument, default=None)
    restricted_parser.add_argument("--batch-id", required=True)
    decide_parser = import_subparsers.add_parser(
        "decide", help="人工设限或解除敏感误报（留痕，需给出理由）"
    )
    decide_parser.add_argument("--data-dir", type=_path_argument, default=None)
    decide_parser.add_argument("--config-file", type=_path_argument, default=None)
    decide_parser.add_argument("--restricted-id", required=True)
    decide_parser.add_argument(
        "--decision", required=True, choices=[item.value for item in ScreeningDecision]
    )
    decide_parser.add_argument("--reason", required=True, help="判断依据，记入留痕")
    restrict_parser = import_subparsers.add_parser(
        "restrict-source", help="把一份已导入的普通材料人工设为受限（留痕，需给出理由）"
    )
    restrict_parser.add_argument("--data-dir", type=_path_argument, default=None)
    restrict_parser.add_argument("--config-file", type=_path_argument, default=None)
    restrict_parser.add_argument("--source-id", required=True)
    restrict_parser.add_argument("--source-version", type=int, required=True)
    restrict_parser.add_argument("--reason", required=True, help="判断依据，记入留痕")
    add_knowledge_parser(subparsers)
    add_skill_parser(subparsers)
    return parser


def _format_config(config: AppConfig) -> str:
    """把有效配置渲染为可展示文本；只输出白名单字段。"""
    lines = ["有效配置："]
    lines.extend(f"  {name} = {value}" for name, value in config.display_items())
    return "\n".join(lines)


def _storage_paths(args: argparse.Namespace) -> StoragePaths:
    """按统一优先级解析数据目录，供存储子命令使用。"""
    config = load_config(data_dir=args.data_dir, config_file=args.config_file)
    return StoragePaths(data_dir=config.data_dir)


def _run(args: argparse.Namespace) -> int:
    """执行已解析的命令；返回进程退出码。"""
    if args.command == "desktop":
        # 离线 CLI 和服务端环境不因帮助/读取命令强制加载 Tk。
        from experience_core.desktop import run_desktop

        run_desktop(_storage_paths(args).data_dir)
        return EXIT_OK

    if args.command == "config" and args.config_command == "show":
        config = load_config(data_dir=args.data_dir, config_file=args.config_file)
        print(_format_config(config))
        return EXIT_OK

    if args.command == "store" and args.store_command == "init":
        paths = _storage_paths(args)
        applied = StorageService(paths).initialize()
        print(f"已初始化存储：{paths.database_path}")
        print(f"本次应用迁移：{applied} 个")
        print(f"schema 版本：{schema.LATEST_SCHEMA_VERSION}")
        return EXIT_OK

    if args.command == "store" and args.store_command == "status":
        paths = _storage_paths(args)
        print(_format_store_status(paths))
        return EXIT_OK

    if args.command == "store" and args.store_command == "history":
        paths = _storage_paths(args)
        print(
            _format_history(
                paths,
                kind=args.kind,
                subject_id=args.subject_id,
                limit=args.limit,
                after=args.after,
            )
        )
        return EXIT_OK

    if args.command == "store" and args.store_command == "backup":
        paths = _storage_paths(args)
        manifest = BackupService(StorageService(paths)).create_backup(args.to)
        print(f"已备份到：{args.to}")
        print(f"schema 版本：{manifest.schema_version}")
        print(f"原文文件：{manifest.text_files}")
        for name in sorted(manifest.counts):
            print(f"  {name}：{manifest.counts[name]}")
        return EXIT_OK

    if args.command == "store" and args.store_command == "restore":
        # 受保护现场是**当前数据目录**（默认解析或 --data-dir），不是恢复目标：
        # 恢复目标必须是独立新目录，若与当前数据目录重叠就是就地覆盖正在使用的库。
        current = _storage_paths(args)
        report = BackupService(StorageService(current)).restore_backup(args.from_dir, args.to)
        print(f"已恢复到：{report.target_dir}")
        print(f"schema 版本：{report.schema_version}")
        print(f"原文文件：{report.text_files}")
        for name in sorted(report.counts):
            print(f"  {name}：{report.counts[name]}")
        print("原文引用全部可解析" if report.is_consistent else "存在取不到的原文引用")
        return EXIT_OK

    if args.command == "store" and args.store_command == "retention":
        paths = _storage_paths(args)
        print(_format_retention(paths, days=args.days))
        return EXIT_OK

    if args.command == "import":
        paths = _storage_paths(args)
        return _run_import(args, paths)

    if args.command == "knowledge":
        return run_knowledge(args)

    if args.command == "skill":
        return run_skill(args)

    if args.command == "info":
        config = load_config()
        print(f"{_PROGRAM} {__version__}")
        print(_format_config(config))
        return EXIT_OK

    # argparse 的子命令声明已经限制了取值；走到这里说明命令表与分派逻辑不一致。
    raise InvalidInputError(f"unsupported command: {args.command}")


def _import_selection(args: argparse.Namespace) -> SourceSelection:
    """由入口参数构造选定范围；未指定上限时用默认值。

    ``--root`` 经 ``_path_argument`` 解析为 ``Path``（顺带拒绝空值），而
    ``SourceSelection`` 承载的是字符串定位，因此这里显式转回字符串。
    """
    roots = tuple(str(path) for path in (args.roots or ()))
    if not roots:
        raise InvalidInputError("at least one --root is required")
    if args.max_bytes is None:
        return SourceSelection(roots=roots)
    return SourceSelection(roots=roots, max_bytes=args.max_bytes)


def _import_service(paths: StoragePaths, selection: SourceSelection) -> ImportService:
    """组装导入用例：两个读取适配器共用同一选定范围。

    适配器由入口创建、也由入口负责生命周期；应用用例只接收它们。
    """
    return ImportService(
        StorageService(paths),
        readers=(
            TextFileSourceReader(selection),
            CodexMemorySourceReader(selection),
        ),
    )


def _import_context() -> WriteContext:
    """本机单用户入口绑定的受信上下文。

    身份由**入口**绑定，不接受载荷自报；首版只有本机用户，因此能力集合在此确定。
    审核能力不在此授予——导入不需要它。
    """
    return WriteContext(
        subject_id=LOCAL_SUBJECT_ID,
        capabilities=frozenset({Capability.WRITE, Capability.READ}),
        trace_id=f"cli-{uuid4().hex[:12]}",
    )


def _format_summary(summary: ScanSummary) -> str:
    """渲染清点汇总，并显式确认各分类之和等于总数。"""
    lines = [
        f"批次：{summary.batch_id or '（未落库）'}",
        f"清点总数：{summary.total}",
        f"  已导入：{summary.imported}",
        f"  受限：{summary.restricted}",
        f"  待确认：{summary.needs_review}",
        f"  不支持：{summary.unsupported}",
        f"  失败：{summary.failed}",
        f"  尚未处理：{summary.pending}",
        f"分类合计：{summary.classified_total}（应与总数一致）",
    ]
    if summary.unsupported_paths:
        lines.append("不支持的来源（未被静默跳过）：")
        lines.extend(f"  {path}" for path in summary.unsupported_paths)
    return "\n".join(lines)


def _run_import(args: argparse.Namespace, paths: StoragePaths) -> int:
    """执行 import 子命令；scan 与 run 调用同一个应用用例。"""
    if args.import_command == "show":
        service = _import_service(paths, SourceSelection(roots=(str(paths.data_dir),)))
        summary = service.summarize(args.batch_id)
        print(_format_summary(summary))
        return EXIT_OK

    if args.import_command == "scan":
        selection = _import_selection(args)
        service = _import_service(paths, selection)
        summary = service.scan(selection, context=_import_context())
        print(_format_summary(summary))
        print(f"下一步：{_PROGRAM} import run --batch-id {summary.batch_id}")
        return EXIT_OK

    if args.import_command == "run":
        # 续跑同样走这一个用例：先取回批次的范围以重建同一套适配器。
        with StorageService(paths).open() as connection:
            batch = ImportRepository(connection.raw).get_batch(args.batch_id)
        selection = SourceSelection(roots=batch.selection_roots)
        service = _import_service(paths, selection)
        report = service.run(args.batch_id, context=_import_context())
        print(_format_summary(report.summary))
        print(
            f"本次写入：新增 {report.applied}，复用 {report.reused}，"
            f"受限未登记 {report.skipped_restricted}；模型调用 {report.model_calls}"
        )
        return EXIT_OK

    if args.import_command == "restricted":
        service = _import_service(paths, SourceSelection(roots=(str(paths.data_dir),)))
        records = service.list_restricted(args.batch_id)
        if not records:
            print("该批次没有受限暂存项。")
            return EXIT_OK
        print("受限暂存项（元信息；正文不在此显示）：")
        for record in records:
            state = "已解除" if record.released else "受限中"
            print(f"  {record.restricted_id}  {state}")
            print(f"    名称：{record.display_name}")
            print(f"    定位：{record.locator}")
            print(f"    命中：{'、'.join(record.reasons)}")
            print(f"    字节数：{record.byte_size}")
        print(
            "解除误报：experience-core import decide --restricted-id <id> "
            "--decision release --reason <理由>"
        )
        return EXIT_OK

    if args.import_command == "decide":
        service = _import_service(paths, SourceSelection(roots=(str(paths.data_dir),)))
        decision = ScreeningDecision(args.decision)
        decided = service.decide_restricted(
            args.restricted_id,
            decision=decision,
            reason=args.reason,
            context=_import_context(),
        )
        label = "已解除误报" if decision is ScreeningDecision.RELEASE else "已设为受限"
        print(f"{label}：{decided.restricted_id}")
        print(f"依据：{decided.reason}")
        print(f"时间：{decided.decided_at}")
        return EXIT_OK

    if args.import_command == "restrict-source":
        service = _import_service(paths, SourceSelection(roots=(str(paths.data_dir),)))
        record = service.restrict_source(
            args.source_id,
            args.source_version,
            reason=args.reason,
            context=_import_context(),
        )
        print(f"已设为受限：{record.restricted_id}")
        print(f"来源：{record.display_name}")
        print(f"依据：{args.reason}")
        return EXIT_OK

    raise InvalidInputError(f"unsupported import command: {args.import_command}")


def _format_store_status(paths: StoragePaths) -> str:
    """渲染存储状态：schema 版本与各表计数，并报告取不到的原文引用。

    读取前先做一致性校验：被外部改动版本号或缺表的库必须报错，而不是把损坏
    状态当作健康状态展示（规范 §3 的迁移验证要求）。
    """
    service = StorageService(paths)
    with service.open() as connection:
        schema.verify_consistency(connection.raw)
        version = schema.read_schema_version(connection.raw)
        applied = schema.read_applied_migrations(connection.raw)
        sources = SourceRepository(connection.raw).count_sources()
        branches = AssetRepository(connection.raw).count_branches()
        events = AuditRepository(connection.raw).count_events()
        idempotency = AuditRepository(connection.raw).count_idempotency_records()
        missing = service.unreadable_text_locators()
    lines = [
        f"数据库：{paths.database_path}",
        f"schema 版本：{version}",
        f"已应用迁移：{len(applied)} 个",
        f"源版本：{sources}",
        f"分支：{branches}",
        f"审计事件：{events}",
        f"幂等记录：{idempotency}",
    ]
    lines.append("原文引用全部可解析" if not missing else f"取不到的原文引用：{len(missing)} 项")
    return "\n".join(lines)


def _format_retention(paths: StoragePaths, *, days: int) -> str:
    """渲染原文保留期检查结果。

    只报告判定，**不执行任何删除**：云端未接通时不得依据尚不存在的云副本驱逐
    （验收 V31）。因此这里预期所有原文都是「继续保留」。
    """
    policy = RetentionPolicy(retention_days=days)
    now = datetime.fromisoformat(utc_now())
    service = StorageService(paths)
    with service.open() as connection:
        schema.verify_consistency(connection.raw)
        rows = connection.raw.execute(
            "SELECT locator, stored_at FROM source_text ORDER BY locator"
        ).fetchall()
    verdicts: dict[str, int] = {}
    overdue: list[str] = []
    for row in rows:
        stored_at = datetime.fromisoformat(str(row["stored_at"]))
        verdict = evaluate_retention(policy=policy, stored_at=stored_at, now=now)
        verdicts[verdict.value] = verdicts.get(verdict.value, 0) + 1
        if verdict is RetentionVerdict.RETAIN_NO_CLOUD_COPY:
            overdue.append(str(row["locator"]))
    lines = [
        f"保留期：{days} 天；云端副本状态：{policy.cloud_copy.value}",
        f"原文引用总数：{len(rows)}",
    ]
    lines.extend(f"  {name}：{count}" for name, count in sorted(verdicts.items()))
    if overdue:
        lines.append(
            f"已满保留期但因云端副本未确认而继续保留：{len(overdue)} 项（本命令不删除任何原文）"
        )
    lines.append("本次未执行任何删除或驱逐。")
    return "\n".join(lines)


def _format_history(
    paths: StoragePaths, *, kind: str, subject_id: str, limit: int, after: int | None = None
) -> str:
    """渲染某对象的有界历史；读取的是审计引用，不含原文正文。

    输出末尾在还有后续时给出继续标记，供调用方用 ``--after`` 继续读取；
    这样分页契约在真实入口上可用，而不是只存在于仓储层。
    """
    service = StorageService(paths)
    cursor = None if after is None else HistoryCursor(sequence=after)
    with service.open() as connection:
        schema.verify_consistency(connection.raw)
        page = AuditRepository(connection.raw).read_history_page(
            subject_kind=SubjectKind(kind),
            subject_id=subject_id,
            limit=limit,
            after=cursor,
        )
    lines = [f"{kind} {subject_id} 的历史（最多 {limit} 条）："]
    if not page.events:
        lines.append("  （无记录）")
    lines.extend(
        f"  {event.occurred_at} {event.action} r{event.subject_version} {event.detail or ''}".rstrip()
        for event in page.events
    )
    if page.next_cursor is not None:
        lines.append(f"  （还有更多记录，继续读取：--after {page.next_cursor.sequence}）")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """入口函数：解析参数、执行命令并集中处理可预期的失败。

    这里捕获 ``ExperienceCoreError`` 只把它转成退出码与脱敏提示，
    不把未知异常伪装成成功；未知异常继续向上抛出，由运行环境记录完整栈。

    退出码按错误码区分：输入/配置问题与存储故障不应共用一个码，否则运维无法
    区分「改一下参数」和「数据损坏」（docs/CODING_STANDARDS.md 第 2 节）。

    **参数解析阶段的失败也遵守 JSON 契约**：argparse 默认直接写 usage 到 stderr 并
    ``sys.exit``，那会让 ``--json`` 调用方拿到空 stdout、无法取得错误类型（Codex 复核
    C1）。因此这里拦截 ``SystemExit``，在 JSON 模式下补一条结构化错误对象。
    """
    parser = build_parser()
    wants_json = _requests_json(argv)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_INVALID_INPUT
        if wants_json and code != EXIT_OK:
            # 只有失败才需要补结构化错误；`--help`／`--version` 走的是成功退出。
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": ErrorCode.INVALID_INPUT.value,
                            "message": _parser_failure_hint(argv),
                        },
                    },
                    ensure_ascii=False,
                )
            )
        raise
    try:
        return _run(args)
    except ExperienceCoreError as exc:
        _logger.debug("command failed code=%s", exc.code.value, exc_info=True)
        if wants_json:
            # 与 knowledge 子命令的结构化错误保持同一形状，使调用方只需一套解析。
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {"code": exc.code.value, "message": exc.message},
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"错误：{exc.message}", file=sys.stderr)
        return EXIT_CODES.get(exc.code, EXIT_INVALID_INPUT)
    except sqlite3.DatabaseError as exc:
        # 底层 SQLite 错误必须以分类错误逃出，而不是 traceback 加退出码 1。
        #
        # 最典型的成因是**库比代码旧**：代码已到 v13 而库仍是 v12 时，查询会以
        # 「no such table: source_state」之类的 OperationalError 抛出。这不是数据损坏，
        # 而是需要先迁移；调用方要的是可预期错误与可执行动作，不是一段堆栈。
        # 无法从异常文本可靠区分「缺表」与「文件损坏」，因此统一提示两种可能。
        message = (
            "database could not be read; it may need migration to the current schema "
            f"or may be damaged (run 'store init' with this build to migrate). "
            f"底层错误：{exc}"
        )
        _logger.debug("sqlite error escaped the command boundary", exc_info=True)
        if wants_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {"code": ErrorCode.STORAGE_FAILED.value, "message": message},
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"错误：{message}", file=sys.stderr)
        return EXIT_CODES[ErrorCode.STORAGE_FAILED]


def _requests_json(argv: Sequence[str] | None) -> bool:
    """判断本次调用是否要求结构化输出。

    在解析失败时无法依赖已解析的命名空间，只能看原始参数。``argv`` 为 ``None`` 时
    argparse 会去读 ``sys.argv``（真实进程入口正是这样调用 ``main()``），因此这里也必须
    回退到 ``sys.argv``——只看入参会让真实 CLI 的 ``--json`` 失效，而单元测试里显式传
    列表又看不出这个差别（Codex C1 在安装后的可执行文件上复现，正是此因）。
    """
    effective = list(sys.argv[1:] if argv is None else argv)
    return "--json" in effective


def _parser_failure_hint(argv: Sequence[str] | None) -> str:
    """为参数解析失败生成一条脱敏、可读的原因说明。

    不转发 argparse 的完整 usage（它很长且含用法文本，不是错误原因）；只指出具体
    哪个参数不合法，使调用方能直接修正。取值来自参数本身，不含任何私人数据。
    """
    text = " ".join(argv or ())
    for option in ("--partition", "--origin", "--decision", "--statement-type", "--limit"):
        if option in text:
            return f"参数解析失败，请检查 {option} 的取值。（用法：experience-core --help）"
    return "参数解析失败，请检查命令与参数。（用法：experience-core --help）"


if __name__ == "__main__":  # pragma: no cover - 直接运行本模块时的入口
    sys.exit(main())
