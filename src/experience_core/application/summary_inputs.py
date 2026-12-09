"""摘要服务与写协调器共用的确定性输入快照和事务内复核。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

from experience_core.adapters.files.text_store import compute_fingerprint
from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    SourceLinkRecord,
    SourceRepository,
)
from experience_core.adapters.sqlite.summary import SummaryDefinitionRecord, SummaryRepository
from experience_core.application.knowledge_sources import (
    inspect_revision_sources,
    inspect_source,
    require_active_sources,
)
from experience_core.application.storage import StorageService
from experience_core.domain.evidence import EvidenceCitationInput
from experience_core.domain.knowledge import KnowledgeState
from experience_core.domain.summary import (
    EXTRACTOR_VERSION,
    SUMMARY_INPUT_MAX_BYTES,
    SummaryExtraction,
    SummaryInputProgress,
    SummaryMaterial,
    SummaryRefreshInput,
    extract_project_summary,
)
from experience_core.errors import InvalidInputError, RevisionConflictError, SourceChangedError


def require_summary_definition(
    repository: SummaryRepository, summary_id: str
) -> SummaryDefinitionRecord:
    definition = repository.find_definition(summary_id)
    if definition is None:
        raise InvalidInputError("摘要尚未配置。")
    if definition.extractor_version != EXTRACTOR_VERSION:
        raise InvalidInputError("摘要提取规则版本不受支持，请重新配置已批准的规则。")
    return definition


def capture_summary_inputs(
    connection: sqlite3.Connection,
    storage: StorageService,
    definition: SummaryDefinitionRecord,
    *,
    read_text: bool,
    tolerate_unreadable: bool = False,
) -> tuple[tuple[SummaryInputProgress, ...], tuple[SummaryMaterial, ...]]:
    assets, knowledge, sources = (
        AssetRepository(connection),
        KnowledgeRepository(connection),
        SourceRepository(connection),
    )
    progress: list[SummaryInputProgress] = []
    materials: list[SummaryMaterial] = []
    total_bytes = 0
    for selected in definition.scope:
        formal = assets.find_current_published_revision(selected.asset_id)
        if formal is None:
            raise SourceChangedError(f"摘要输入 {selected.asset_id} 的正式修订已不可用。")
        record = knowledge.get_index_item(selected.asset_id, formal.revision)
        inspections = inspect_revision_sources(
            connection=connection,
            storage=storage,
            asset_id=selected.asset_id,
            revision=formal.revision,
        )
        links = tuple(
            sorted(
                {(item.source.source_id, item.source.source_version) for item in inspections}
                | {
                    (link.source_id, link.source_version)
                    for item in inspections
                    for link in item.upstream
                }
            )
        )
        source_links = tuple(SourceLinkRecord(source_id, version) for source_id, version in links)
        signatures: list[dict[str, object]] = []
        for link in source_links:
            item = inspect_source(connection=connection, storage=storage, link=link)
            signatures.append(
                {
                    "source_id": link.source_id,
                    "version": link.source_version,
                    "active": item.active,
                    "fingerprint": item.source.content_fingerprint,
                    "locator": None if item.text is None else item.text.locator,
                }
            )
        valid = bool(inspections) and all(item.active for item in inspections)
        checkpoint = SummaryInputProgress(
            selected.asset_id,
            formal.revision,
            selected.role,
            record.entry_state,
            valid,
            SummaryRepository(connection).last_data_sequence(
                asset_id=selected.asset_id, revision=formal.revision, sources=source_links
            ),
            compute_fingerprint(json.dumps(signatures, sort_keys=True).encode("utf-8")),
        )
        progress.append(checkpoint)
        if not read_text or not valid or record.entry_state is not KnowledgeState.ACTIVE:
            continue
        total_bytes += len(formal.statement.encode("utf-8"))
        if total_bytes > SUMMARY_INPUT_MAX_BYTES:
            raise InvalidInputError("选定摘要输入超过 2 MiB 正文预算；请缩小范围。")
        try:
            require_active_sources(
                connection=connection, storage=storage, source_links=source_links
            )
            source = sources.get_source(formal.source_id, formal.source_version)
            text = sources.get_source_text(formal.source_id, formal.source_version)
            payload = storage.text_store().read_bytes(text.locator)
            if (
                len(payload) != text.byte_size
                or compute_fingerprint(payload) != source.content_fingerprint
            ):
                raise SourceChangedError("摘要依据原文已不匹配其精确来源版本。")
            try:
                original = payload.decode(text.encoding)
            except (UnicodeError, LookupError) as exc:
                raise SourceChangedError("摘要依据原文编码不可读。") from exc
            offset = original.find(formal.statement)
            if offset < 0 or original.find(formal.statement, offset + 1) >= 0:
                raise SourceChangedError("摘要输入正文无法在其精确来源版本中唯一定位。")
        except SourceChangedError:
            if not tolerate_unreadable:
                raise
            progress[-1] = replace(checkpoint, evidence_valid=False)
            continue
        materials.append(
            SummaryMaterial(
                checkpoint,
                formal.statement,
                record.title,
                record.published_state,
                record.verification_state,
                record.assertion_basis,
                record.verification_scope,
                source.source_id,
                source.source_version,
                offset,
            )
        )
    return tuple(progress), tuple(materials)


def extract_summary_inputs(
    definition: SummaryDefinitionRecord,
    progress: tuple[SummaryInputProgress, ...],
    materials: tuple[SummaryMaterial, ...],
) -> SummaryExtraction:
    return extract_project_summary(
        question=definition.question,
        materials=materials,
        unavailable=tuple(
            item.asset_id
            for item in progress
            if not item.evidence_valid or item.entry_state is not KnowledgeState.ACTIVE
        ),
    )


def input_fingerprint(
    definition: SummaryDefinitionRecord, progress: tuple[SummaryInputProgress, ...]
) -> str:
    return compute_fingerprint(
        json.dumps(
            {
                "definition_revision": definition.definition_revision,
                "extractor_version": definition.extractor_version,
                "input_progress": [item.comparison_json() for item in progress],
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    )


def validate_summary_refresh(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    summary_id: str,
    statement: str,
    citations: tuple[EvidenceCitationInput, ...],
    refresh: SummaryRefreshInput,
    reviewing: bool,
) -> bool:
    """写锁内重查定义和数据快照，并核对正文确为当前规则生成，防止载荷自授发布权。"""
    definition = require_summary_definition(SummaryRepository(connection), summary_id)
    progress, materials = capture_summary_inputs(connection, storage, definition, read_text=True)
    fingerprint = input_fingerprint(definition, progress)
    if (
        definition.definition_revision != refresh.definition_revision
        or fingerprint != refresh.input_fingerprint
    ):
        raise RevisionConflictError("摘要问题、范围、正式输入或来源状态已变化；重新刷新。")
    extraction = extract_summary_inputs(definition, progress, materials)
    completed = tuple(
        replace(item, used_in_body=item.asset_id in extraction.used_assets) for item in progress
    )
    if (
        statement != extraction.body
        or citations != extraction.citations
        or refresh.input_progress != completed
        or refresh.warnings != extraction.warnings
    ):
        raise InvalidInputError("摘要正文、引用或进度不符合所选正式资料的确定性摘录。")
    return extraction.requires_review and not reviewing
