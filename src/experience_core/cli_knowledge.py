"""共享知识库的统一 CLI：DSH 与 Codex 调用同一实现、访问同一库。

设计要点（任务书 §节点二「双 Agent 接入」）：

- **一个入口，一份实现**：两个 Agent 都执行本模块的同一组子命令；没有任何一边拥有
  私有代码路径，因此「同一状态与预算」由实现保证，而不是靠双方约定。
- **结构化 JSON 输出**：``--json`` 时 stdout 只输出一个 JSON 对象，字段名即对外契约；
  诊断走 stderr，不污染 stdout。未指定时输出给人看的中文文本。
- **失败不伪装为空结果**：错误以稳定 ``error.code`` 返回并配非零退出码，退出码取自
  ``experience_core.exitcodes``，与既有 CLI 完全一致。空结果与权限／存储错误明确区分
  （docs/EXTENSION_CONTRACTS.md 第 2、6 节）。
- **状态过滤在实现层**：``search-index`` 默认排除待审与停用条目，调用方不传任何参数
  也拿不到未审定内容。
- **不读正文**：``search-index``／``profile`` 的响应里没有正文字段；正文只能经
  ``read-body`` 按选中的 ID 与修订读取。
- **能力按子命令绑定**：``submit`` 只拿到 ``INGEST``（忠实无冲突内容可自动入库），
  ``review`` 只拿到 ``REVIEW``。两者互不包含，因此提交路径无法批准待审提案。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import uuid4

from experience_core.application.config import load_config
from experience_core.application.knowledge import (
    BodyResult,
    IndexEntry,
    IndexPage,
    KnowledgeService,
    Profile,
    SubmitResult,
    serialize_response,
)
from experience_core.application.knowledge_retrieval import KnowledgeRetrievalService
from experience_core.application.knowledge_summary import SummaryService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import (
    LINK_UPSTREAM_ACTION,
    REGISTER_SOURCE_ACTION,
    RETAG_ASSET_ACTION,
    WriteCoordinator,
)
from experience_core.cli_integrity import verify_cli_storage
from experience_core.domain.candidates import (
    CandidateAssembly,
    CandidateChange,
    parse_changes_payload,
)
from experience_core.domain.evidence import (
    EvidenceCitationInput,
    SourceUpstreamInput,
    parse_citations_payload,
)
from experience_core.domain.knowledge import (
    CONTRACT_VERSION,
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
    require_asset_id,
)
from experience_core.domain.retrieval import (
    DuplicateMatchRequest,
    RetrievalMode,
    RetrievalRequest,
    TimeField,
    parse_loaded_references,
)
from experience_core.domain.storage import AssertionBasis, EvidenceRole, StatementType
from experience_core.domain.summary import parse_summary_definition_payload
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import ExperienceCoreError, InvalidInputError
from experience_core.exitcodes import (
    EXIT_CODES,
    EXIT_INVALID_INPUT,
    EXIT_OK,
)
from experience_core.validation import compute_fingerprint

# 本机单用户入口绑定的主体标识；身份由入口确定，不接受载荷自报。
LOCAL_SUBJECT_ID: Final = "local-user"

# 对外契约版本从 domain 导入（唯一来源），不在此重复定义：否则计量与输出、
# 应用层与入口之间可能出现两个不同的取值。


@dataclass(frozen=True, slots=True)
class _Emitter:
    """统一输出器：结果写 stdout，诊断写 stderr。"""

    as_json: bool

    def ok(self, payload: dict[str, object], human: str) -> None:
        if self.as_json:
            # 与预算计量共用同一个序列化函数：两处若各写一份 dumps，声明上限就可能
            # 与真实输出不符（Codex 复核 R3）。
            print(serialize_response(payload))
        else:
            print(human)


def add_knowledge_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """把 ``knowledge`` 子命令族挂到主解析器上。

    只声明参数与取值约束；不在此处读取配置或打开数据库，因此 ``--help`` 无副作用
    （docs/CODING_STANDARDS.md 第 2 节：模块导入不启动业务副作用）。
    """
    parser = subparsers.add_parser(
        "knowledge",
        help="共享知识库（个人记忆与通用知识分区共用；DSH 与 Codex 使用同一入口）",
        description=(
            "共享知识库统一入口。两个 Agent 都调用本命令，访问同一数据目录、"
            "遵循同一状态与预算规则。加 --json 取得结构化结果。"
        ),
    )
    sub = parser.add_subparsers(dest="knowledge_command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", type=_path_argument, default=None)
    common.add_argument("--config-file", type=_path_argument, default=None)
    common.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="输出单行 JSON 对象（结构化结果，供 Agent 调用）",
    )

    material_parser = sub.add_parser(
        "register-source", parents=[common], help="登记一份选定的实际材料及已知上游来源"
    )
    material_parser.add_argument("--source-id", required=True)
    material_parser.add_argument("--source-name", required=True)
    material_parser.add_argument("--source-file", type=_path_argument, required=True)
    material_parser.add_argument("--source-uri", default=None)
    material_parser.add_argument("--occurred-at", default=None, help="已知发生时间，带时区 ISO8601")
    material_parser.add_argument(
        "--mentioned-at", default=None, help="材料提及时间，带时区 ISO8601"
    )
    material_parser.add_argument("--derived-from-source-id", default=None)
    material_parser.add_argument("--derived-from-source-version", type=int, default=None)
    material_parser.add_argument("--idempotency-key", default=None)

    upstream_parser = sub.add_parser(
        "link-upstream",
        parents=[common],
        help="为派生材料登记已核实的上游来源版本",
    )
    upstream_parser.add_argument("--source-id", required=True, help="派生材料自身的来源 ID")
    upstream_parser.add_argument("--source-version", type=int, required=True)
    upstream_parser.add_argument(
        "--upstream-file",
        type=_path_argument,
        required=True,
        help="上游清单 JSON 数组，含 source_id、source_version，可附 status 和 note",
    )
    upstream_parser.add_argument("--idempotency-key", default=None)

    upstream_read = sub.add_parser(
        "source-upstreams",
        parents=[common],
        help="按来源版本读取已声明上游与引用它的下游材料（汇编来源追溯）",
    )
    upstream_read.add_argument("--source-id", required=True)
    upstream_read.add_argument("--source-version", type=int, required=True)

    retag_parser = sub.add_parser(
        "retag",
        parents=[common],
        help="只改标签（可选标题／摘要），正文、来源、角色与引用原样保留并形成新修订",
    )
    retag_parser.add_argument("--asset-id", required=True)
    retag_parser.add_argument("--tag", action="append", default=None, dest="tags")
    retag_parser.add_argument("--title", default=None)
    retag_parser.add_argument("--summary", default=None)
    retag_parser.add_argument("--expected-revision", type=int, required=True)
    retag_parser.add_argument("--expected-formal-revision", type=int, required=True)
    retag_parser.add_argument(
        "--allow-blocking-candidates",
        action="store_true",
        help="确认承担「使基于当前正式修订的待审候选无法再批准」的后果后继续整理",
    )
    retag_parser.add_argument("--idempotency-key", default=None)

    _add_retrieval_parsers(sub, common)
    _add_summary_parsers(sub, common)

    profile_parser = sub.add_parser(
        "profile", parents=[common], help="读取简介（默认只聚合 personal，不含正文）"
    )
    profile_parser.add_argument(
        "--max-items", type=int, default=None, help="每个分区最多取多少条（默认 12）"
    )
    profile_parser.add_argument(
        "--partition",
        action="append",
        choices=[item.value for item in KnowledgePartition],
        default=None,
        dest="partitions",
        help="要聚合的分区，可重复；省略时只聚合 personal（通用知识按任务查索引）",
    )

    index_parser = sub.add_parser(
        "search-index", parents=[common], help="查询索引（默认最多 5 条，不含正文）"
    )
    index_parser.add_argument(
        "--partition",
        choices=[item.value for item in KnowledgePartition],
        default=None,
        help="限定分区；省略则两个分区一起查",
    )
    index_parser.add_argument("--query", default=None, help="关键词（字面子串，非语义检索）")
    index_parser.add_argument("--tag", default=None, help="按标签过滤")
    index_parser.add_argument("--limit", type=int, default=None)
    index_parser.add_argument("--cursor", default=None, help="上一页返回的 next_cursor")
    index_parser.add_argument(
        "--include-pending",
        action="store_true",
        help="一并查看待审修订（默认不返回，避免未审定内容混入）",
    )
    index_parser.add_argument(
        "--include-retired", action="store_true", help="一并查看已停用条目（默认不返回）"
    )
    index_parser.add_argument(
        "--include-invalidated", action="store_true", help="显式回查依据已失效的条目"
    )

    body_parser = sub.add_parser(
        "read-body",
        parents=[common],
        help="按 ID 与修订读取正文（索引之外的唯一正文入口）",
    )
    body_parser.add_argument("--asset-id", required=True)
    body_parser.add_argument("--revision", type=int, required=True)

    submit_parser = sub.add_parser(
        "submit", parents=[common], help="提交一条知识（按规则决定直接入库或待审）"
    )
    submit_parser.add_argument("--asset-id", required=True)
    submit_parser.add_argument(
        "--partition", required=True, choices=[item.value for item in KnowledgePartition]
    )
    submit_parser.add_argument(
        "--origin",
        required=True,
        choices=[item.value for item in KnowledgeOrigin],
        help="faithful=忠实无冲突转述；correction=更正既有条目；inference=新推断",
    )
    submit_parser.add_argument("--title", required=True)
    submit_parser.add_argument("--summary", required=True)
    submit_parser.add_argument("--tag", action="append", default=None, dest="tags")
    submit_parser.add_argument(
        "--body-file",
        type=_path_argument,
        required=True,
        help="正文文件（UTF-8）；用文件而不是参数，避免正文进入命令行历史",
    )
    submit_parser.add_argument("--source-name", required=True, help="来源显示名（可追溯依据）")
    submit_parser.add_argument("--source-uri", default=None)
    submit_parser.add_argument("--expected-revision", type=int, default=None)
    submit_parser.add_argument(
        "--supersedes-revision",
        type=int,
        default=None,
        help="被更正的修订号；给出即构成冲突修订，必然待审",
    )
    submit_parser.add_argument(
        "--statement-type",
        choices=[item.value for item in StatementType],
        default=StatementType.FACT.value,
    )
    submit_parser.add_argument(
        "--assertion-basis",
        choices=[item.value for item in AssertionBasis],
        default=AssertionBasis.UNKNOWN.value,
        help=(
            "谁在说这句话：unknown=未记录；user_direct=用户决定／声明；author=作者声明；"
            "ai_inference=AI 推断；fixer_selftest=修复方自测；independent=独立验证"
        ),
    )
    submit_parser.add_argument(
        "--verification-scope",
        default=None,
        help="验证覆盖的范围／环境；声明 independent 时必填",
    )
    submit_parser.add_argument(
        "--changes-file",
        type=_path_argument,
        default=None,
        help="差异清单 JSON 文件；更新已有正式正文时必填，核对完整候选及全部删改",
    )
    submit_parser.add_argument(
        "--expected-formal-revision",
        type=int,
        default=None,
        help="组装候选使用的正式修订；与最新候选的 --expected-revision 分开检查",
    )
    submit_parser.add_argument(
        "--evidence-role",
        action="append",
        default=None,
        dest="evidence_roles",
        metavar="SOURCE_ID:VERSION:ROLE[:NOTE]",
        help=(
            "可重复；登记某来源在这条修订里的证据角色"
            "（primary／summary／unresolved／supporting／self_archive）"
        ),
    )
    submit_parser.add_argument(
        "--citations-file",
        type=_path_argument,
        default=None,
        help="完整逐项引用 JSON 清单；正文与原文定位按 Unicode 字符半开区间记录",
    )
    submit_parser.add_argument(
        "--idempotency-key",
        default=None,
        help="重复提交时用同一个键；省略则按内容生成，同内容重提会被安全复用",
    )

    pending_parser = sub.add_parser("list-pending", parents=[common], help="列出待裁定的候选修订")
    pending_parser.add_argument("--limit", type=int, default=20)

    review_parser = sub.add_parser(
        "review", parents=[common], help="裁定一个待审修订（批准会另写正式修订）"
    )
    review_parser.add_argument("--asset-id", required=True)
    review_parser.add_argument("--revision", type=int, required=True)
    review_parser.add_argument(
        "--decision", required=True, choices=[item.value for item in ReviewDecision]
    )
    review_parser.add_argument("--reason", required=True, help="裁定依据，记入留痕")
    review_parser.add_argument("--idempotency-key", default=None)

    retire_parser = sub.add_parser(
        "retire", parents=[common], help="停用条目（简介与检索不再引用，历史仍可回查）"
    )
    retire_parser.add_argument("--asset-id", required=True)
    retire_parser.add_argument("--idempotency-key", default=None)

    restore_parser = sub.add_parser("restore", parents=[common], help="恢复已停用的条目")
    restore_parser.add_argument("--asset-id", required=True)
    restore_parser.add_argument("--idempotency-key", default=None)

    history_parser = sub.add_parser(
        "history", parents=[common], help="读取某条目的审计历史（有界分页）"
    )
    history_parser.add_argument("--asset-id", required=True)
    history_parser.add_argument("--limit", type=int, default=20)
    history_parser.add_argument("--after", type=int, default=None)

    formal_parser = sub.add_parser(
        "formal-text",
        parents=[common],
        help="读取当前**正式**全文与修订号（组装候选的基准）",
    )
    formal_parser.add_argument("--asset-id", required=True)

    candidate_parser = sub.add_parser(
        "assemble-candidate",
        parents=[common],
        help="用正式全文核对一份完整候选，返回差异与长期约束核对结果",
    )
    candidate_parser.add_argument("--asset-id", required=True)
    candidate_parser.add_argument(
        "--body-file",
        type=_path_argument,
        required=True,
        help="**完整**候选正文文件（UTF-8）；只给增量会在核对时被检出为未声明的删除",
    )
    candidate_parser.add_argument(
        "--changes-file",
        type=_path_argument,
        required=True,
        help="差异清单 JSON 文件（UTF-8 数组，元素含 kind／anchor／replacement／basis）",
    )
    candidate_parser.add_argument(
        "--expected-revision",
        type=int,
        default=None,
        help="调用方以为的正式基准修订；与当前正式修订不符时报冲突",
    )

    sources_parser = sub.add_parser(
        "sources", parents=[common], help="列出某修订引用的来源、证据角色与当前有效性"
    )
    sources_parser.add_argument("--asset-id", required=True)
    sources_parser.add_argument("--revision", type=int, required=True)
    sources_parser.add_argument("--limit", type=int, default=None)
    sources_parser.add_argument("--cursor", default=None)

    citations_parser = sub.add_parser(
        "citations", parents=[common], help="按确切修订读取结论与源原文的定位关系"
    )
    citations_parser.add_argument("--asset-id", required=True)
    citations_parser.add_argument("--revision", type=int, required=True)
    citations_parser.add_argument("--limit", type=int, default=None)
    citations_parser.add_argument("--cursor", default=None)

    changes_parser = sub.add_parser(
        "changes", parents=[common], help="按确切修订回查已保存的差异、依据及正式基础"
    )
    changes_parser.add_argument("--asset-id", required=True)
    changes_parser.add_argument("--revision", type=int, required=True)
    changes_parser.add_argument("--limit", type=int, default=None)
    changes_parser.add_argument("--cursor", default=None)

    affected_parser = sub.add_parser(
        "affected", parents=[common], help="列出引用了某来源版本的知识修订（含待审与停用）"
    )
    affected_parser.add_argument("--source-id", required=True)
    affected_parser.add_argument("--source-version", type=int, required=True)

    for name, help_text in (
        ("invalidate-source", "把来源标为失效（保留历史，不再作为当前有效依据）"),
        ("restore-source", "恢复来源为有效（同样留痕）"),
    ):
        source_parser = sub.add_parser(name, parents=[common], help=help_text)
        source_parser.add_argument("--source-id", required=True)
        source_parser.add_argument("--source-version", type=int, required=True)
        source_parser.add_argument("--reason", required=True, help="依据，记入留痕")
        source_parser.add_argument("--idempotency-key", default=None)


def _path_argument(raw: str) -> Path:
    """把命令行路径参数转为 ``Path``，并拒绝空白取值。

    ``Path("")`` 会规范化为 ``"."``，因此空白必须在解析阶段就拒绝，否则空参数会被
    静默当成当前目录（docs/PYTHON_STYLE.md 第 4 节）。
    """
    if not raw.strip():
        raise argparse.ArgumentTypeError("路径不能为空")
    return Path(raw)


def _storage_paths(args: argparse.Namespace) -> StoragePaths:
    config = load_config(data_dir=args.data_dir, config_file=args.config_file)
    return StoragePaths(data_dir=config.data_dir)


def _write_context(*, with_review: bool, with_ingest: bool = False) -> WriteContext:
    """绑定本次调用的能力集合。

    审核与入库能力互不包含，且都只在对应子命令授予：
    - ``review`` 子命令才给 ``REVIEW``；
    - ``submit`` 子命令只给 ``INGEST``。
    因此「提交路径无法批准待审提案」是能力边界，而不是调用方纪律。
    """
    capabilities = {Capability.READ, Capability.WRITE}
    if with_review:
        capabilities.add(Capability.REVIEW)
    if with_ingest:
        capabilities.add(Capability.INGEST)
    return WriteContext(
        subject_id=LOCAL_SUBJECT_ID,
        capabilities=frozenset(capabilities),
        trace_id=f"knowledge-{uuid4().hex[:12]}",
    )


def _add_retrieval_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], common: argparse.ArgumentParser
) -> None:
    recall = sub.add_parser("recall", parents=[common], help="有界中文检索并读取带依据的原文摘录")
    recall.add_argument("--query", required=True)
    recall.add_argument("--partition", choices=[item.value for item in KnowledgePartition])
    recall.add_argument("--exact", action="append", dest="exact_terms", default=None)
    recall.add_argument(
        "--time-field",
        choices=[item.value for item in TimeField],
        default=TimeField.OCCURRED_AT.value,
    )
    recall.add_argument("--time-start", default=None, help="带时区的包含起点")
    recall.add_argument("--time-end", default=None, help="带时区的不含终点")
    recall.add_argument("--reference-at", default=None, help="解释相对时间所用的明确时刻")
    recall.add_argument("--timezone", default=None, help="解释相对时间所用的时区")
    recall.add_argument("--loaded-file", type=_path_argument, default=None, help="已加载定位 JSON")

    duplicates = sub.add_parser(
        "match-duplicates", parents=[common], help="按选定正文查找重复候选，只提示比对"
    )
    duplicates.add_argument("--text-file", required=True, type=_path_argument)
    duplicates.add_argument(
        "--partition", required=True, choices=[item.value for item in KnowledgePartition]
    )
    duplicates.add_argument("--source-id", default=None)
    duplicates.add_argument("--source-version", type=int, default=None)
    duplicates.add_argument("--exclude-asset-id", default=None)
    for parser in (recall, duplicates):
        parser.add_argument("--asset-id", action="append", dest="asset_ids", default=None)
        parser.add_argument(
            "--mode", choices=[item.value for item in RetrievalMode], default="local-expanded"
        )
        parser.add_argument("--limit", type=int, default=5)
        parser.add_argument("--candidate-limit", type=int, default=100)
        parser.add_argument("--cursor", default=None)


def _add_summary_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], common: argparse.ArgumentParser
) -> None:
    configure = sub.add_parser(
        "summary-configure", parents=[common], help="配置长期摘要的问题与明确正式资料范围"
    )
    configure.add_argument("--definition-file", type=_path_argument, required=True)
    configure.add_argument("--expected-definition-revision", type=int, default=None)
    configure.add_argument("--idempotency-key", default=None)
    refresh = sub.add_parser(
        "summary-refresh", parents=[common], help="按所选正式材料的变化自动刷新完整摘要"
    )
    refresh.add_argument("--idempotency-key", default=None)
    read = sub.add_parser("summary-read", parents=[common], help="读取摘要或回退到当前有效底层材料")
    read.add_argument("--revision", type=int, default=None, help="显式读取历史摘要修订")
    for parser in (configure, refresh, read):
        parser.add_argument("--summary-id", required=True)


def _key(*, action: str, scope: str) -> IdempotencyKey:
    """构造幂等键：``action`` 是稳定操作名，``scope`` 由调用方或内容决定。

    服务层会在此基础上派生 ``-source`` / ``-revision`` 子范围，因此同一个业务请求
    的两次写入共用一把逻辑键，而不会互相覆盖。
    """
    return IdempotencyKey(subject_id=LOCAL_SUBJECT_ID, action=action, scope=scope)


def run_knowledge(args: argparse.Namespace) -> int:
    """执行 knowledge 子命令；返回进程退出码。

    只把 ``ExperienceCoreError`` 转成结构化错误与非零退出码；未知异常继续向上抛出，
    不伪装成成功（docs/CODING_STANDARDS.md 第 5 节）。
    """
    emitter = _Emitter(as_json=bool(args.as_json))
    try:
        return _dispatch(args, emitter)
    except ExperienceCoreError as exc:
        if emitter.as_json:
            print(
                json.dumps(
                    {"ok": False, "error": {"code": exc.code.value, "message": exc.message}},
                    ensure_ascii=False,
                )
            )
        else:
            print(f"错误：{exc.message}", file=sys.stderr)
        return EXIT_CODES.get(exc.code, EXIT_INVALID_INPUT)


def _dispatch(args: argparse.Namespace, emitter: _Emitter) -> int:
    paths = _storage_paths(args)
    storage = StorageService(paths)
    # 所有 knowledge 子命令共用同一只读预检；不能因某条命令只碰部分表，就把
    # 整个数据目录的缺表或版本矛盾当作健康状态。
    verify_cli_storage(storage)
    service = KnowledgeService(storage)
    command = args.knowledge_command

    if command == "register-source":
        return _run_register_source(args, emitter, service.storage)

    if command == "link-upstream":
        return _run_link_upstream(args, emitter, service)

    if command == "retag":
        return _run_retag(args, emitter, service)

    if command == "source-upstreams":
        items = service.source_upstreams(
            source_id=args.source_id, source_version=args.source_version
        )
        emitter.ok(
            {
                "contract_version": CONTRACT_VERSION,
                "source_upstreams": {
                    "source": {
                        "source_id": args.source_id,
                        "source_version": args.source_version,
                    },
                    "items": list(items),
                },
            },
            json.dumps(list(items), ensure_ascii=False, indent=2),
        )
        return EXIT_OK

    if command in {"recall", "match-duplicates"}:
        return _run_retrieval(args, emitter, service.storage)

    if command in {"summary-configure", "summary-refresh", "summary-read"}:
        return _run_summary(args, emitter, service.storage)

    if command == "profile":
        # 省略 --partition 时只聚合 personal：简介是每轮对话的个人背景，通用知识应当
        # 按任务查索引取用，而不是常态注入（Codex 复核 R2）。
        selected = (
            (KnowledgePartition.PERSONAL,)
            if not args.partitions
            else tuple(KnowledgePartition(value) for value in args.partitions)
        )
        profile = service.profile(
            max_items=args.max_items if args.max_items else 12,
            partitions=selected,
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "profile": profile.to_json()},
            _human_profile(profile),
        )
        return EXIT_OK

    if command == "search-index":
        page = service.search_index(
            partition=None if args.partition is None else KnowledgePartition(args.partition),
            query=args.query,
            tag=args.tag.casefold() if args.tag else None,
            limit=args.limit,
            cursor=args.cursor,
            include_pending=args.include_pending,
            include_retired=args.include_retired,
            include_invalidated=args.include_invalidated,
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "index": page.to_json()},
            _human_index(page),
        )
        return EXIT_OK

    if command == "read-body":
        body = service.read_body(require_asset_id(args.asset_id), args.revision)
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "body": body.to_json()},
            _human_body(body),
        )
        return EXIT_OK

    if command == "submit":
        return _run_submit(args, emitter, service)

    if command == "list-pending":
        entries = service.pending(limit=args.limit)
        emitter.ok(
            {
                "contract_version": CONTRACT_VERSION,
                "pending": [entry.to_json() for entry in entries],
            },
            _human_pending(entries),
        )
        return EXIT_OK

    if command == "review":
        return _run_review(args, emitter, service)

    if command in {"retire", "restore"}:
        asset_id = require_asset_id(args.asset_id)
        retired = command == "retire"
        action = "knowledge.retire" if retired else "knowledge.restore"
        outcome = service.set_state(
            context=_write_context(with_review=False),
            key=_key(
                action=action,
                scope=_per_call_scope(
                    action=action, asset_id=asset_id, explicit=args.idempotency_key
                ),
            ),
            asset_id=asset_id,
            retired=retired,
        )
        label = "已停用" if retired else "已恢复"
        emitter.ok(
            {
                "contract_version": CONTRACT_VERSION,
                "status": outcome.status.value,
                "asset_id": asset_id,
                "action": outcome.action,
                "reference": outcome.reference,
                "trace_id": outcome.trace_id,
            },
            f"{label}：{asset_id}（{outcome.status.value}）",
        )
        return EXIT_OK

    if command == "history":
        events = service.history(
            asset_id=require_asset_id(args.asset_id), limit=args.limit, after=args.after
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "history": list(events)},
            _human_history(events),
        )
        return EXIT_OK

    if command == "formal-text":
        formal = service.formal_snapshot(require_asset_id(args.asset_id))
        emitter.ok(
            {
                "contract_version": CONTRACT_VERSION,
                "formal": formal.to_json(),
            },
            f"{args.asset_id} 当前正式修订 r{formal.revision}，"
            f"最新修订 r{formal.latest_revision}\n---\n{formal.body}",
        )
        return EXIT_OK

    if command == "assemble-candidate":
        changes = _read_changes(args.changes_file)
        assembly = service.assemble(
            asset_id=require_asset_id(args.asset_id),
            candidate_body=_read_body_file(args.body_file),
            changes=changes,
            expected_base_revision=args.expected_revision,
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "candidate": assembly.to_json()},
            _human_candidate(assembly),
        )
        return EXIT_OK

    if command == "sources":
        source_page = service.source_page(
            require_asset_id(args.asset_id), args.revision, limit=args.limit, cursor=args.cursor
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "sources": source_page.to_json()},
            json.dumps(source_page.to_json(), ensure_ascii=False, indent=2),
        )
        return EXIT_OK

    if command == "citations":
        citation_page = service.citation_page(
            require_asset_id(args.asset_id), args.revision, limit=args.limit, cursor=args.cursor
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "citations": citation_page.to_json()},
            json.dumps(citation_page.to_json(), ensure_ascii=False, indent=2),
        )
        return EXIT_OK

    if command == "changes":
        change_page = service.change_page(
            require_asset_id(args.asset_id), args.revision, limit=args.limit, cursor=args.cursor
        )
        emitter.ok(
            {"contract_version": CONTRACT_VERSION, "changes": change_page.to_json()},
            json.dumps(change_page.to_json(), ensure_ascii=False, indent=2),
        )
        return EXIT_OK

    if command == "affected":
        affected_entries = service.affected_by_source(
            source_id=args.source_id, source_version=args.source_version
        )
        emitter.ok(
            {
                "contract_version": CONTRACT_VERSION,
                "affected": [entry.to_json() for entry in affected_entries],
            },
            _human_affected(affected_entries),
        )
        return EXIT_OK

    if command in {"invalidate-source", "restore-source"}:
        invalidated = command == "invalidate-source"
        action = "knowledge.source.invalidate" if invalidated else "knowledge.source.restore"
        outcome = service.set_source_state(
            context=_write_context(with_review=False),
            key=_key(
                action=action,
                scope=_per_call_scope(
                    action=action,
                    asset_id=f"{args.source_id}:v{args.source_version}",
                    explicit=args.idempotency_key,
                ),
            ),
            source_id=args.source_id,
            source_version=args.source_version,
            invalidated=invalidated,
            reason=args.reason,
        )
        label = "已标为失效" if invalidated else "已恢复为有效"
        emitter.ok(
            {
                "contract_version": CONTRACT_VERSION,
                "status": outcome.status.value,
                "source_id": args.source_id,
                "source_version": args.source_version,
                "action": outcome.action,
                "reference": outcome.reference,
                "trace_id": outcome.trace_id,
            },
            f"{label}：{args.source_id} v{args.source_version}（{outcome.status.value}）",
        )
        return EXIT_OK

    raise InvalidInputError(f"unsupported knowledge command: {command}")


def _read_body_file(path: Path) -> str:
    """读取 UTF-8 正文文件；不存在／坏编码／空内容都明确报错。"""
    if not path.is_file():
        raise InvalidInputError(f"正文文件不存在：{path}")
    try:
        # 按字节读取再解码：``read_text`` 会做通用换行转换，把 CRLF／CR 归一化为 LF，
        # 从而静默改写正式正文。技能入口已按同样方式保留原文。
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidInputError(f"正文文件必须是 UTF-8 编码：{path}") from exc
    except OSError as exc:
        raise InvalidInputError(f"正文文件无法读取：{path}") from exc
    if not text.strip():
        raise InvalidInputError("正文不能为空。")
    return text


def _parse_upstream_file(path: Path) -> tuple[SourceUpstreamInput, ...]:
    """把上游清单 JSON 收窄为具名结构；未知字段与非法版本都明确报错。"""
    payload = _read_json_file(path, label="上游清单")
    if not isinstance(payload, list) or not payload:
        raise InvalidInputError("上游清单须为非空 JSON 数组。")
    allowed = {"source_id", "source_version", "note", "status"}
    result: list[SourceUpstreamInput] = []
    for item in payload:
        if not isinstance(item, dict) or not set(item) <= allowed:
            raise InvalidInputError(
                "上游项须为对象，且只含 source_id／source_version／note／status。"
            )
        if "source_id" not in item or "source_version" not in item:
            raise InvalidInputError("上游项必须给出 source_id 与 source_version。")
        if "status" in item and not isinstance(item["status"], str):
            raise InvalidInputError("上游 status 必须是字符串。")
        result.append(
            SourceUpstreamInput(
                parent_source_id=item["source_id"],
                parent_source_version=item["source_version"],
                note=item.get("note"),
                status=item.get("status"),
            )
        )
    return tuple(result)


def _run_link_upstream(
    args: argparse.Namespace, emitter: _Emitter, service: KnowledgeService
) -> int:
    """登记派生材料的多个上游；只写关系表，不复制正文、不改动正式结论。"""
    parents = _parse_upstream_file(args.upstream_file)
    scope = "link-upstream:" + compute_fingerprint(
        json.dumps(
            {
                "source_id": args.source_id,
                "source_version": args.source_version,
                "parents": [
                    {
                        "source_id": item.parent_source_id,
                        "source_version": item.parent_source_version,
                        "note": item.note,
                    }
                    for item in parents
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    )
    outcome = service.link_upstream(
        context=_write_context(with_review=False),
        key=_key(
            action=LINK_UPSTREAM_ACTION, scope=_scoped_idempotency(args.idempotency_key, scope)
        ),
        source_id=args.source_id,
        source_version=args.source_version,
        parents=parents,
    )
    emitter.ok(
        {
            "contract_version": CONTRACT_VERSION,
            "status": outcome.status.value,
            "source": {"source_id": args.source_id, "source_version": args.source_version},
            "upstreams": len(parents),
            "action": outcome.action,
            "reference": outcome.reference,
            "trace_id": outcome.trace_id,
        },
        f"已登记上游 {len(parents)} 项：{args.source_id} v{args.source_version}"
        f"（{outcome.status.value}）",
    )
    return EXIT_OK


def _run_retag(args: argparse.Namespace, emitter: _Emitter, service: KnowledgeService) -> int:
    """只改标签与可选元信息；不重新登记正文，因此不产生第二份正文来源。"""
    asset_id = require_asset_id(args.asset_id)
    tags = tuple(args.tags or ())
    scope = "retag:" + compute_fingerprint(
        json.dumps(
            {
                "asset_id": asset_id,
                "tags": list(tags),
                "title": args.title,
                "summary": args.summary,
                "expected_revision": args.expected_revision,
                "expected_formal_revision": args.expected_formal_revision,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    )
    result = service.retag(
        context=_write_context(with_review=False, with_ingest=True),
        key=_key(action=RETAG_ASSET_ACTION, scope=_scoped_idempotency(args.idempotency_key, scope)),
        asset_id=asset_id,
        tags=tags,
        expected_revision=args.expected_revision,
        expected_formal_revision=args.expected_formal_revision,
        title=args.title,
        summary=args.summary,
        allow_blocking_candidates=bool(args.allow_blocking_candidates),
    )
    emitter.ok(
        {"contract_version": CONTRACT_VERSION, "retag": result.to_json()},
        _human_submit(result),
    )
    return EXIT_OK


def _run_register_source(
    args: argparse.Namespace, emitter: _Emitter, storage: StorageService
) -> int:
    """登记明确选定材料，保存原始字节，不把换行标准化后的文本冒充原文件。"""
    try:
        payload = args.source_file.read_bytes()
    except OSError as exc:
        raise InvalidInputError(f"来源文件无法读取：{args.source_file}") from exc
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidInputError("来源文件必须是 UTF-8 编码。") from exc
    if not text.strip():
        raise InvalidInputError("来源材料不能为空。")
    request = {
        "source_id": args.source_id,
        "display_name": args.source_name,
        "origin_uri": args.source_uri,
        "body_fingerprint": compute_fingerprint(payload),
        "derived_from_source_id": args.derived_from_source_id,
        "derived_from_source_version": args.derived_from_source_version,
    }
    # 未使用新增时间选项的旧请求保持默认键；显式时间则必须参与结果身份。
    if args.occurred_at is not None:
        request["occurred_at"] = args.occurred_at
    if args.mentioned_at is not None:
        request["mentioned_at"] = args.mentioned_at
    default_scope = "source:" + compute_fingerprint(
        json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    outcome = WriteCoordinator(storage).register_source(
        context=_write_context(with_review=False),
        key=_key(
            action=REGISTER_SOURCE_ACTION,
            scope=_scoped_idempotency(args.idempotency_key, default_scope),
        ),
        source_id=args.source_id,
        display_name=args.source_name,
        payload=payload,
        origin_uri=args.source_uri,
        derived_from_source_id=args.derived_from_source_id,
        derived_from_source_version=args.derived_from_source_version,
        occurred_at=args.occurred_at,
        mentioned_at=args.mentioned_at,
    )
    emitter.ok(
        {
            "contract_version": CONTRACT_VERSION,
            "status": outcome.status.value,
            "source": {"source_id": args.source_id, "source_version": outcome.revision},
            "reference": outcome.reference,
            "event_id": outcome.event_id,
            "trace_id": outcome.trace_id,
        },
        f"已登记材料：{args.source_id} v{outcome.revision}（{outcome.status.value}）",
    )
    return EXIT_OK


def _run_retrieval(args: argparse.Namespace, emitter: _Emitter, storage: StorageService) -> int:
    retrieval = KnowledgeRetrievalService(storage)
    asset_ids = tuple(require_asset_id(value) for value in args.asset_ids or ())
    if args.knowledge_command == "recall":
        loaded = (
            ()
            if args.loaded_file is None
            else parse_loaded_references(_read_json_file(args.loaded_file, label="已加载定位"))
        )
        page = retrieval.search(
            RetrievalRequest(
                query=args.query,
                partition=None if args.partition is None else KnowledgePartition(args.partition),
                asset_ids=asset_ids,
                mode=RetrievalMode(args.mode),
                exact_terms=tuple(args.exact_terms or ()),
                time_field=TimeField(args.time_field),
                time_start=args.time_start,
                time_end=args.time_end,
                reference_at=args.reference_at,
                timezone=args.timezone,
                limit=args.limit,
                candidate_limit=args.candidate_limit,
                cursor=args.cursor,
                loaded_references=loaded,
            )
        )
        payload = page.to_json()
        key = "recall"
    else:
        duplicate_page = retrieval.match_duplicates(
            DuplicateMatchRequest(
                text=_read_body_file(args.text_file),
                partition=KnowledgePartition(args.partition),
                source_id=args.source_id,
                source_version=args.source_version,
                exclude_asset_id=(
                    None
                    if args.exclude_asset_id is None
                    else require_asset_id(args.exclude_asset_id)
                ),
                asset_ids=asset_ids,
                mode=RetrievalMode(args.mode),
                limit=args.limit,
                candidate_limit=args.candidate_limit,
                cursor=args.cursor,
            )
        )
        payload = duplicate_page.to_json()
        key = "duplicates"
    emitter.ok(
        {"contract_version": CONTRACT_VERSION, key: payload},
        json.dumps(payload, ensure_ascii=False, indent=2),
    )
    return EXIT_OK


def _run_summary(args: argparse.Namespace, emitter: _Emitter, storage: StorageService) -> int:
    summaries = SummaryService(storage)
    summary_id = require_asset_id(args.summary_id)
    if args.knowledge_command == "summary-configure":
        definition = parse_summary_definition_payload(
            _read_json_file(args.definition_file, label="摘要定义")
        )
        request = {
            "summary_id": summary_id,
            "definition": definition.to_json(),
            "expected_definition_revision": args.expected_definition_revision,
        }
        scope = "summary-configure:" + compute_fingerprint(
            json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
        )
        configured = summaries.configure(
            context=_write_context(with_review=False, with_ingest=True),
            key=_key(
                action="knowledge.summary.configure",
                scope=_scoped_idempotency(args.idempotency_key, scope),
            ),
            summary_id=summary_id,
            question=definition.question,
            scope=definition.scope,
            expected_definition_revision=args.expected_definition_revision,
        )
        payload = configured.to_json()
        wrapper = "summary_definition"
    elif args.knowledge_command == "summary-refresh":
        refreshed = summaries.refresh(
            context=_write_context(with_review=False, with_ingest=True),
            key=_key(
                action="knowledge.summary.refresh",
                scope=_per_call_scope(
                    action="summary-refresh", asset_id=summary_id, explicit=args.idempotency_key
                ),
            ),
            summary_id=summary_id,
        )
        payload = refreshed.to_json()
        wrapper = "summary_refresh"
    else:
        payload = summaries.read(summary_id, revision=args.revision).to_json()
        wrapper = "summary"
    emitter.ok(
        {"contract_version": CONTRACT_VERSION, wrapper: payload},
        json.dumps(payload, ensure_ascii=False, indent=2),
    )
    return EXIT_OK


def _read_changes(path: Path) -> tuple[CandidateChange, ...]:
    """读取并收窄差异清单 JSON 文件。

    差异同样用文件传入而不是命令行参数：它含正式与候选两边的原文片段，放进参数会
    进入命令行历史与进程列表（与 ``--body-file`` 同一理由）。
    """
    return parse_changes_payload(_read_json_file(path, label="差异清单"))


def _read_citations(path: Path) -> tuple[EvidenceCitationInput, ...]:
    return parse_citations_payload(_read_json_file(path, label="逐项引用清单"))


def _read_json_file(path: Path, *, label: str) -> object:
    """读取显式选定的 UTF-8 JSON；枚举、字段及范围校验由相应领域解析器完成。"""
    if not path.is_file():
        raise InvalidInputError(f"{label}文件不存在：{path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidInputError(f"{label}文件必须是 UTF-8 编码：{path}") from exc
    except OSError as exc:
        raise InvalidInputError(f"{label}文件无法读取：{path}") from exc
    try:
        payload: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidInputError(f"{label}不是合法 JSON：{path}（{exc.msg}）") from exc
    return payload


def _run_submit(args: argparse.Namespace, emitter: _Emitter, service: KnowledgeService) -> int:
    """提交：正文从文件读取，避免正文进入命令行历史与进程列表。"""
    body = _read_body_file(args.body_file)
    changes = () if args.changes_file is None else _read_changes(args.changes_file)
    citations = () if args.citations_file is None else _read_citations(args.citations_file)

    asset_id = require_asset_id(args.asset_id)
    origin = KnowledgeOrigin(args.origin)
    evidence_roles = _evidence_roles(args)
    # 未显式给幂等键时按**本次请求全部影响结果的字段**生成，使「同内容重提」被安全复用、
    # 「换内容重提」成为新请求而不是异载荷冲突（docs/CODING_STANDARDS.md 第 3 节）。
    # 结构化编码保留字段边界及 None；正文、角色、验证范围和两个基础版本均影响结果。
    request_payload = {
        "asset_id": asset_id,
        "partition": args.partition,
        "origin": origin.value,
        "title": args.title,
        "summary": args.summary,
        "tags": args.tags or [],
        "source_name": args.source_name,
        "source_uri": args.source_uri,
        "body": body,
        "expected_revision": args.expected_revision,
        "expected_formal_revision": args.expected_formal_revision,
        "supersedes_revision": args.supersedes_revision,
        "statement_type": args.statement_type,
        "assertion_basis": args.assertion_basis,
        "verification_scope": args.verification_scope,
        "changes": [
            {
                "kind": change.kind.value,
                "anchor": change.anchor,
                "replacement": change.replacement,
                "basis": change.basis,
            }
            for change in changes
        ],
        "evidence_roles": [
            {
                "source_id": role.source_id,
                "source_version": role.source_version,
                "role": role.role.value,
                "note": role.note,
            }
            for role in evidence_roles
        ],
        "citations": [citation.to_json() for citation in citations],
    }
    default_scope = "submit:" + compute_fingerprint(
        json.dumps(request_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    result = service.submit(
        context=_write_context(with_review=False, with_ingest=True),
        key=_key(
            action="knowledge.submit",
            scope=_scoped_idempotency(args.idempotency_key, default_scope),
        ),
        asset_id=asset_id,
        partition=KnowledgePartition(args.partition),
        origin=origin,
        metadata=KnowledgeMetadata(
            title=args.title, summary=args.summary, tags=tuple(args.tags or ())
        ),
        body=body,
        source_display_name=args.source_name,
        source_origin_uri=args.source_uri,
        expected_revision=args.expected_revision,
        expected_formal_revision=args.expected_formal_revision,
        supersedes_revision=args.supersedes_revision,
        statement_type=StatementType(args.statement_type),
        assertion_basis=AssertionBasis(args.assertion_basis),
        verification_scope=args.verification_scope,
        changes=changes,
        evidence_roles=evidence_roles,
        citations=citations,
    )
    emitter.ok(
        {"contract_version": CONTRACT_VERSION, "submit": result.to_json()},
        _human_submit(result),
    )
    return EXIT_OK


def _run_review(args: argparse.Namespace, emitter: _Emitter, service: KnowledgeService) -> int:
    asset_id = require_asset_id(args.asset_id)
    decision = ReviewDecision(args.decision)
    result = service.review(
        context=_write_context(with_review=True),
        key=_key(
            action="knowledge.review",
            scope=_scoped_idempotency(
                args.idempotency_key, f"review:{asset_id}:r{args.revision}:{decision.value}"
            ),
        ),
        asset_id=asset_id,
        revision=args.revision,
        decision=decision,
        reason=args.reason,
    )
    emitter.ok(
        {"contract_version": CONTRACT_VERSION, "review": result.to_json()},
        _human_review(result),
    )
    return EXIT_OK


def _evidence_roles(args: argparse.Namespace) -> tuple[EvidenceRoleRecordInput, ...]:
    """把 ``--evidence-role SOURCE_ID:VERSION:ROLE[:NOTE]`` 收窄为具名结构。

    正文自身的存档由写用例以实际来源版本登记为 ``self_archive``。
    这里只解析显式来源；入口不能把自身存档虚标为原始材料，也不能猜来源版本为 1。
    """
    parsed: dict[tuple[str, int], EvidenceRoleRecordInput] = {}
    for raw in args.evidence_roles or ():
        parts = raw.split(":", 3)
        if len(parts) < 3:
            raise InvalidInputError(
                f"--evidence-role 格式应为 SOURCE_ID:VERSION:ROLE[:NOTE]，收到 {raw!r}"
            )
        source_id, version_text, role_text = parts[0], parts[1], parts[2]
        note = parts[3] if len(parts) == 4 else None
        if not source_id.strip():
            raise InvalidInputError("--evidence-role 的 SOURCE_ID 不能为空。")
        try:
            version = int(version_text)
        except ValueError as exc:
            raise InvalidInputError(
                f"--evidence-role 的 VERSION 必须是整数：{version_text!r}"
            ) from exc
        try:
            role = EvidenceRole(role_text)
        except ValueError as exc:
            allowed = ", ".join(item.value for item in EvidenceRole)
            raise InvalidInputError(
                f"--evidence-role 的 ROLE 非法：{role_text!r}（可选 {allowed}）"
            ) from exc
        if (source_id, version) in parsed:
            raise InvalidInputError("同一来源版本的证据角色不能重复声明。")
        parsed[(source_id, version)] = EvidenceRoleRecordInput(
            source_id=source_id, source_version=version, role=role, note=note
        )
    return tuple(parsed.values())


def _scoped_idempotency(explicit: str | None, default: str) -> str:
    """显式给出幂等键时用它；否则用调用方给出的默认值。

    显式键使「同键异载荷」成为可检测的冲突，也使同一逻辑操作的重试可被复用。两者都
    不允许空白，以免把「未提供」与「提供空串」混为一谈。
    """
    if explicit is None:
        return default
    if not explicit.strip():
        raise InvalidInputError("幂等键不能为空。")
    return explicit.strip()


def _per_call_scope(*, action: str, asset_id: str, explicit: str | None) -> str:
    """状态设置类操作的幂等范围：**未显式给键时每次调用都不同**。

    停用／恢复是「把状态设为某个值」的操作，不是一次可重放的提交。若默认键永久固定
    为「操作＋条目」，那么「停用→恢复→再停用」的第三次会命中第一次留下的幂等记录，
    被当成重试而**静默跳过**——返回成功但状态没变。因此默认键必须含每次调用的唯一
    后缀，使「再一次停用」成为新操作。

    需要安全重试时由调用方显式给出 ``--idempotency-key``：同一个键加同样的目标状态
    会被复用，不会重复写入。
    """
    if explicit is not None:
        return _scoped_idempotency(explicit, "")
    return f"{action}:{asset_id}:{uuid4().hex}"


# ---- 人类可读渲染（Agent 用 --json，这里只服务人工排查）---------------------


def _human_profile(profile: Profile) -> str:
    lines = [
        f"简介（{profile.bytes_used}/{profile.budget_bytes} 字节"
        f"{'，已截断' if profile.truncated else ''}）："
    ]
    for section in profile.sections:
        lines.append(f"  [{section['partition']}]")
        items = section["items"]
        if not isinstance(items, list):
            continue
        if not items:
            lines.append("    （无）")
        for item in items:
            if not isinstance(item, dict):
                continue
            lines.append(
                f"    {item['asset_id']} r{item['revision']}  {item['title']} — {item['summary']}"
            )
    return "\n".join(lines)


def _human_index(page: IndexPage) -> str:
    lines = [
        f"索引（{len(page.items)} 条，{page.bytes_used}/{page.budget_bytes} 字节"
        f"{'，已截断' if page.truncated else ''}）："
    ]
    if not page.items:
        lines.append("  （无匹配）")
    for item in page.items:
        lines.append(
            f"  {item.asset_id} r{item.revision}  [{item.partition}] {item.title}"
            f"  state={item.state}/{item.published_state}  tags={','.join(item.tags) or '-'}"
        )
        lines.append(f"    {item.summary}")
        lines.append(f"    来源 {item.source_id} v{item.source_version}")
    if page.next_cursor:
        lines.append(f"  续查：--cursor {page.next_cursor}")
    return "\n".join(lines)


def _human_body(body: BodyResult) -> str:
    return (
        f"{body.asset_id} r{body.revision}  [{body.partition}] {body.title}"
        f"（state={body.state}, {body.published_state}）\n"
        f"来源：{body.source_id} v{body.source_version}"
        f"{'（正文已按上限截断）' if body.body_truncated else ''}\n"
        f"---\n{body.body}"
    )


def _human_submit(result: SubmitResult) -> str:
    if result.requires_review:
        head = f"已提交待审：{result.asset_id} r{result.revision}（需人工裁定）"
    elif result.outcome.status.value == "reused":
        head = f"复用既有结果：{result.asset_id} r{result.revision}（未重复写入）"
    else:
        head = f"已入库：{result.asset_id} r{result.revision}"
    lines = [head, f"分区：{result.partition}", f"引用：{result.outcome.reference}"]
    if result.duplicate_candidates:
        lines.append("同分区相近条目（请确认是否重复转述）：")
        for item in result.duplicate_candidates:
            lines.append(f"  {item['asset_id']} r{item['revision']}  {item['title']}")
    return "\n".join(lines)


def _human_review(result: SubmitResult) -> str:
    return (
        f"裁定已记录：{result.asset_id}，结果引用 {result.outcome.reference}"
        f"（{result.outcome.action}）"
    )


def _human_pending(entries: Sequence[IndexEntry]) -> str:
    if not entries:
        return "没有待裁定的修订。"
    lines = ["待裁定修订："]
    for entry in entries:
        lines.append(f"  {entry.asset_id} r{entry.revision}  {entry.title}")
    return "\n".join(lines)


def _human_history(events: tuple[dict[str, object], ...]) -> str:
    if not events:
        return "（无历史记录）"
    lines = ["审计历史："]
    for event in events:
        lines.append(
            f"  #{event['sequence']} {event['occurred_at']} {event['action']} "
            f"r{event['revision']} {event['detail'] or ''}".rstrip()
        )
    return "\n".join(lines)


def _human_candidate(assembly: CandidateAssembly) -> str:
    counts = assembly.change_counts()
    lines = [
        f"候选核对通过（基准正式修订 r{assembly.base_revision}）："
        f"新增 {counts['added']}、修改 {counts['modified']}、"
        f"删除 {counts['removed']}、保留声明 {counts['retained']}"
    ]
    for change in assembly.changes:
        arrow = f"{change.anchor} → {change.replacement}" if change.anchor else change.replacement
        lines.append(f"  [{change.kind.value}] {arrow}")
        lines.append(f"    依据：{change.basis}")
    if assembly.preserved:
        lines.append("长期约束仍在候选里：")
        for item in assembly.preserved:
            lines.append(f"  [{item.kind.value}] {item.text}")
    if assembly.changed:
        lines.append("长期约束被本次差异覆盖，请核对：")
        for item in assembly.changed:
            lines.append(f"  [{item.kind.value}] {item.text}")
    return "\n".join(lines)


def _human_affected(entries: tuple[IndexEntry, ...]) -> str:
    if not entries:
        return "（没有知识引用该来源版本）"
    lines = ["引用该来源版本的修订："]
    for entry in entries:
        lines.append(
            f"  {entry.asset_id} r{entry.revision}  [{entry.published_state}/{entry.state}] "
            f"{entry.title}  evidence_state={entry.evidence_state}"
        )
    return "\n".join(lines)
