"""选定正式项目资料的实际摘要消费者：配置、刷新、读取与失效回退。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace

from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AuditRepository,
)
from experience_core.adapters.sqlite.summary import (
    SummaryDefinitionRecord,
    SummaryRepository,
    SummaryRevisionRecord,
)
from experience_core.application.knowledge_sources import (
    inspect_revision_sources,
    require_active_sources,
)
from experience_core.application.storage import StorageService
from experience_core.application.summary_inputs import (
    capture_summary_inputs,
    extract_summary_inputs,
    input_fingerprint,
    require_summary_definition,
)
from experience_core.application.writes import (
    REGISTER_SOURCE_ACTION,
    MutationResult,
    WriteCoordinator,
)
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.knowledge import (
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgePartition,
    KnowledgeState,
    require_asset_id,
)
from experience_core.domain.storage import (
    AssertionBasis,
    AssetKind,
    CandidateChangeKind,
    EvidenceRole,
    PublishedState,
    Sensitivity,
    SubjectKind,
    VerificationState,
)
from experience_core.domain.summary import (
    EXTRACTOR_VERSION,
    SummaryDefinitionInput,
    SummaryRefreshInput,
    SummaryScopeInput,
)
from experience_core.domain.summary import SUMMARY_CONFIGURE_ACTION as SUMMARY_CONFIGURE_ACTION
from experience_core.domain.summary import SUMMARY_REFRESH_ACTION as SUMMARY_REFRESH_ACTION
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext, WritePayload
from experience_core.errors import (
    IdempotencyConflictError,
    InvalidInputError,
    RevisionConflictError,
    SourceChangedError,
    StorageFailedError,
)


@dataclass(frozen=True, slots=True)
class SummaryResult:
    payload: dict[str, object]

    def to_json(self) -> dict[str, object]:
        return dict(self.payload)


class SummaryService:
    def __init__(self, storage: StorageService) -> None:
        self._storage = storage

    def configure(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        summary_id: str,
        question: str,
        scope: tuple[SummaryScopeInput, ...],
        expected_definition_revision: int | None = None,
        now: str | None = None,
    ) -> SummaryResult:
        require_asset_id(summary_id, field_name="summary_id")
        definition = SummaryDefinitionInput(question, scope)
        definition = SummaryDefinitionInput(
            question, tuple(sorted(definition.scope, key=lambda item: item.asset_id))
        )
        _require_key(context, key, SUMMARY_CONFIGURE_ACTION)
        context.require(Capability.INGEST)
        if expected_definition_revision is not None and (
            isinstance(expected_definition_revision, bool)
            or not isinstance(expected_definition_revision, int)
            or expected_definition_revision <= 0
        ):
            raise InvalidInputError("expected_definition_revision 须为正整数。")

        def mutate(connection: sqlite3.Connection, timestamp: str) -> MutationResult:
            repository = SummaryRepository(connection)
            current = repository.find_definition(summary_id)
            actual = None if current is None else current.definition_revision
            if expected_definition_revision != actual:
                raise RevisionConflictError(
                    f"摘要定义基础不符：期望 {expected_definition_revision}，当前 {actual}。"
                )
            if (
                current is None
                and AssetRepository(connection).latest_revision(summary_id) is not None
            ):
                raise InvalidInputError("摘要 ID 已被普通知识使用，不能将其改成派生摘要。")
            for selected in definition.scope:
                if (
                    selected.asset_id == summary_id
                    or repository.find_definition(selected.asset_id) is not None
                ):
                    raise InvalidInputError("摘要输入须为底层正式知识，不允许摘要自身或摘要链。")
                formal = AssetRepository(connection).find_current_published_revision(
                    selected.asset_id
                )
                if formal is None:
                    raise InvalidInputError(f"摘要输入 {selected.asset_id} 没有正式修订。")
                KnowledgeRepository(connection).get_index_item(selected.asset_id, formal.revision)
            if (
                current is not None
                and current.question == question
                and current.scope == definition.scope
            ):
                return MutationResult(
                    summary_id,
                    current.definition_revision,
                    SubjectKind.ASSET,
                    "definition=unchanged",
                )
            version = 1 if current is None else current.definition_revision + 1
            repository.save_definition(
                SummaryDefinitionRecord(
                    summary_id,
                    version,
                    1
                    if current is None
                    else current.question_version + int(current.question != question),
                    1
                    if current is None
                    else current.scope_version + int(current.scope != definition.scope),
                    question,
                    definition.scope,
                    EXTRACTOR_VERSION,
                    timestamp,
                )
            )
            return MutationResult(summary_id, version, SubjectKind.ASSET, "definition=configured")

        outcome = WriteCoordinator(self._storage).apply_mutation(
            context=context,
            key=key,
            action=SUMMARY_CONFIGURE_ACTION,
            payload=WritePayload(
                "summary_definition",
                summary_id,
                expected_definition_revision,
                (
                    (
                        "definition",
                        json.dumps(definition.to_json(), ensure_ascii=False, sort_keys=True),
                    ),
                ),
            ),
            mutate=mutate,
            now=now,
        )
        with self._storage.open() as connection:
            record = SummaryRepository(connection.raw).get_definition(summary_id, outcome.revision)
        return SummaryResult({**record.to_json(), "status": outcome.status.value})

    def refresh(
        self, *, context: WriteContext, key: IdempotencyKey, summary_id: str, now: str | None = None
    ) -> SummaryResult:
        require_asset_id(summary_id, field_name="summary_id")
        _require_key(context, key, SUMMARY_REFRESH_ACTION)
        context.require(Capability.INGEST)
        with self._storage.open() as connection:
            connection.raw.execute("BEGIN")
            audit = AuditRepository(connection.raw).get_idempotency_record(
                subject_id=key.subject_id,
                action=key.action,
                scope=key.scope,
            )
            if audit is not None:
                entity, _, revision_text = audit.result_reference.rpartition(":r")
                if entity != summary_id:
                    raise IdempotencyConflictError("摘要刷新幂等键已用于其他摘要。")
                return _refresh_result(connection.raw, summary_id, int(revision_text), "unchanged")
            repository = SummaryRepository(connection.raw)
            definition = require_summary_definition(repository, summary_id)
            progress, materials = capture_summary_inputs(
                connection.raw, self._storage, definition, read_text=True
            )
            fingerprint = input_fingerprint(definition, progress)
            matching = repository.find_matching_revision(summary_id, fingerprint)
            unchanged_revision = (
                matching
                if matching is not None
                and _summary_sources_usable(connection.raw, self._storage, summary_id, matching)
                else None
            )
            assets = AssetRepository(connection.raw)
            formal = assets.find_current_published_revision(summary_id)
            latest = assets.latest_revision(summary_id)
            if unchanged_revision is None:
                extraction = extract_summary_inputs(definition, progress, materials)
        writer = WriteCoordinator(self._storage)
        if unchanged_revision is not None:
            formal_revision = None if formal is None else formal.revision

            def record_unchanged(connection: sqlite3.Connection, _timestamp: str) -> MutationResult:
                repository = SummaryRepository(connection)
                current_definition = require_summary_definition(repository, summary_id)
                current_progress, _ = capture_summary_inputs(
                    connection, self._storage, current_definition, read_text=True
                )
                current_formal = AssetRepository(connection).find_current_published_revision(
                    summary_id
                )
                if (
                    current_definition.definition_revision != definition.definition_revision
                    or input_fingerprint(current_definition, current_progress) != fingerprint
                    or AssetRepository(connection).latest_revision(summary_id) != latest
                    or (None if current_formal is None else current_formal.revision)
                    != formal_revision
                    or repository.find_matching_revision(summary_id, fingerprint)
                    != unchanged_revision
                ):
                    raise RevisionConflictError("摘要定义、正式输入或匹配修订已变化；重新刷新。")
                if not _summary_sources_usable(
                    connection, self._storage, summary_id, unchanged_revision
                ):
                    raise SourceChangedError("摘要匹配修订的来源已不可用；重新刷新。")
                return MutationResult(
                    summary_id, unchanged_revision, SubjectKind.ASSET, "summary=unchanged"
                )

            outcome = writer.apply_mutation(
                context=context,
                key=key,
                action=SUMMARY_REFRESH_ACTION,
                payload=WritePayload(
                    "summary_refresh",
                    summary_id,
                    latest,
                    (
                        ("definition_revision", str(definition.definition_revision)),
                        ("input_fingerprint", fingerprint),
                        ("matching_revision", str(unchanged_revision)),
                        (
                            "formal_revision",
                            None if formal_revision is None else str(formal_revision),
                        ),
                    ),
                ),
                mutate=record_unchanged,
                now=now,
            )
            with self._storage.open() as connection:
                return _refresh_result(connection.raw, summary_id, outcome.revision, "unchanged")
        completed = tuple(
            replace(item, used_in_body=item.asset_id in extraction.used_assets) for item in progress
        )
        refresh = SummaryRefreshInput(
            definition.definition_revision, completed, fingerprint, extraction.warnings
        )
        archive = writer.register_source(
            context=context,
            key=IdempotencyKey(
                key.subject_id,
                REGISTER_SOURCE_ACTION,
                "summary-archive:" + key.scope + ":" + fingerprint,
            ),
            source_id=f"knowledge-source-{summary_id}",
            display_name="确定性项目摘要存档",
            payload=extraction.body.encode("utf-8"),
            sensitivity=Sensitivity.NORMAL,
            origin_uri="summary://" + summary_id,
            now=now,
        )
        changes = (
            ()
            if formal is None or formal.statement == extraction.body
            else (
                CandidateChange(
                    CandidateChangeKind.MODIFIED,
                    formal.statement,
                    extraction.body,
                    "按已选正式资料的精确修订与明确结构重新生成完整摘录；原句和证据标记保留。",
                ),
            )
        )
        outcome = writer.publish_asset_revision(
            context=context,
            key=key,
            asset_id=summary_id,
            kind=AssetKind.KNOWLEDGE,
            statement=extraction.body,
            source_id=f"knowledge-source-{summary_id}",
            source_version=archive.revision,
            expected_revision=latest,
            expected_formal_revision=None if formal is None else formal.revision,
            published_state=PublishedState.PENDING_REVIEW
            if extraction.requires_review
            else PublishedState.PUBLISHED,
            verification_state=VerificationState.UNVERIFIED,
            assertion_basis=AssertionBasis.AUTHOR,
            knowledge_metadata=KnowledgeMetadata(
                "项目决定与未决问题", "选定正式项目资料的确定性摘录", ("project-summary",)
            ),
            partition=KnowledgePartition.GENERAL,
            scope=definition.question,
            candidate_changes=changes,
            citations=extraction.citations,
            evidence_roles=tuple(
                EvidenceRoleRecordInput(
                    item.source_id,
                    item.source_version,
                    EvidenceRole.SUPPORTING,
                    note=f"正式输入 {item.progress.asset_id} r{item.progress.revision} 的确切正文依据",
                )
                for item in materials
                if item.progress.asset_id in extraction.used_assets
            ),
            summary_refresh=refresh,
            now=now,
        )
        with self._storage.open() as connection:
            return _refresh_result(
                connection.raw,
                summary_id,
                outcome.revision,
                "pending_review" if extraction.requires_review else "published",
            )

    def read(self, summary_id: str, *, revision: int | None = None) -> SummaryResult:
        require_asset_id(summary_id, field_name="summary_id")
        if revision is not None and (
            isinstance(revision, bool) or not isinstance(revision, int) or revision <= 0
        ):
            raise InvalidInputError("摘要修订须为正整数。")
        with self._storage.open() as connection:
            connection.raw.execute("BEGIN")
            repository = SummaryRepository(connection.raw)
            definition = require_summary_definition(repository, summary_id)
            assets = AssetRepository(connection.raw)
            formal = assets.find_current_published_revision(summary_id)
            if revision is not None:
                selected = assets.get_revision(summary_id, revision)
                stored = repository.find_revision(summary_id, revision)
                if stored is None:
                    raise InvalidInputError("所选修订没有摘要处理记录。")
                recorded_definition = repository.get_definition(
                    summary_id, stored.definition_revision
                )
                payload = _read_payload(
                    recorded_definition,
                    stored,
                    selected.statement,
                    "historical",
                    None if formal is None else formal.revision,
                )
                payload["published_state"] = selected.published_state.value
                payload["warnings"] = [*stored.warnings, "显式历史回查；不主张该摘要仍是当前依据。"]
                return SummaryResult(payload)
            progress, materials = capture_summary_inputs(
                connection.raw, self._storage, definition, read_text=True, tolerate_unreadable=True
            )
            fingerprint = input_fingerprint(definition, progress)
            stored = (
                None if formal is None else repository.find_revision(summary_id, formal.revision)
            )
            summary_entry = KnowledgeRepository(connection.raw).find_entry(summary_id)
            formal_sources_valid = (
                formal is not None
                and summary_entry is not None
                and summary_entry.state.value == "active"
                and _summary_sources_usable(
                    connection.raw, self._storage, summary_id, formal.revision
                )
            )
            if (
                formal is not None
                and stored is not None
                and stored.input_fingerprint == fingerprint
                and formal_sources_valid
            ):
                return SummaryResult(
                    _read_payload(definition, stored, formal.statement, "current", formal.revision)
                )
            extraction = extract_summary_inputs(definition, progress, materials)
            payload = _read_payload(
                definition,
                stored,
                extraction.body,
                "not_generated" if formal is None else "fallback",
                None if formal is None else formal.revision,
            )
            payload["warnings"] = [
                *extraction.warnings,
                "摘要尚未生成或依据已变化；以下仅摘录当前有效正式底层材料。",
            ]
            payload["fallback_inputs"] = [
                item.to_json()
                for item in progress
                if item.evidence_valid and item.entry_state is KnowledgeState.ACTIVE
            ]
            payload["fallback_citations"] = [item.to_json() for item in extraction.citations]
            return SummaryResult(payload)


def _require_key(context: WriteContext, key: IdempotencyKey, action: str) -> None:
    context.require(Capability.WRITE)
    if key.action != action or key.subject_id != context.subject_id:
        raise InvalidInputError("摘要请求的主体或 action 与写上下文不符。")


def _summary_sources_usable(
    connection: sqlite3.Connection, storage: StorageService, asset_id: str, revision: int
) -> bool:
    if not all(
        item.active
        for item in inspect_revision_sources(
            connection=connection,
            storage=storage,
            asset_id=asset_id,
            revision=revision,
        )
    ):
        return False
    try:
        require_active_sources(
            connection=connection,
            storage=storage,
            source_links=AssetRepository(connection).list_revision_sources(asset_id, revision),
        )
    except SourceChangedError:
        return False
    return True


def _refresh_result(
    connection: sqlite3.Connection, summary_id: str, revision: int, status: str
) -> SummaryResult:
    repository = SummaryRepository(connection)
    selected = repository.find_revision(summary_id, revision)
    if selected is None:
        raise StorageFailedError("摘要修订缺少处理记录。")
    formal = AssetRepository(connection).find_current_published_revision(summary_id)
    published = None if formal is None else repository.find_revision(summary_id, formal.revision)
    result: dict[str, object] = {
        "summary_id": summary_id,
        "status": status,
        "revision": revision,
        "formal_revision": None if formal is None else formal.revision,
        "definition_revision": selected.definition_revision,
        "formal_definition_revision": None if published is None else published.definition_revision,
        "processed_data_sequence": 0 if published is None else published.processed_data_sequence,
        "input_progress": []
        if published is None
        else [item.to_json() for item in published.input_progress],
        "refreshed_at": None if published is None else published.completed_at,
        "warnings": list(selected.warnings),
    }
    if formal is None or formal.revision != revision:
        result["candidate_progress"] = {
            "processed_data_sequence": selected.processed_data_sequence,
            "input_progress": [item.to_json() for item in selected.input_progress],
            "refreshed_at": selected.completed_at,
        }
    return SummaryResult(result)


def _read_payload(
    definition: SummaryDefinitionRecord,
    stored: SummaryRevisionRecord | None,
    body: str,
    state: str,
    formal_revision: int | None,
) -> dict[str, object]:
    return {
        **definition.to_json(),
        "state": state,
        "revision": None if stored is None else stored.revision,
        "formal_revision": formal_revision,
        "body": body,
        "processed_data_sequence": 0 if stored is None else stored.processed_data_sequence,
        "input_progress": []
        if stored is None
        else [item.to_json() for item in stored.input_progress],
        "refreshed_at": None if stored is None else stored.completed_at,
        "progress_applies_to_revision": None if stored is None else stored.revision,
        "progress_definition_revision": None if stored is None else stored.definition_revision,
        "body_origin": "underlying_formal_inputs"
        if state in {"fallback", "not_generated"}
        else "stored_summary",
        "warnings": [] if stored is None else list(stored.warnings),
        "fallback_inputs": [],
    }
