"""批次导入用例：清点 → 敏感分流 → 原文登记 → 持久化清单与续跑。

依据 [S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §4「批次恢复」：

> 先持久化该批次的选定范围、源快照及稳定写请求，再逐项调用 WriteCoordinator，
> 完成后更新清单。若中断在「源已提交、清单未记完成」之间，按原幂等键和相同载荷
> 重放、取得已有结果并补记清单；**不因恢复生成新键或新源版本**。

执行顺序与其理由：

1. **先清点并落清单**（一个事务）：把选定范围、来源快照与每项的**稳定写请求**
   （幂等键）写进库。此后中断不会丢失「这项该用哪个键」的信息。
2. **再逐项登记**：每项调用 ``WriteCoordinator``。受限项**不登记正文**，只记元信息。
3. **最后复核对账**：各分类之和必须等于清点总数。

硬约束：

- **模型调用为零**：本模块不导入任何模型/网络适配器，因此是结构性保证。
- **受限正文不进普通清单**：受限项只保留原因与定位，正文不写清单、不进日志。
- **中断后可续跑**：续跑按清单里**原有的**键与载荷重放，已提交项命中复用，
  不重复写入、不产生新源版本。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from experience_core.adapters.files.source_reader import PAGE_SIZE, ReadResult, SourceReader
from experience_core.adapters.files.text_store import compute_fingerprint
from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.repository import (
    AggregateEntryRecord,
    ImportBatchRecord,
    ImportItemRecord,
    ImportRepository,
    MustKeepRecord,
    RestrictedSourceRecord,
    ScreeningDecisionRecord,
    SourceIdentityRecord,
    SourceRepository,
)
from experience_core.application.storage import StorageService, utc_now
from experience_core.application.writes import (
    REGISTER_SOURCE_ACTION,
    WriteCoordinator,
)
from experience_core.domain.entries import (
    EntrySnapshot,
    ScreeningDecision,
    diff_entries,
    split_entries,
)
from experience_core.domain.identity import MarkerOrigin, find_must_keep_items
from experience_core.domain.imports import (
    DerivationKind,
    IdentityKind,
    ImportBatchState,
    ReadFailure,
    ScanCursor,
    ScanOutcome,
    SourceFormat,
    SourceItem,
    SourceSelection,
)
from experience_core.domain.screening import ScreeningResult, screen_text
from experience_core.domain.storage import Sensitivity
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext, WriteStatus
from experience_core.errors import (
    InvalidInputError,
    SourceChangedError,
    SourceUnreadableError,
    StorageFailedError,
)

# 页数上限：防止读取器缺陷（游标不推进）导致死循环；正常数据远小于该上限。
_MAX_SCAN_PAGES = 100_000

# 人工设限在 reasons 里的标记；导入判定据此区分「规则命中」与「人工判定」。
MANUAL_RESTRICTION_REASON = "manual_restriction"


@dataclass(frozen=True, slots=True)
class ScanSummary:
    """清点汇总：各分类计数 + 未支持项。

    对账有两个**互相独立**的条件，缺一不可（见 ``assert_reconciled``）：

    1. 各分类之和等于 ``total``——证明分类互斥且没有遗漏；
    2. ``total`` 等于 ``expected_total``——证明清单本身没有丢项。

    只有第 1 条时，清单丢行会让 ``total`` 跟着变小，于是对账照样通过：拿被检查的
    对象当自己的基准是无效对账。``expected_total`` 来自**独立记录**的清点总数
    （``import_batch.scanned_total``，在清点时写入、之后只读）。
    """

    batch_id: str | None
    total: int
    imported: int
    restricted: int
    needs_review: int
    unsupported: int
    failed: int
    pending: int
    unsupported_paths: tuple[str, ...] = ()
    # 清点时记录的独立基准；未持久化（仅内存汇总）时等于 total。
    expected_total: int = 0

    @property
    def classified_total(self) -> int:
        """各分类之和；必须等于 ``total``。"""
        return (
            self.imported
            + self.restricted
            + self.needs_review
            + self.unsupported
            + self.failed
            + self.pending
        )

    @property
    def missing_items(self) -> int:
        """相对独立基准缺少的项数；非零说明清单丢项。"""
        return self.expected_total - self.total


@dataclass(frozen=True, slots=True)
class ImportItemResult:
    """单项导入结果。"""

    item_index: int
    locator: str
    display_name: str
    outcome: ScanOutcome
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ImportRunReport:
    """一次导入（或续跑）的结果。"""

    batch_id: str
    summary: ScanSummary
    results: tuple[ImportItemResult, ...]
    applied: int
    reused: int
    skipped_restricted: int

    @property
    def model_calls(self) -> int:
        """本模块从不调用模型；显式给出 0 供验收核对。"""
        return 0


class ImportService:
    """把选定范围内的来源逐项登记进库，并持久化可续跑的清单。

    只通过 ``WriteCoordinator`` 写业务数据，不自行插表。
    """

    def __init__(self, service: StorageService, *, readers: Iterable[SourceReader]) -> None:
        self._service = service
        configured = tuple(readers)
        if not configured:
            raise InvalidInputError("ImportService requires at least one source reader")
        self._readers = configured

    @property
    def service(self) -> StorageService:
        return self._service

    # ---- 清点 ----

    def scan(
        self,
        selection: SourceSelection,
        *,
        context: WriteContext,
        now: str | None = None,
    ) -> ScanSummary:
        """清点选定范围并**持久化**批次与清单（不登记任何来源）。

        拆分「清点」与「登记」是刻意的：先落清单，中断后才有据可依地续跑。
        清点会写批次与清单，因此必须在读取来源或打开数据库之前先确认 ``WRITE``：
        只读上下文不能借清点产生持久记录。
        """
        context.require(Capability.WRITE)
        timestamp = now or utc_now()
        batch_id = uuid4().hex

        items: list[SourceItem] = []
        # 每个读取器都会把「我不支持的文件」报成 unsupported，因此在配置了多个读取器
        # 时，一个文件会被**别的**读取器误报为不支持（例如 .md 被 Codex 读取器报成
        # 不支持，而文本读取器正好支持它），同一个文件还被重复列出。这里按「是否被
        # 任一读取器收下」统一裁定：只有所有读取器都不支持的文件才算 unsupported。
        claimed: set[str] = set()
        reported: dict[str, str] = {}
        for reader in self._readers:
            reader_items, reader_unsupported = self._drain(reader, selection)
            items.extend(reader_items)
            claimed.update(normalize_locator(item.locator) for item in reader_items)
            for path in reader_unsupported:
                reported.setdefault(normalize_locator(path), path)
        unsupported = [path for key, path in reported.items() if key not in claimed]

        # 不支持的来源也落成清单项（outcome=unsupported）：否则它们在清点时报了
        # 一次、run 之后就消失了，两次的「清点总数」对不上，也无法从清单看出目录
        # 里到底有哪些被排除的文件。
        records = _plan_items(batch_id, items)
        for offset, path in enumerate(unsupported):
            records.append(_unsupported_record(batch_id, len(records) + offset, path))
        with self._service.open() as connection, transaction(connection.raw):
            repository = ImportRepository(connection.raw)
            repository.add_batch(
                ImportBatchRecord(
                    batch_id=batch_id,
                    started_at=timestamp,
                    selection_roots=selection.roots,
                    state=ImportBatchState.RUNNING,
                    subject_id=context.subject_id,
                    scanned_total=len(records),
                )
            )
            for record in records:
                repository.add_item(record)

        # 不支持的项已经落成清单项，因此不再单独累加，避免重复计数；
        # unsupported_paths 只用于展示「哪些文件被排除」。
        return self._summarize(batch_id, records, unsupported_paths=unsupported)

    def _drain(
        self, reader: SourceReader, selection: SourceSelection
    ) -> tuple[list[SourceItem], list[str]]:
        """把单个读取器的分页结果取完；不因分页上限而漏项。"""
        items: list[SourceItem] = []
        unsupported: list[str] = []
        cursor: ScanCursor | None = None
        for _ in range(_MAX_SCAN_PAGES):
            page = reader.scan(selection, cursor, selection)
            items.extend(page.items)
            unsupported.extend(page.unsupported)
            if page.next_cursor is None:
                return items, unsupported
            cursor = page.next_cursor
        raise StorageFailedError("source scan did not terminate")  # pragma: no cover

    def _summarize(
        self,
        batch_id: str | None,
        records: list[ImportItemRecord],
        *,
        unsupported_paths: list[str] | None = None,
        expected_total: int | None = None,
    ) -> ScanSummary:
        """按清单项统计各分类，并与独立基准对账。

        不支持的项也算在 ``records`` 里（它们有自己的 outcome），因此总数直接来自
        清单长度。``expected_total`` 是清点时记录的基准：**必须传入**，否则对账会
        退化成「自己等于自己」——清单丢行也发现不了。
        """
        counts = dict.fromkeys(ScanOutcome, 0)
        for record in records:
            counts[record.outcome] += 1
        paths = (
            tuple(sorted(unsupported_paths))
            if unsupported_paths is not None
            else tuple(
                sorted(
                    record.locator
                    for record in records
                    if record.outcome is ScanOutcome.UNSUPPORTED
                )
            )
        )
        total = len(records)
        summary = ScanSummary(
            batch_id=batch_id,
            total=total,
            imported=counts[ScanOutcome.IMPORTED],
            restricted=counts[ScanOutcome.RESTRICTED],
            needs_review=counts[ScanOutcome.NEEDS_REVIEW],
            unsupported=counts[ScanOutcome.UNSUPPORTED],
            failed=counts[ScanOutcome.FAILED],
            pending=counts[ScanOutcome.PENDING],
            unsupported_paths=paths,
            # 未给基准时用当前总数（仅用于尚未落库的内存汇总）。
            expected_total=total if expected_total is None else expected_total,
        )
        assert_reconciled(summary)
        return summary

    # ---- 登记 ----

    def run(
        self,
        batch_id: str,
        *,
        context: WriteContext,
        now: str | None = None,
    ) -> ImportRunReport:
        """执行（或续跑）一个批次的登记。

        续跑复用清单里**原有的**幂等键，因此已提交的项命中复用、不重复写入、不产生
        新源版本。受限项不登记正文。

        ``run`` 会更新清单项与批次状态，甚至在没有待处理项时也会把批次标为完成；
        因此权限检查必须在读取批次之前完成，不能依赖某条来源登记在循环内晚失败。
        """
        context.require(Capability.WRITE)
        timestamp = now or utc_now()
        coordinator = WriteCoordinator(self._service)
        results: list[ImportItemResult] = []
        applied = 0
        reused = 0
        restricted = 0

        with self._service.open() as connection:
            repository = ImportRepository(connection.raw)
            batch = repository.get_batch(batch_id)
            if batch.subject_id != context.subject_id:
                raise InvalidInputError(
                    f"batch {batch_id} belongs to another subject; refusing to continue"
                )
            items = list(repository.list_items(batch_id))

        for item in items:
            if item.outcome is ScanOutcome.PENDING:
                outcome = self._import_one(
                    coordinator=coordinator,
                    context=context,
                    item=item,
                    timestamp=timestamp,
                )
                results.append(outcome.result)
                if outcome.result.outcome is ScanOutcome.IMPORTED:
                    if outcome.status is WriteStatus.APPLIED:
                        applied += 1
                    else:
                        reused += 1
                elif outcome.result.outcome is ScanOutcome.RESTRICTED:
                    restricted += 1
                continue
            # 非 pending 项在本次 run 中保持原状：不重复处理，也不覆盖既有结果。
            # 说明文字要如实反映**为什么**没处理——失败项是清点时就失败的，不该
            # 被说成「已处理」。
            results.append(
                ImportItemResult(
                    item_index=item.item_index,
                    locator=item.locator,
                    display_name=item.display_name,
                    outcome=item.outcome,
                    detail=_skip_detail(item),
                )
            )
            if item.outcome is ScanOutcome.RESTRICTED:
                restricted += 1

        records = self._reload_items(batch_id)
        # 用批次表里清点时记录的 scanned_total 作为**独立基准**：清单若丢行，
        # _summarize 会报错，因此不会把不完整的批次标为完成。
        summary = self._summarize(batch_id, records, expected_total=batch.scanned_total)
        if all(record.outcome is not ScanOutcome.PENDING for record in records):
            self._set_state(batch_id, ImportBatchState.COMPLETED)

        return ImportRunReport(
            batch_id=batch_id,
            summary=summary,
            results=tuple(results),
            applied=applied,
            reused=reused,
            skipped_restricted=restricted,
        )

    def _import_one(
        self,
        *,
        coordinator: WriteCoordinator,
        context: WriteContext,
        item: ImportItemRecord,
        timestamp: str,
    ) -> _ItemOutcome:
        """登记一项：读取 → 复核版本 → 敏感分流 → 登记来源 → 记录身份与标记。"""
        reader = self._reader_for(item.source_format)
        if reader is None:
            return self._fail_item(item, "no reader is configured for this source format")
        selection = SourceSelection(roots=(str(Path(item.locator).parent),))
        try:
            read = reader.read(item.locator, item.snapshot_fingerprint, selection)
        except SourceChangedError as exc:
            # 来源在清点之后变了：分类必须保留为 SOURCE_CHANGED。统一改写成
            # UNREADABLE 会让调用方分不清「文件被改了、需要重新清点」和「文件读不了」，
            # 也就无法据原因决定下一步（契约 §3 要求坏编码/无法读取**分别**报告）。
            return self._fail_item(item, str(exc), ReadFailure.SOURCE_CHANGED)
        except SourceUnreadableError as exc:
            # 读取器已判定具体原因（坏编码、超限、非文件、不可读），原样保留。
            return self._fail_item(item, str(exc), _require_read_failure(exc.reason))
        except InvalidInputError as exc:
            return self._fail_item(item, str(exc), ReadFailure.UNREADABLE)

        screening = screen_text(read.text)
        fingerprint = compute_fingerprint(read.payload)
        verdict = self._restriction_verdict(fingerprint=fingerprint, screening=screening)
        if verdict.restricted:
            # 受限：**不登记为普通来源**，但把正文**受控暂存**起来。
            #
            # 只标清单是不够的：原输入一旦被修改或移走，「当时命中的到底是什么内容」
            # 就再也取不回来了，人工判断误报也无从依据。因此这里把正文按内容寻址
            # 存入受控存储（与普通原文同一套安全写入机制），并在独立表里记元信息。
            # 受限正文仍不进普通清单、不进日志，也不发送模型。
            self._stage_restricted(
                item=item,
                read=read,
                screening=verdict.screening,
                timestamp=timestamp,
                fingerprint=fingerprint,
            )
            self._set_outcome(item, outcome=ScanOutcome.RESTRICTED, detail=verdict.detail)
            return _ItemOutcome(
                result=ImportItemResult(
                    item_index=item.item_index,
                    locator=item.locator,
                    display_name=item.display_name,
                    outcome=ScanOutcome.RESTRICTED,
                    detail=verdict.detail,
                ),
                status=WriteStatus.REUSED,
            )

        # 命中过规则但已被人工解除：仍留痕，使清单能解释「原本命中、经判断后放行」。
        if screening.restricted:
            self._stage_restricted(
                item=item,
                read=read,
                screening=screening,
                timestamp=timestamp,
                fingerprint=fingerprint,
            )

        # 派生材料的上游解析在**登记之前**：引用解析不到时应留待裁定，而不是当成
        # 普通材料直接导入——那会把「不知来源的 AI 转述」变成独立证据（V02）。
        unresolved = self._unresolved_upstreams(item)
        if unresolved:
            reason = (
                f"upstream references not found: {', '.join(sorted(unresolved))}; "
                "the derivation cannot be traced"
            )
            self._set_outcome(
                item,
                outcome=ScanOutcome.NEEDS_REVIEW,
                detail=reason,
                review_reason=reason,
            )
            return _ItemOutcome(
                result=ImportItemResult(
                    item_index=item.item_index,
                    locator=item.locator,
                    display_name=item.display_name,
                    outcome=ScanOutcome.NEEDS_REVIEW,
                    detail=reason,
                ),
                status=WriteStatus.REUSED,
            )

        key = IdempotencyKey(
            subject_id=context.subject_id,
            action=REGISTER_SOURCE_ACTION,
            scope=import_scope(item.locator, item.snapshot_fingerprint),
        )
        source_id = source_id_for(item)
        outcome = coordinator.register_source(
            context=context,
            key=key,
            source_id=source_id,
            display_name=item.display_name,
            payload=read.payload,
            sensitivity=Sensitivity.NORMAL,
            origin_uri=item.locator,
            now=timestamp,
        )
        self._record_identity_and_markers(
            source_id=source_id,
            source_version=outcome.revision,
            item=item,
            text=read.text,
            timestamp=timestamp,
        )
        detail = f"source_version={outcome.revision}"
        self._set_outcome(
            item,
            outcome=ScanOutcome.IMPORTED,
            detail=detail,
            source_id=source_id,
            source_version=outcome.revision,
        )
        return _ItemOutcome(
            result=ImportItemResult(
                item_index=item.item_index,
                locator=item.locator,
                display_name=item.display_name,
                outcome=ScanOutcome.IMPORTED,
                detail=detail,
            ),
            status=outcome.status,
        )

    def _record_identity_and_markers(
        self,
        *,
        source_id: str,
        source_version: int,
        item: ImportItemRecord,
        text: str,
        timestamp: str,
    ) -> None:
        """在同一事务内记录来源身份与必须保留项。

        标记来源按材料性质如实记录：AI 派生材料里的标记是**转述**，不冒充用户直接
        标记（验收 V27）。
        """
        markers = find_must_keep_items(
            text,
            source_id=source_id,
            source_version=source_version,
            origin=(
                MarkerOrigin.AI_RELAYED
                if item.derivation is DerivationKind.AI_SUMMARY
                else MarkerOrigin.USER_DIRECT
            ),
        )
        # 聚合材料才切条目：普通文本材料没有「条目身份」这回事，凭空切分会造出
        # 并不存在的结构。
        entries = split_entries(text) if item.derivation is DerivationKind.AI_SUMMARY else ()
        with self._service.open() as connection, transaction(connection.raw):
            repository = ImportRepository(connection.raw)
            repository.add_identity(
                SourceIdentityRecord(
                    identity_kind=IdentityKind.LOCATOR,
                    identity_value=import_scope(item.locator, item.snapshot_fingerprint),
                    source_id=source_id,
                    source_version=source_version,
                    recorded_at=timestamp,
                )
            )
            for marker in markers:
                repository.add_must_keep(
                    MustKeepRecord(
                        source_id=source_id,
                        source_version=source_version,
                        marker=marker.marker,
                        excerpt=marker.excerpt,
                        char_offset=marker.char_offset,
                        origin=marker.origin,
                        recorded_at=timestamp,
                    )
                )
            # 聚合材料的条目映射：记录每个条目的**身份键**与在**该源版本**中的位置，
            # 使后续修订能按身份而非位置识别条目（重排不产生新条目）。
            #
            # **消费版本间差异**：只切分而不比对，等于把每次聚合修订都当成一份全新的
            # 文件——上一版的条目与这一版毫无关系，纠正也就无从追溯。判定交给领域层的
            # ``diff_entries``：它按身份键分出保持/移动/新增，并对「同标题改了正文」
            # 「同正文改了标题」「任一侧键重复」给出待审原因（验收 V01：聚合文件局部
            # 变化不得把全部条目变成新经历）。应用层只负责把结论落库。
            previous = (
                repository.list_aggregate_entries(source_id, source_version - 1)
                if source_version > 1
                else ()
            )
            previous_snapshots = tuple(_snapshot_from_record(record) for record in previous)
            # 版本间差异**完全交给领域层判定**：``diff_entries`` 已经实现了
            # 「同标题→正文被修订」「同正文→标题被改」「任一版本键重复→整体待审」
            # 三类结构线索，并在原因里说明是哪一条。应用层再写一套更弱的配对逻辑
            # 只会与它不一致——之前正是如此，导致「只改标题」在持久化后既无待审原因、
            # 也无旧条目关联。
            diff = diff_entries(previous_snapshots, entries)
            # 待审条目 → 原因；并用上一版偏移反查它取代了哪一条，使新旧条目可追溯。
            awaiting_reason = {m.entry_key: m.review_reason for m in diff.awaiting}
            previous_by_offset = {entry.char_offset: entry.entry_key for entry in previous}
            supersedes = {
                mapping.entry_key: previous_by_offset.get(mapping.previous_offset)
                for mapping in diff.awaiting
                if mapping.previous_offset is not None
            }
            for entry in entries:
                reason = awaiting_reason.get(entry.entry_key)
                repository.add_aggregate_entry(
                    AggregateEntryRecord(
                        source_id=source_id,
                        source_version=source_version,
                        entry_key=entry.entry_key,
                        title=entry.title,
                        char_offset=entry.char_offset,
                        byte_size=entry.byte_size,
                        basis=entry.basis,
                        # 正文指纹必须真的写进去：版本间配对全靠它。漏传时它退化成空串，
                        # 「只改标题」与「正文被纠正」就再也分不出来——配对静默失效，
                        # 表面上不报错，只是修订关联永远为空。
                        body_fingerprint=entry.body_fingerprint,
                        review_reason=reason,
                        supersedes_key=supersedes.get(entry.entry_key),
                        recorded_at=timestamp,
                    )
                )

    def _unresolved_upstreams(self, item: ImportItemRecord) -> tuple[str, ...]:
        """返回清单里**解析不到**的上游引用。

        只有派生材料才谈上游。已登记的上游用 ``source_identity`` 的定位身份比对：
        能对上说明这次转述确实指向一份已导入的材料，可关联；对不上就该留待裁定。
        """
        if item.derivation is DerivationKind.DIRECT or not item.upstream_references:
            return ()
        unresolved: list[str] = []
        with self._service.open() as connection:
            repository = ImportRepository(connection.raw)
            for reference in item.upstream_references:
                if not repository.exists_source_with_origin(_upstream_scope(reference)):
                    unresolved.append(reference)
        return tuple(unresolved)

    def _restriction_verdict(
        self, *, fingerprint: str, screening: ScreeningResult
    ) -> _RestrictionVerdict:
        """决定这份内容是否受限，综合**规则命中**与**人工判定**两路。

        两路都必须读，缺一个就有真实的漏洞：

        - 只看规则：``restrict_source`` 人工设限过的内容下一批照常导入，用户明确说过
          「这份敏感」而系统照收，设限成了空操作。
        - 只看人工记录：规则命中的新材料不会受限。

        人工**解除**优先于规则命中（误报纠正），人工**设限**优先于规则未命中。
        判定按**内容指纹**跨批次生效：同一份内容在哪个批次被判定，后续批次都沿用，
        否则每批都要重新处理一次，用户的判断等于不作数。
        """
        with self._service.open() as connection:
            existing = ImportRepository(connection.raw).find_restricted(f"rst-{fingerprint[:32]}")
        if existing is not None:
            if existing.released:
                # 人工解除：按普通材料处理（仍留痕说明它原本命中过）。
                return _RestrictionVerdict(restricted=False, screening=screening, detail="")
            if existing.reasons == (MANUAL_RESTRICTION_REASON,):
                # 人工设限且未被解除：这正是本函数要覆盖的缺口。
                return _RestrictionVerdict(
                    restricted=True,
                    screening=screening,
                    detail="manually restricted by an operator",
                )
            # 规则命中且未解除：沿用当时的原因。
            return _RestrictionVerdict(
                restricted=True,
                screening=screening,
                detail=f"restricted by screening rules: {'、'.join(existing.reasons)}",
            )
        if screening.restricted:
            return _RestrictionVerdict(
                restricted=True, screening=screening, detail=screening.detail
            )
        return _RestrictionVerdict(restricted=False, screening=screening, detail="")

    def _stage_restricted(
        self,
        *,
        item: ImportItemRecord,
        read: ReadResult,
        screening: ScreeningResult,
        timestamp: str,
        fingerprint: str,
    ) -> None:
        """把受限正文受控暂存，并记录元信息与**批次关联**。

        正文用与普通原文相同的**内容寻址**存储写入：同一内容重复暂存不会产生副本，
        写入本身可安全重试。元信息进独立表，因此普通来源读取路径看不到它。

        ``fingerprint`` 是分流判定时已算出的内容指纹，用于形成稳定的受限项标识：
        同一份内容无论在哪个批次命中都得到同一个 ``restricted_id``，解除因此跨批次
        生效。
        """
        stored = self._service.text_store().store_bytes(read.payload)
        restricted_id = f"rst-{fingerprint[:32]}"
        with self._service.open() as connection, transaction(connection.raw):
            ImportRepository(connection.raw).add_restricted(
                RestrictedSourceRecord(
                    restricted_id=restricted_id,
                    batch_id=item.batch_id,
                    locator=item.locator,
                    display_name=item.display_name,
                    content_fingerprint=stored.content_fingerprint,
                    locator_stored=stored.locator,
                    byte_size=stored.byte_size,
                    reasons=tuple(reason.value for reason in screening.reasons),
                    detected_at=timestamp,
                )
            )

    def restrict_source(
        self,
        source_id: str,
        source_version: int,
        *,
        reason: str,
        context: WriteContext,
        now: str | None = None,
    ) -> RestrictedSourceRecord:
        """把一份**已导入的普通材料**人工设为受限。

        规则只覆盖少量可解释模式，因此「规则没命中但确实敏感」的材料需要一个入口，
        否则用户只能删掉它或改原文——那等于让工具的能力边界决定用户怎么存资料。

        做法是把它按内容寻址**复制进受控暂存**并标记受限；原普通来源保留不动
        （受限只影响处理与读取路径，不做破坏性操作）。留痕与解除同样走
        ``screening_decision``，因此「谁在何时因何设限」可查。
        """
        context.require(Capability.WRITE)
        if not reason.strip():
            raise InvalidInputError("a manual restriction must record its reason")
        timestamp = now or utc_now()
        payload = self._service.read_source_text(source_id, source_version)
        with self._service.open() as connection:
            locator = (
                SourceRepository(connection.raw).get_source_text(source_id, source_version).locator
            )
        stored = self._service.text_store().store_bytes(payload)
        record = RestrictedSourceRecord(
            restricted_id=f"rst-{stored.content_fingerprint[:32]}",
            locator=locator,
            display_name=f"{source_id}#{source_version}",
            content_fingerprint=stored.content_fingerprint,
            locator_stored=stored.locator,
            byte_size=stored.byte_size,
            reasons=(MANUAL_RESTRICTION_REASON,),
            detected_at=timestamp,
            source_id=source_id,
            source_version=source_version,
        )
        with self._service.open() as connection, transaction(connection.raw):
            repository = ImportRepository(connection.raw)
            repository.add_restricted(record)
            # 复用原文快照不能复用旧的解除状态；本次设限与决定历史必须同事务生效。
            repository.set_restricted_released(record.restricted_id, released=False)
            repository.add_screening_decision(
                ScreeningDecisionRecord(
                    decision_id=uuid4().hex,
                    restricted_id=record.restricted_id,
                    decision=ScreeningDecision.RESTRICT,
                    reason=reason,
                    decided_at=timestamp,
                    subject_id=context.subject_id,
                )
            )
        return record

    def _reader_for(self, source_format: SourceFormat) -> SourceReader | None:
        for reader in self._readers:
            if reader.source_format is source_format:
                return reader
        return None

    def _fail_item(
        self,
        item: ImportItemRecord,
        detail: str,
        reason: ReadFailure = ReadFailure.UNREADABLE,
    ) -> _ItemOutcome:
        """把一项记为失败，并**保留具体原因**。

        ``reason`` 有默认值只是为了少写样板；调用方应尽量给出确切分类，因为清单里
        的 failure 字段是调用方据以决定下一步的依据。
        """
        self._set_outcome(
            item,
            outcome=ScanOutcome.FAILED,
            detail=detail,
            failure=reason,
        )
        return _ItemOutcome(
            result=ImportItemResult(
                item_index=item.item_index,
                locator=item.locator,
                display_name=item.display_name,
                outcome=ScanOutcome.FAILED,
                detail=detail,
            ),
            status=WriteStatus.REUSED,
        )

    def _set_outcome(
        self,
        item: ImportItemRecord,
        *,
        outcome: ScanOutcome,
        detail: str,
        failure: ReadFailure | None = None,
        review_reason: str | None = None,
        source_id: str | None = None,
        source_version: int | None = None,
    ) -> None:
        """把清单项的完成状态写回。

        每个项用**独立的短事务**：长事务跨越多项会让并发写长时间被阻塞，而清单状态
        本身不需要与后续项原子。业务写入（源与事件）已在 ``WriteCoordinator`` 的
        事务里保证原子。
        """
        with self._service.open() as connection, transaction(connection.raw):
            ImportRepository(connection.raw).set_item_outcome(
                batch_id=item.batch_id,
                item_index=item.item_index,
                outcome=outcome,
                detail=detail,
                failure=failure,
                review_reason=review_reason,
                source_id=source_id,
                source_version=source_version,
            )

    def _reload_items(self, batch_id: str) -> list[ImportItemRecord]:
        with self._service.open() as connection:
            return list(ImportRepository(connection.raw).list_items(batch_id))

    def _set_state(self, batch_id: str, state: ImportBatchState) -> None:
        with self._service.open() as connection, transaction(connection.raw):
            ImportRepository(connection.raw).set_batch_state(batch_id, state)

    def summarize(self, batch_id: str) -> ScanSummary:
        """读取某批次的清单，并与清点时记录的基准对账。"""
        with self._service.open() as connection:
            batch = ImportRepository(connection.raw).get_batch(batch_id)
        records = self._reload_items(batch_id)
        return self._summarize(batch_id, records, expected_total=batch.scanned_total)

    # ---- 人工处理敏感误报 ----

    def list_restricted(self, batch_id: str) -> tuple[RestrictedSourceRecord, ...]:
        """列出某批次暂存的受限项（元信息，不含正文）。"""
        with self._service.open() as connection:
            return ImportRepository(connection.raw).list_restricted(batch_id)

    def read_restricted_text(self, restricted_id: str, *, context: WriteContext) -> bytes:
        """取回受限原文的**当时内容**。

        需要读取能力：受限正文比普通原文更敏感，不因为「已经暂存」就默认可读。
        返回的是暂存时的快照，因此原输入后来被修改或移走也不影响。
        """
        context.require(Capability.READ)
        with self._service.open() as connection:
            record = ImportRepository(connection.raw).find_restricted(restricted_id)
        if record is None:
            raise InvalidInputError(f"restricted source not found: {restricted_id}")
        return self._service.text_store().read_bytes(record.locator_stored)

    def decide_restricted(
        self,
        restricted_id: str,
        *,
        decision: ScreeningDecision,
        reason: str,
        context: WriteContext,
        now: str | None = None,
    ) -> ScreeningDecisionRecord:
        """人工设限或**解除误报**，并留痕。

        解除误报是必需的：筛查是启发式，必然有误报；没有纠正入口，命中的普通内容
        就永久卡住，用户只能去改原文来绕过——那等于让工具的错误改变用户的资料。

        ``reason`` 必填：无论设限还是解除，都要记下依据，便于日后复核是谁、为什么
        放行或拦下。解除只改 ``released`` 标记，**不删除**暂存原文，以便追溯当时
        命中的到底是什么。
        """
        context.require(Capability.WRITE)
        if not reason.strip():
            raise InvalidInputError("a screening decision must record its reason")
        timestamp = now or utc_now()
        record = ScreeningDecisionRecord(
            decision_id=uuid4().hex,
            restricted_id=restricted_id,
            decision=decision,
            reason=reason,
            decided_at=timestamp,
            subject_id=context.subject_id,
        )
        with self._service.open() as connection, transaction(connection.raw):
            repository = ImportRepository(connection.raw)
            repository.set_restricted_released(
                restricted_id, released=decision is ScreeningDecision.RELEASE
            )
            repository.add_screening_decision(record)
        return record

    def screening_history(self, restricted_id: str) -> tuple[ScreeningDecisionRecord, ...]:
        """读取某个受限项的人工决定历史。"""
        with self._service.open() as connection:
            return ImportRepository(connection.raw).list_screening_decisions(restricted_id)

    def batch_state(self, batch_id: str) -> ImportBatchState:
        """读取批次状态；``running`` 表示中断未完成、可续跑。"""
        with self._service.open() as connection:
            return ImportRepository(connection.raw).get_batch(batch_id).state


@dataclass(frozen=True, slots=True)
class _RestrictionVerdict:
    """受限判定的结论：是否受限、依何原因。"""

    restricted: bool
    screening: ScreeningResult
    detail: str


@dataclass(frozen=True, slots=True)
class _ItemOutcome:
    result: ImportItemResult
    status: WriteStatus


def _skip_detail(item: ImportItemRecord) -> str:
    """说明一项为何在本次 run 中没有被登记。

    如实区分三种情形：续跑时已完成的、清点时就读不出来的、以及需要人工裁定的。
    把它们统一写成「已处理」会掩盖尚未解决的问题。
    """
    if item.outcome is ScanOutcome.IMPORTED:
        return item.detail or "already imported in an earlier run"
    if item.outcome is ScanOutcome.UNSUPPORTED:
        return "format is not supported"
    if item.outcome is ScanOutcome.FAILED:
        reason = item.failure.value if item.failure else "unknown"
        return f"failed during scan: {reason}"
    if item.outcome is ScanOutcome.NEEDS_REVIEW:
        return f"awaiting review: {item.review_reason or 'identity is uncertain'}"
    if item.outcome is ScanOutcome.RESTRICTED:
        return item.detail or "restricted content is not queued for processing"
    return item.detail or "not processed"


def import_scope(locator: str, snapshot_fingerprint: str) -> str:
    """由来源定位与**内容指纹**推导稳定的幂等键 scope。

    两个成分都必要，且各自对应验收里的一条语义：

    - **含定位**：同一份文件在另一批次重跑得到同一个键，因此命中复用，而不是再写
      一版（V01「另一批次导入同版本」）。
    - **含内容指纹**：文件内容变了就是**同源新版本**，必须用不同的键去登记，
      由 ``WriteCoordinator`` 推进 ``source_version``（V01「同源新版本」）。只用
      定位会让「新版本」被判成同键异载荷冲突，把正常的新版本挡在门外。
    - 不含批次号：键必须跨批次稳定，否则复用无从谈起。
    """
    return f"{normalize_locator(locator)}|{snapshot_fingerprint}"


def normalize_locator(locator: str) -> str:
    """把定位规范化为稳定的比较形式（分隔符统一、大小写不敏感）。"""
    if not locator.strip():
        raise InvalidInputError("locator must not be empty")
    return locator.replace("\\", "/").rstrip("/").casefold()


def source_id_for(item: ImportItemRecord) -> str:
    """由来源定位推导稳定的 ``source_id``。

    用定位（而非内容）决定：同一文件重复导入得到同一 ``source_id``，因此
    ``WriteCoordinator`` 会把它作为**同一源**推进 ``source_version``，而不是每次
    造一个互不相关的新源。
    """
    basis = normalize_locator(item.locator).encode("utf-8")
    return f"src-{compute_fingerprint(basis)[:32]}"


def assert_reconciled(summary: ScanSummary) -> None:
    """核对清点分类，两个条件都必须成立。

    1. 各分类之和等于 ``total``——分类互斥、没有遗漏或重复归入；
    2. ``total`` 等于 ``expected_total``——清单**本身**没有丢项。

    第 2 条不可省：``total`` 由清单行数算出，拿它当自己的基准等于没有基准，清单
    丢一行时对账会照常通过并标为完成，报表看起来正常而实际少了内容
    （[来源契约](../../docs/EXTENSION_CONTRACTS.md) §3「合计可对账」）。
    """
    if summary.classified_total != summary.total:
        raise StorageFailedError(
            "scan classification does not reconcile: "
            f"total={summary.total} classified={summary.classified_total}"
        )
    if summary.total != summary.expected_total:
        raise StorageFailedError(
            "import list does not match the recorded scan total: "
            f"expected={summary.expected_total} found={summary.total} "
            f"(missing {summary.missing_items}); the list is incomplete"
        )


def batch_is_resumable(state: ImportBatchState) -> bool:
    """该批次是否可以续跑（``running`` 表示中断未完成）。"""
    return state is ImportBatchState.RUNNING


def scan_page_size() -> int:
    """暴露读取分页上限，供入口与文档引用同一数值。"""
    return PAGE_SIZE


def parse_selection_roots(raw: str) -> tuple[str, ...]:
    """解析持久化的选定范围（JSON 数组）。"""
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise InvalidInputError(f"selection roots are not valid JSON: {raw}") from exc
    if not isinstance(parsed, list):
        raise InvalidInputError("selection roots must be a JSON array")
    return tuple(str(item) for item in parsed)


def _require_read_failure(value: object) -> ReadFailure:
    """把异常携带的原因收窄为 ``ReadFailure``。

    读取器保证传入的是 ``ReadFailure``；这里显式校验，避免错误的原因类型被写进清单
    后在下游才爆出难以定位的问题。
    """
    if not isinstance(value, ReadFailure):
        raise InvalidInputError(f"unexpected read failure reason: {value!r}")
    return value


def _unsupported_record(batch_id: str, index: int, locator: str) -> ImportItemRecord:
    """为格式不受支持的来源建一条清单项。

    落成清单项而不是只在清点时提一句：这样「清点总数」在 scan 与 run 两次都一致，
    且从清单就能看出目录里有**哪些**文件被排除（契约要求不静默跳过）。
    """
    return ImportItemRecord(
        batch_id=batch_id,
        item_index=index,
        locator=locator,
        display_name=Path(locator).name,
        source_format=SourceFormat.TEXT,
        derivation=DerivationKind.DIRECT,
        snapshot_fingerprint="",
        byte_size=0,
        outcome=ScanOutcome.UNSUPPORTED,
        detail="format is not supported",
        idempotency_key=None,
        payload_fingerprint=None,
    )


def _plan_items(batch_id: str, items: list[SourceItem]) -> list[ImportItemRecord]:
    """把清点结果转成清单项（含稳定幂等键）。"""
    records: list[ImportItemRecord] = []
    for index, item in enumerate(items):
        if item.failure is not None:
            outcome, failure, review_reason = ScanOutcome.FAILED, item.failure, None
        elif item.review_reason is not None:
            outcome, failure, review_reason = (
                ScanOutcome.NEEDS_REVIEW,
                None,
                item.review_reason,
            )
        else:
            outcome, failure, review_reason = ScanOutcome.PENDING, None, None
        records.append(
            ImportItemRecord(
                batch_id=batch_id,
                item_index=index,
                locator=item.locator,
                display_name=item.display_name,
                source_format=item.source_format,
                derivation=item.derivation,
                snapshot_fingerprint=item.snapshot_fingerprint,
                byte_size=item.byte_size,
                outcome=outcome,
                failure=failure,
                review_reason=review_reason,
                # 清单里记录的是**稳定 scope**（来源定位），登记时用受信主体与它
                # 组成真正的幂等键。刻意不把主体写死在计划阶段：主体属于受信上下文，
                # 而计划阶段还没有上下文。
                idempotency_key=import_scope(item.locator, item.snapshot_fingerprint),
                payload_fingerprint=None,
                # 清点阶段已提取到的上游引用必须**存下来**：登记时据此判断派生材料
                # 能否追溯来源，解析不到就留待裁定（V02）。丢掉它会让「不知来源的
                # 转述」被当成普通材料直接入库。
                upstream_references=item.upstream_references,
            )
        )
    return records


def _snapshot_from_record(record: AggregateEntryRecord) -> EntrySnapshot:
    """把已存的条目记录还原成条目快照，供版本间比对。

    ``body_fingerprint`` 如实回填：判定「只改标题」与「正文被纠正」全靠它，用
    ``entry_key`` 顶替会让两类改动看起来一样。
    """
    return EntrySnapshot(
        entry_key=record.entry_key,
        title=record.title,
        content_fingerprint=record.entry_key,
        body_fingerprint=record.body_fingerprint,
        char_offset=record.char_offset,
        byte_size=record.byte_size,
        basis=record.basis,
    )


def _upstream_scope(reference: str) -> str:
    """把上游引用规范化为可比较的身份值。

    上游引用是材料里写下的**路径或标识**，可能带不同分隔符或大小写；用与来源定位
    同一套规范化避免「同一个上游因写法不同而认不出来」。
    """
    normalized = reference.strip().replace("\\", "/").rstrip("/")
    return normalized.casefold()
