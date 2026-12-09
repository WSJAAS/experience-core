"""从选定正式内容读取有界摘录和确切引用；不生成新事实或调用模型。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass, replace
from typing import Literal

from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import SourceLinkRecord
from experience_core.adapters.sqlite.retrieval import RetrievalCandidate, RetrievalRepository
from experience_core.application.knowledge import serialize_response
from experience_core.application.knowledge_sources import (
    SourceInspection,
    inspect_revision_sources,
    inspect_source,
    require_active_sources,
    revision_has_invalidated_source,
)
from experience_core.application.storage import StorageService
from experience_core.domain.evidence import EvidenceCitationInput
from experience_core.domain.knowledge import CONTRACT_VERSION, INDEX_MAX_BYTES
from experience_core.domain.retrieval import (
    DuplicateMatchRequest,
    RetrievalMode,
    RetrievalRequest,
    SnippetReference,
    TimeRange,
    duplicate_score,
    exact_match,
    match_score,
    protected_terms,
    resolve_time,
    search_terms,
    timestamp,
)
from experience_core.domain.storage import EvidenceRole
from experience_core.errors import InvalidInputError, RevisionConflictError, SourceChangedError

_PageKey = Literal["recall", "duplicates"]
_Rank = tuple[int, float, str, int]


@dataclass(frozen=True, slots=True)
class RetrievalPage:
    """最终响应与独立完整上下文；统计不冒充已经发送的模型请求。

    ``items`` 是**带可引用摘录**的命中；``found`` 是「在范围内被匹配到、但按既有契约
    无法形成摘录」的条目。两者分开是记忆四第二步的要求：把「没有条目」与「条目存在
    但没有可引用摘录」显示成同一个空结果，会让调用方以为知识不存在，从而重复写入或
    放弃本来可以按修订读取的正文。``found`` 只报条目身份与缺失原因，不夹带正文。
    """

    key: _PageKey
    query: str
    scope: dict[str, object]
    items: tuple[dict[str, object], ...]
    requested_mode: str
    effective_mode: str
    fallback_reason: str | None
    next_cursor: str | None = None
    search_truncated: bool = False
    scanned_candidates: int = 0
    time_range: dict[str, object] | None = None
    unknown_reason: str | None = None
    loaded_references: tuple[SnippetReference, ...] = ()
    unchanged: tuple[dict[str, object], ...] = ()
    context_bytes: int = 0
    bytes_used: int = 0
    truncated: bool = False
    oversized_item: bool = False
    found: tuple[dict[str, object], ...] = ()
    # ``found`` 自身是否被预算裁减。单看 ``truncated`` 无法区分「还有未返回的可引用
    # 摘录」与「还有未返回的发现条目」，调用方会据此做出不同的续查动作。
    found_truncated: bool = False

    def context_payload(self) -> dict[str, object]:
        return {
            "query": self.query,
            "scope": self.scope,
            "evidence": list(self.items),
            "unchanged_evidence": list(self.unchanged),
        }

    def to_json(self) -> dict[str, object]:
        if self.items or self.unchanged:
            status, reason = "matched", None
        elif self.found:
            # 有条目但没有可引用摘录：必须与「没有条目」区分，并给出缺失原因。
            status, reason = "found_without_excerpt", "no_quotable_excerpt"
        else:
            status, reason = "unknown", self.unknown_reason or "no_match"
        return {
            "context": self.context_payload(),
            "status": status,
            "unknown_reason": reason,
            "requested_mode": self.requested_mode,
            "effective_mode": self.effective_mode,
            "fallback_reason": self.fallback_reason,
            "semantic_attempted": False,
            "usage": {"status": "not_called", "input_tokens": None, "output_tokens": None},
            "model_request_bytes": None,
            "next_cursor": self.next_cursor,
            "search_truncated": self.search_truncated,
            "scanned_candidates": self.scanned_candidates,
            "time_range": self.time_range,
            "loaded_references": [item.to_json() for item in self.loaded_references],
            "unchanged_references": [_reference(item).to_json() for item in self.unchanged],
            "context_bytes": self.context_bytes,
            "context_budget_bytes": INDEX_MAX_BYTES,
            "loaded_bytes": self.context_bytes,
            "bytes_used": self.bytes_used,
            "budget_bytes": INDEX_MAX_BYTES,
            "truncated": self.truncated,
            "oversized_item": self.oversized_item,
            "found": list(self.found),
            "found_truncated": self.found_truncated,
        }


DuplicateMatchPage = RetrievalPage


@dataclass(frozen=True, slots=True)
class _Hit:
    item: dict[str, object]
    rank: _Rank


@dataclass(frozen=True, slots=True)
class _Found:
    """被范围与查询匹配到、但无法形成可引用摘录的条目。"""

    asset_id: str
    revision: int
    title: str
    partition: str
    state: str
    published_state: str
    reason: str
    detail: str


def _found_entry(found: _Found) -> dict[str, object]:
    return {
        "asset_id": found.asset_id,
        "revision": found.revision,
        "title": found.title,
        "partition": found.partition,
        "state": found.state,
        "published_state": found.published_state,
        "reason": found.reason,
        "detail": found.detail,
        "excerpt_available": False,
        "next_step": "read-body",
    }


def _reference(item: dict[str, object]) -> SnippetReference:
    asset_id, revision = item["asset_id"], item["revision"]
    start, end = item["statement_start"], item["statement_end"]
    if (
        not isinstance(asset_id, str)
        or type(revision) is not int
        or type(start) is not int
        or type(end) is not int
    ):
        raise InvalidInputError("摘录精确定位无效。")
    return SnippetReference(asset_id, revision, start, end)


def _measured(page: RetrievalPage) -> RetrievalPage:
    context_size = len(json.dumps(page.context_payload(), ensure_ascii=False).encode("utf-8"))
    page = replace(page, context_bytes=context_size)
    while True:
        actual = len(
            serialize_response(
                {"contract_version": CONTRACT_VERSION, page.key: page.to_json()}
            ).encode("utf-8")
        )
        if actual == page.bytes_used:
            return page
        page = replace(page, bytes_used=actual)


def _request_fingerprint(request: RetrievalRequest | DuplicateMatchRequest) -> str:
    fields: dict[str, object] = {
        "query": request.query if isinstance(request, RetrievalRequest) else request.text,
        "partition": None if request.partition is None else request.partition.value,
        "asset_ids": sorted(request.asset_ids),
        "mode": request.mode.value,
        "candidate_limit": request.candidate_limit,
        "rule_version": "local-expanded-v1",
    }
    if isinstance(request, RetrievalRequest):
        fields.update(
            {
                "exact_terms": list(request.exact_terms),
                "time_field": request.time_field.value,
                "time_start": request.time_start,
                "time_end": request.time_end,
                "reference_at": request.reference_at,
                "timezone": request.timezone,
            }
        )
    else:
        fields.update(
            {
                "source_id": request.source_id,
                "source_version": request.source_version,
                "exclude_asset_id": request.exclude_asset_id,
            }
        )
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _cursor(rank: _Rank, fingerprint: str, generation: int) -> str:
    payload = {"after": list(rank), "query": fingerprint, "generation": generation}
    return base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def _after(token: str | None, fingerprint: str, generation: int) -> _Rank | None:
    if token is None:
        return None
    if not isinstance(token, str) or len(token) > 1000:
        raise InvalidInputError("检索续查令牌无效。")
    try:
        payload: object = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise InvalidInputError("检索续查令牌无效。") from exc
    if not isinstance(payload, dict) or set(payload) != {"after", "query", "generation"}:
        raise InvalidInputError("检索续查令牌无效。")
    if payload["query"] != fingerprint:
        raise InvalidInputError("续查令牌不属于本次查询范围。")
    if type(payload["generation"]) is not int or payload["generation"] < 0:
        raise InvalidInputError("检索续查版本无效。")
    if payload["generation"] != generation:
        raise RevisionConflictError("资料或状态已变化，请从本次查询首页重新读取。")
    values = payload["after"]
    if not isinstance(values, list) or len(values) != 4:
        raise InvalidInputError("检索续查排序键无效。")
    score, created_at, asset_id, revision = values
    if (
        type(score) is not int
        or type(created_at) not in (int, float)
        or not isinstance(asset_id, str)
        or type(revision) is not int
    ):
        raise InvalidInputError("检索续查排序键无效。")
    if not -1100 <= score <= 0 or not math.isfinite(float(created_at)) or revision >= 0:
        raise InvalidInputError("检索续查排序键超出范围。")
    return score, float(created_at), asset_id, revision


def _lines(candidate: RetrievalCandidate) -> tuple[tuple[int, int, str], ...]:
    lines: list[tuple[int, int, str]] = []
    offset = 0
    for line in candidate.body.splitlines(keepends=True):
        end = offset + len(line)
        # 超深正文的最后残片不能用来回答，以免截断后漏掉原句的否定/条件。
        if line.strip() and not (
            candidate.body_truncated
            and end == len(candidate.body)
            and not line.endswith(("\n", "\r"))
        ):
            lines.append((offset, end, line))
        offset = end
    return tuple(lines)


class KnowledgeRetrievalService:
    """真实消费者共用的检索用例；状态、时间、引用和预算集中在同一读取路径。"""

    def __init__(self, storage: StorageService) -> None:
        self._storage = storage

    def search(self, request: RetrievalRequest) -> RetrievalPage:
        time_range, problem = resolve_time(request)
        return self._retrieve(request, time_range=time_range, problem=problem)

    def match_duplicates(self, request: DuplicateMatchRequest) -> DuplicateMatchPage:
        return self._retrieve(request, time_range=None, problem=None)

    def _retrieve(
        self,
        request: RetrievalRequest | DuplicateMatchRequest,
        *,
        time_range: TimeRange | None,
        problem: str | None,
    ) -> RetrievalPage:
        is_search = isinstance(request, RetrievalRequest)
        query = request.query if isinstance(request, RetrievalRequest) else request.text
        effective = (
            RetrievalMode.LITERAL if request.mode is RetrievalMode.SEMANTIC else request.mode
        )
        page = RetrievalPage(
            key="recall" if is_search else "duplicates",
            query=query,
            scope={
                "partition": None if request.partition is None else request.partition.value,
                "asset_ids": list(request.asset_ids),
            },
            items=(),
            requested_mode=request.mode.value,
            effective_mode=effective.value,
            fallback_reason="semantic_not_configured"
            if request.mode is RetrievalMode.SEMANTIC
            else None,
            time_range=None if time_range is None else time_range.to_json(),
            unknown_reason=problem,
        )
        if problem is not None:
            return _measured(page)
        lexical_query = (
            query.replace("昨晚", "").replace("昨夜", "") if time_range is not None else query
        )
        fingerprint = _request_fingerprint(request)
        with self._storage.open() as connection:
            repository = RetrievalRepository(connection.raw)
            generation = repository.generation()
            after = _after(request.cursor, fingerprint, generation)
            candidates, limited = repository.candidates(
                terms=search_terms(lexical_query, effective),
                partition=request.partition,
                asset_ids=request.asset_ids,
                limit=request.candidate_limit,
                exclude_asset_id=None
                if isinstance(request, RetrievalRequest)
                else request.exclude_asset_id,
                exact_asset_id=lexical_query if is_search else None,
                required_terms=tuple(
                    sorted(
                        protected_terms(lexical_query)
                        | (
                            frozenset(request.exact_terms)
                            if isinstance(request, RetrievalRequest)
                            else frozenset()
                        )
                    )
                ),
                time_range=time_range,
            )
            selected_origins = self._selected_origins(connection.raw, request)
            hits: list[_Hit] = []
            found: list[_Found] = []
            for candidate in candidates:
                record = candidate.record
                if revision_has_invalidated_source(
                    connection=connection.raw,
                    storage=self._storage,
                    asset_id=record.asset_id,
                    revision=record.revision,
                ):
                    # 依据已失效的条目**不进入发现清单**：项目书第 5 节第二步第 1 条把
                    # 「有条目但无可用摘录」限定为「存在有效正式候选」，第 4 条又要求
                    # 依据失效「保持各自语义」、不被回退带进默认有效结果。这类条目的
                    # 影响面由 ``affected``（含待审与已停用）与按修订 ``read-body`` 承担，
                    # 不能靠把「已撤回」混进「无可引用摘录」来表达。
                    continue
                sources = inspect_revision_sources(
                    connection=connection.raw,
                    storage=self._storage,
                    asset_id=record.asset_id,
                    revision=record.revision,
                )
                if time_range is not None and not any(
                    time_range.contains(self._source_time(source, time_range)) for source in sources
                ):
                    continue
                # 每次读取校验实际原文版本。已加载回执、分页与候选相关性不替代这一检查。
                require_active_sources(
                    connection=connection.raw,
                    storage=self._storage,
                    source_links=tuple(
                        SourceLinkRecord(source.source.source_id, source.source.source_version)
                        for source in sources
                    ),
                )
                hit = self._hit(
                    connection.raw,
                    candidate,
                    request,
                    lexical_query,
                    effective,
                    sources,
                    selected_origins,
                    time_range,
                )
                if isinstance(hit, _Found):
                    # 「无摘录」条目属于本次查询的发现清单，不参与续查排序：
                    # 只在首页报出，否则每翻一页都会重复出现同一批条目。
                    if after is None:
                        found.append(hit)
                elif hit is not None and (after is None or hit.rank > after):
                    hits.append(hit)
            hits.sort(key=lambda hit: hit.rank)
            page = replace(page, scanned_candidates=len(candidates), search_truncated=limited)
            loaded = request.loaded_references if isinstance(request, RetrievalRequest) else ()
            return self._fit(page, hits, request.limit, loaded, fingerprint, generation, found)

    @staticmethod
    def _source_time(source: SourceInspection, time_range: TimeRange) -> str | None:
        if time_range.field.value == "occurred_at":
            return source.source.occurred_at if source.source.occurred_at_known else None
        if time_range.field.value == "mentioned_at":
            return source.source.mentioned_at
        return source.source.imported_at

    def _selected_origins(
        self, connection: sqlite3.Connection, request: RetrievalRequest | DuplicateMatchRequest
    ) -> frozenset[SourceLinkRecord]:
        if (
            isinstance(request, RetrievalRequest)
            or request.source_id is None
            or request.source_version is None
        ):
            return frozenset()
        inspection = inspect_source(
            connection=connection,
            storage=self._storage,
            link=SourceLinkRecord(request.source_id, request.source_version),
        )
        if not inspection.active:
            raise SourceChangedError("比对所选来源已失效或无法解析。")
        return inspection.origin_roots

    def _hit(
        self,
        connection: sqlite3.Connection,
        candidate: RetrievalCandidate,
        request: RetrievalRequest | DuplicateMatchRequest,
        query: str,
        mode: RetrievalMode,
        sources: tuple[SourceInspection, ...],
        selected_origins: frozenset[SourceLinkRecord],
        time_range: TimeRange | None,
    ) -> _Hit | _Found | None:
        record = candidate.record
        search = isinstance(request, RetrievalRequest)
        identity_match = search and query == record.asset_id
        required = protected_terms(query) | (
            frozenset(request.exact_terms) if isinstance(request, RetrievalRequest) else frozenset()
        )
        metadata = " ".join((record.title, record.summary, *record.tags))
        repository = KnowledgeRepository(connection)
        citations_for_revision = repository.list_revision_citations(
            record.asset_id, record.revision
        )
        by_source = {
            (source.source.source_id, source.source.source_version): source for source in sources
        }
        choices: list[tuple[int, int, int, str]] = []
        for start, end, line in _lines(candidate):
            if time_range is not None and not any(
                citation.statement_start < end
                and citation.statement_end > start
                and time_range.contains(
                    self._source_time(
                        by_source[(citation.source_id, citation.source_version)], time_range
                    )
                )
                for citation in citations_for_revision
            ):
                continue
            if search:
                if not identity_match and any(not exact_match(term, line) for term in required):
                    continue
                score = (
                    1100
                    if identity_match
                    else max(match_score(query, line, mode), match_score(query, metadata, mode))
                )
            else:
                score = duplicate_score(query, line, mode)
            if score:
                choices.append((score, start, end, line))
        if not choices:
            # 元信息命中而正文没有可引用行：条目确实在范围里，但摘录取不到。
            # 只对 ``recall`` 报「找到但没有摘录」：``match-duplicates`` 的 0 分表示
            # 「不是重复候选」，把它列进 found 等于把不同参数的条目提示成待比对项。
            if not search:
                return None
            return _Found(
                record.asset_id,
                record.revision,
                record.title,
                record.partition.value,
                record.entry_state.value,
                record.published_state.value,
                "no_matching_line",
                "该修订按标题、摘要或标签被匹配，但正文没有可通过本次查询定位的段落。",
            )
        score, start, end, quote = max(choices, key=lambda item: (item[0], -item[1]))
        citations: list[dict[str, object]] = []
        roots: set[SourceLinkRecord] = set()
        for citation in citations_for_revision:
            if citation.statement_end <= start or citation.statement_start >= end:
                continue
            source = by_source[(citation.source_id, citation.source_version)]
            role = repository.find_revision_source_role(
                record.asset_id, record.revision, citation.source_id, citation.source_version
            )
            value = citation.to_input().to_json()
            value.update(
                {
                    "role": EvidenceRole.SUPPORTING.value if role is None else role.role.value,
                    "role_recorded": role is not None,
                    "evidence_state": "current",
                    "source_state": source.state.value,
                    "occurred_at": source.source.occurred_at,
                    "occurred_at_known": source.source.occurred_at_known,
                    "mentioned_at": source.source.mentioned_at,
                    "imported_at": source.source.imported_at,
                }
            )
            citations.append(value)
            if role is not None and role.role is not EvidenceRole.SELF_ARCHIVE:
                roots.update(source.origin_roots)
        if not citations:
            # 更正已撤下旧结论引用时，仍可引用明确登记的正文自身存档。
            # 只说明“存过这段正文”，必须实际读取、精确核对；不推断原始经历或验证。
            for source in sources:
                role = repository.find_revision_source_role(
                    record.asset_id,
                    record.revision,
                    source.source.source_id,
                    source.source.source_version,
                )
                if (
                    role is None
                    or role.role is not EvidenceRole.SELF_ARCHIVE
                    or source.text is None
                ):
                    continue
                try:
                    original = (
                        self._storage.text_store()
                        .read_bytes(source.text.locator)
                        .decode(source.text.encoding)
                    )
                except (UnicodeError, LookupError) as exc:
                    raise SourceChangedError("正文存档编码不可解析。") from exc
                if original[start:end] != quote:
                    continue
                value = EvidenceCitationInput(
                    source.source.source_id, source.source.source_version, start, end, start, end
                ).to_json()
                value.update(
                    {
                        "role": EvidenceRole.SELF_ARCHIVE.value,
                        "role_recorded": True,
                        "evidence_state": "current",
                        "source_state": source.state.value,
                        "occurred_at": source.source.occurred_at,
                        "occurred_at_known": source.source.occurred_at_known,
                        "mentioned_at": source.source.mentioned_at,
                        "imported_at": source.source.imported_at,
                    }
                )
                citations.append(value)
        if not citations:
            # 摘录已定位到正文，但没有任何可引用的来源依据：旧条目常见此情形（未登记
            # 精确引用，也没有 self_archive 角色）。这是「条目存在但尚无可引用摘录」，
            # 不是「没有条目」——按确切 ID 与修订读取正文的下一步必须仍然可行。
            if search:
                score, start, end, quote = max(choices, key=lambda item: (item[0], -item[1]))
                return _Found(
                    record.asset_id,
                    record.revision,
                    record.title,
                    record.partition.value,
                    record.entry_state.value,
                    record.published_state.value,
                    "no_citation_recorded",
                    "该修订的正文片段已定位，但未登记逐项引用，也没有明确的正文自身存档"
                    "角色，无法形成可引用摘录；可按该 ID 与修订直接读取正文。",
                )
            # 查重是「是否与既有条目比对」而不是「能否引用结论」：缺引用登记的旧条目
            # 同样是候选，不能因为它没有 citations 就静默漏项。它只提示比对，不自动
            # 合并，也不因此获得可引用资格——citations 保持空数组，并标明比对依据
            # 只是正文本身（``excerpt_basis``）。
        item: dict[str, object] = {
            "asset_id": record.asset_id,
            "revision": record.revision,
            "title": record.title,
            "partition": record.partition.value,
            "quote": quote,
            "statement_start": start,
            "statement_end": end,
            "citations": citations,
            "verification_state": record.verification_state.value,
            "published_state": record.published_state.value,
            "assertion_basis": record.assertion_basis.value,
            "verification_scope": record.verification_scope,
            "evidence_state": "current",
            "state": record.entry_state.value,
        }
        if not search:
            item["identity_relation"] = (
                "unknown"
                if not selected_origins or not roots
                else ("different_origin" if selected_origins.isdisjoint(roots) else "same_origin")
            )
            item["matched_terms"] = sorted(
                set(search_terms(query, mode)) & set(search_terms(quote, mode))
            )
            item["excerpt_basis"] = "citation" if citations else "statement_only"
        return _Hit(
            item,
            (
                -score,
                -timestamp(record.created_at, "created_at").timestamp(),
                record.asset_id,
                -record.revision,
            ),
        )

    @staticmethod
    def _fit(
        base: RetrievalPage,
        hits: list[_Hit],
        limit: int,
        loaded: tuple[SnippetReference, ...],
        fingerprint: str,
        generation: int,
        found: list[_Found] | None = None,
    ) -> RetrievalPage:
        """按同一 8 KiB 预算先装可引用摘录，再用**剩余**预算装发现清单。

        顺序是刻意的，也是本次修复的核心：``found`` 是新增的辅助信息，不能改变既有
        行为。若先装 ``found``，它就与摘录争夺同一份预算——实测同一查询在加入
        ``found`` 后返回的摘录从 2 条降到 1 条，等于「新增回退提高了既有读取门槛」，
        而项目书第 5 节第二步第 1 条明令禁止这一方向。因此摘录取配额的方式与引入
        ``found`` 之前完全一致，``found`` 只在余量内出现。
        """
        kept: list[_Hit] = []
        loaded_set = set(loaded)
        # 「有条目但无摘录」的候选只报身份与原因，不夹带正文。
        all_found = tuple(_found_entry(item) for item in (found or ()))

        def build(
            selected: list[_Hit],
            *,
            more: bool,
            truncated: bool,
            oversized: bool = False,
            found_items: tuple[dict[str, object], ...] = (),
            found_truncated: bool = False,
        ) -> RetrievalPage:
            items: list[dict[str, object]] = []
            unchanged: list[dict[str, object]] = []
            references: list[SnippetReference] = []
            for hit in selected:
                reference = _reference(hit.item)
                references.append(reference)
                if reference in loaded_set:
                    unchanged.append(
                        {name: value for name, value in hit.item.items() if name != "quote"}
                    )
                else:
                    items.append(hit.item)
            return _measured(
                replace(
                    base,
                    items=tuple(items),
                    unchanged=tuple(unchanged),
                    loaded_references=tuple(references),
                    next_cursor=_cursor(selected[-1].rank, fingerprint, generation)
                    if more and selected
                    else None,
                    truncated=truncated,
                    oversized_item=oversized,
                    found=found_items,
                    found_truncated=found_truncated,
                )
            )

        # 第一阶段：摘录配额与引入 found 之前完全一致（不看 found）。
        #
        # ``excerpt_selection`` 必须记录**本阶段实际选中的命中**，第二阶段只能用它重建。
        # 早先版本第二阶段用 ``kept`` 重建，而单条摘录自身超预算时 ``excerpt_selection``
        # 是 ``[hit]`` 而 ``kept`` 仍为空——于是加上 found 会把那一条摘录静默丢掉，
        # 状态还退化成 found_without_excerpt，直接推翻「摘录集合不因 found 改变」。
        excerpt_selection: list[_Hit] = []
        for index, hit in enumerate(hits[:limit]):
            trial = build([*kept, hit], more=index + 1 < len(hits), truncated=False)
            if trial.bytes_used > INDEX_MAX_BYTES or trial.context_bytes > INDEX_MAX_BYTES:
                if kept:
                    excerpt_page = build(kept, more=True, truncated=True)
                    excerpt_selection = list(kept)
                    break
                # 单条本身就超预算：仍返回该条并显式标记，不让调用方看到「什么都没有」。
                excerpt_page = build([hit], more=len(hits) > 1, truncated=True, oversized=True)
                excerpt_selection = [hit]
                break
            kept.append(hit)
        else:
            excerpt_page = build(kept, more=len(hits) > limit, truncated=False)
            excerpt_selection = list(kept)

        # 第二阶段：把发现清单塞进**剩余**预算；放不下就逐条裁减并显式标记。
        # 摘录部分一律按 ``excerpt_selection`` 重建，保证与第一阶段逐字一致。
        if not all_found:
            return excerpt_page
        for candidate in range(len(all_found), 0, -1):
            trial = build(
                excerpt_selection,
                more=excerpt_page.next_cursor is not None,
                truncated=excerpt_page.truncated,
                oversized=excerpt_page.oversized_item,
                found_items=all_found[:candidate],
                found_truncated=candidate < len(all_found),
            )
            if trial.bytes_used <= INDEX_MAX_BYTES and trial.context_bytes <= INDEX_MAX_BYTES:
                return trial
        # 一条都放不下：如实返回空发现清单并标记，不谎报「没有条目」。
        return build(
            excerpt_selection,
            more=excerpt_page.next_cursor is not None,
            truncated=excerpt_page.truncated,
            oversized=excerpt_page.oversized_item,
            found_items=(),
            found_truncated=True,
        )
