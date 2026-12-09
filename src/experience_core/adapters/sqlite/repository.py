"""仓库层的数据记录与读写。

记录是具名 dataclass（docs/CODING_STANDARDS.md 第 2 节：跨层记录用具名结构，
不传任意字典）。写入函数的参数是「已校验输入」：取值范围由数据库 ``CHECK``
与领域枚举共同拒绝，不做静默修正。

本模块只提供数据访问原语：判定规则（权限、幂等、版本竞争、原子提交）集中在
``application.writes.WriteCoordinator``。因此这里不实现「同键是否冲突」之类的
业务判断，只如实读写记录并把底层错误转成稳定分类。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from experience_core.adapters.sqlite.rowvalues import (
    optional_int,
    optional_str,
    require_bool,
    require_int,
    require_str,
    row_value,
)
from experience_core.domain.entries import EntryBasis, ScreeningDecision
from experience_core.domain.identity import MarkerOrigin
from experience_core.domain.imports import (
    DerivationKind,
    IdentityKind,
    ImportBatchState,
    ReadFailure,
    ScanOutcome,
    SourceFormat,
)
from experience_core.domain.storage import (
    AssertionBasis,
    AssetKind,
    BranchState,
    PublishedState,
    Sensitivity,
    StatementType,
    SubjectKind,
    VerificationState,
)
from experience_core.errors import AuditFailedError, InvalidInputError, StorageFailedError


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """源材料记录。"""

    source_id: str
    source_version: int
    content_fingerprint: str
    display_name: str
    origin_uri: str | None
    sensitivity: Sensitivity
    imported_at: str
    occurred_at: str | None
    occurred_at_known: bool
    # 记录级结构版本；与内容修订（source_version）独立（Handoff §7）。
    schema_version: int = 1
    # 派生来源链：本记录是派生内容时指向其上游来源，避免把转述当独立证据。
    derived_from_source_id: str | None = None
    derived_from_source_version: int | None = None
    # 材料提及该事件的已知时点；不以发生或入库时间补齐未知。
    mentioned_at: str | None = None


@dataclass(frozen=True, slots=True)
class SourceTextRecord:
    """原文定位记录：只引用可定位版本，不把原文字节存进数据库。"""

    source_id: str
    source_version: int
    locator: str
    byte_size: int
    encoding: str
    stored_at: str


@dataclass(frozen=True, slots=True)
class SourceLinkRecord:
    """一条修订对某个来源版本的引用（多来源关联表的一行）。"""

    source_id: str
    source_version: int


@dataclass(frozen=True, slots=True)
class SourceUpstreamRecord:
    """一份派生材料声明的**多个**上游版本之一（v17）。

    与 ``SourceRecord.derived_from_*`` 的单链不同，本记录属于一张纯关系表：
    汇编材料用了多条记录时逐个登记，既不必任选一个父项代表全部，也不为每条关联
    复制正文。``note`` 记录逐项核对结论或未解析原因。
    """

    source_id: str
    source_version: int
    parent_source_id: str
    parent_source_version: int
    note: str | None
    recorded_at: str


@dataclass(frozen=True, slots=True)
class AssetRevisionRecord:
    """资产修订快照。"""

    asset_id: str
    revision: int
    statement: str
    scope: str | None
    published_state: PublishedState
    verification_state: VerificationState
    source_id: str
    source_version: int
    base_revision: int | None
    is_current: bool
    created_at: str
    # 记录级结构版本；与内容修订 revision 独立。
    schema_version: int = 1
    statement_type: StatementType = StatementType.FACT
    # 谁在说这句话（v13）。默认 UNKNOWN：本字段引入之前写入的记录确实没有主张方，
    # 补一个具体取值就是伪造当时没有的信息（docs/PYTHON_STYLE.md 第 3 节）。
    assertion_basis: AssertionBasis = AssertionBasis.UNKNOWN
    # 验证覆盖的范围／环境（v13）；未知时为 None，不写成空串冒充「已验证但范围为空」。
    verification_scope: str | None = None
    # 差异所基于的正式修订，与 base_revision（最新候选竞争基础）分别保存。
    formal_base_revision: int | None = None


@dataclass(frozen=True, slots=True)
class AuditEventRecord:
    """审计事件。"""

    event_id: str
    occurred_at: str
    action: str
    subject_kind: SubjectKind
    subject_id: str
    subject_version: int | None
    detail: str | None
    # 单调序号：决定历史读取顺序（迁移 v3）。0 表示尚未由仓库分配。
    sequence: int = 0


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """幂等记录：键为（主体、操作、范围）。"""

    subject_id: str
    action: str
    scope: str
    request_fingerprint: str
    result_reference: str
    recorded_at: str


@dataclass(frozen=True, slots=True)
class HistoryCursor:
    """历史分页的继续标记：上一页最后一条的单调序号。"""

    sequence: int


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """一页历史事件；``next_cursor`` 为 ``None`` 表示已到末页。"""

    events: tuple[AuditEventRecord, ...]
    next_cursor: HistoryCursor | None


def _row_value(row: sqlite3.Row, column: str) -> object:
    """按列名取值；列缺失说明 schema 与代码不一致，直接报错。

    实现已移到 ``adapters.sqlite.rowvalues``，使共享知识仓储复用同一套收窄规则；
    此处保留原名转出，调用点不变。
    """
    return row_value(row, column)


def _require_str(row: sqlite3.Row, column: str) -> str:
    return require_str(row, column)


def _optional_str(row: sqlite3.Row, column: str) -> str | None:
    return optional_str(row, column)


def _require_int(row: sqlite3.Row, column: str) -> int:
    return require_int(row, column)


def _optional_int(row: sqlite3.Row, column: str) -> int | None:
    return optional_int(row, column)


def _require_bool(row: sqlite3.Row, column: str) -> bool:
    return require_bool(row, column)


class SourceRepository:
    """源材料与原文定位的读写。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add_source(self, record: SourceRecord) -> None:
        """插入一个源版本。

        同一 ``(source_id, source_version)`` 重复插入会触发主键冲突并抛错；
        这是「同源同版本重复导入」需要复用而非重复写入的底座（完整复用在 S1-01.3）。
        """
        columns = (
            "source_id, source_version, content_fingerprint, display_name, origin_uri, "
            "sensitivity, imported_at, occurred_at, occurred_at_known, schema_version, "
            "derived_from_source_id, derived_from_source_version"
        )
        values: tuple[object, ...] = (
            record.source_id,
            record.source_version,
            record.content_fingerprint,
            record.display_name,
            record.origin_uri,
            record.sensitivity.value,
            record.imported_at,
            record.occurred_at,
            1 if record.occurred_at_known else 0,
            record.schema_version,
            record.derived_from_source_id,
            record.derived_from_source_version,
        )
        # 未提供新字段时沿用旧列；真旧库夹具和旧登记重试不需要补造提及时间。
        if record.mentioned_at is not None:
            columns += ", mentioned_at"
            values += (record.mentioned_at,)
        placeholders = ", ".join("?" for _value in values)
        try:
            self._connection.execute(
                f"INSERT INTO source ({columns}) VALUES ({placeholders})", values
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"source already exists: {record.source_id} v{record.source_version}"
            ) from exc

    def add_source_text(self, record: SourceTextRecord) -> None:
        """登记原文定位；缺源或重复登记都明确报错。"""
        try:
            self._connection.execute(
                "INSERT INTO source_text (source_id, source_version, locator, byte_size, "
                "encoding, stored_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.source_id,
                    record.source_version,
                    record.locator,
                    record.byte_size,
                    record.encoding,
                    record.stored_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"source text already registered for {record.source_id} v{record.source_version}"
            ) from exc

    def get_source(self, source_id: str, source_version: int) -> SourceRecord:
        row = self._connection.execute(
            "SELECT * FROM source WHERE source_id = ? AND source_version = ?",
            (source_id, source_version),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"source not found: {source_id} v{source_version}")
        return _source_from_row(row)

    def get_source_text(self, source_id: str, source_version: int) -> SourceTextRecord:
        row = self._connection.execute(
            "SELECT * FROM source_text WHERE source_id = ? AND source_version = ?",
            (source_id, source_version),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"source text not found: {source_id} v{source_version}")
        return SourceTextRecord(
            source_id=_require_str(row, "source_id"),
            source_version=_require_int(row, "source_version"),
            locator=_require_str(row, "locator"),
            byte_size=_require_int(row, "byte_size"),
            encoding=_require_str(row, "encoding"),
            stored_at=_require_str(row, "stored_at"),
        )

    def count_sources(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM source").fetchone()[0])

    def latest_source_version(self, source_id: str) -> int | None:
        """返回某源当前的最大版本号；该源不存在时返回 ``None``。

        不假设版本号连续：取最大值加一是唯一安全的推进方式，若中间版本因回滚
        缺失也能继续追加。
        """
        row = self._connection.execute(
            "SELECT max(source_version) FROM source WHERE source_id = ?", (source_id,)
        ).fetchone()
        if row is None:
            return None
        value: object = row[0]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise StorageFailedError("max(source_version) did not return an integer")
        return value

    def find_by_fingerprint(self, content_fingerprint: str) -> tuple[SourceRecord, ...]:
        """按内容指纹查找源版本。

        指纹只用于识别「内容相同」，不据此认定是同一段经历
        （Human_AI_Shared_Core_Codex_Handoff_v0.3.md §3）。
        """
        rows = self._connection.execute(
            "SELECT * FROM source WHERE content_fingerprint = ? ORDER BY source_id, source_version",
            (content_fingerprint,),
        ).fetchall()
        return tuple(_source_from_row(row) for row in rows)

    # ---- 多上游派生关系（v17） -------------------------------------------

    def save_upstream_links(
        self, *, source_id: str, source_version: int, links: tuple[SourceUpstreamRecord, ...]
    ) -> None:
        """登记一份派生材料的多个已声明上游。

        只写关系行，不复制任何正文：汇编材料仍只有一份正文，多个支持输入由本表表达。
        """
        if not links:
            return
        self._connection.executemany(
            "INSERT INTO source_upstream "
            "(source_id,source_version,parent_source_id,parent_source_version,note,recorded_at) "
            "VALUES (?,?,?,?,?,?)",
            [
                (
                    source_id,
                    source_version,
                    link.parent_source_id,
                    link.parent_source_version,
                    link.note,
                    link.recorded_at,
                )
                for link in links
            ],
        )

    def list_upstream_links(
        self, *, source_id: str, source_version: int, include_unresolved: bool = False
    ) -> tuple[SourceUpstreamRecord, ...]:
        """按稳定顺序读取已建立的上游。写侧查重时另查历史未解析行。"""
        rows = self._connection.execute(
            "SELECT * FROM source_upstream WHERE source_id=? AND source_version=? "
            "AND (? OR NOT is_unresolved_upstream_note(note)) "
            "ORDER BY parent_source_id, parent_source_version",
            (source_id, source_version, include_unresolved),
        ).fetchall()
        return tuple(_upstream_from_row(row) for row in rows)

    def list_downstream_links(
        self, *, parent_source_id: str, parent_source_version: int
    ) -> tuple[SourceUpstreamRecord, ...]:
        """反向查询：哪些材料把该版本登记为上游。

        上游更正或撤回时用它发现受影响的派生内容，不必遍历全库正文。
        """
        rows = self._connection.execute(
            "SELECT * FROM source_upstream WHERE parent_source_id=? AND parent_source_version=? "
            "AND NOT is_unresolved_upstream_note(note) "
            "ORDER BY source_id, source_version",
            (parent_source_id, parent_source_version),
        ).fetchall()
        return tuple(_upstream_from_row(row) for row in rows)


def _upstream_from_row(row: sqlite3.Row) -> SourceUpstreamRecord:
    return SourceUpstreamRecord(
        source_id=_require_str(row, "source_id"),
        source_version=_require_int(row, "source_version"),
        parent_source_id=_require_str(row, "parent_source_id"),
        parent_source_version=_require_int(row, "parent_source_version"),
        note=_optional_str(row, "note"),
        recorded_at=_require_str(row, "recorded_at"),
    )


def _source_from_row(row: sqlite3.Row) -> SourceRecord:
    return SourceRecord(
        source_id=_require_str(row, "source_id"),
        source_version=_require_int(row, "source_version"),
        content_fingerprint=_require_str(row, "content_fingerprint"),
        display_name=_require_str(row, "display_name"),
        origin_uri=_optional_str(row, "origin_uri"),
        sensitivity=Sensitivity(_require_str(row, "sensitivity")),
        imported_at=_require_str(row, "imported_at"),
        occurred_at=_optional_str(row, "occurred_at"),
        occurred_at_known=_require_bool(row, "occurred_at_known"),
        schema_version=_require_int(row, "schema_version"),
        derived_from_source_id=_optional_str(row, "derived_from_source_id"),
        derived_from_source_version=_optional_int(row, "derived_from_source_version"),
        mentioned_at=_optional_str(row, "mentioned_at") if "mentioned_at" in row.keys() else None,
    )


class AssetRepository:
    """资产、修订与分支的读写。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add_asset(self, asset_id: str, *, kind: AssetKind, created_at: str) -> None:
        try:
            self._connection.execute(
                "INSERT INTO asset (asset_id, kind, created_at) VALUES (?, ?, ?)",
                (asset_id, kind.value, created_at),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(f"asset already exists: {asset_id}") from exc

    def add_revision(self, record: AssetRevisionRecord) -> None:
        """插入一个修订快照。

        若该修订被标记为 current，同一事务内先把该资产既有的 current 清空，
        保持「每个资产最多一个 current 修订」这一不变量。
        """
        if record.is_current:
            self._connection.execute(
                "UPDATE asset_revision SET is_current = 0 WHERE asset_id = ? AND is_current = 1",
                (record.asset_id,),
            )
        try:
            self._connection.execute(
                "INSERT INTO asset_revision (asset_id, revision, statement, scope, "
                "published_state, verification_state, source_id, source_version, "
                "base_revision, is_current, created_at, schema_version, statement_type, "
                "assertion_basis, verification_scope, formal_base_revision) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.asset_id,
                    record.revision,
                    record.statement,
                    record.scope,
                    record.published_state.value,
                    record.verification_state.value,
                    record.source_id,
                    record.source_version,
                    record.base_revision,
                    1 if record.is_current else 0,
                    record.created_at,
                    record.schema_version,
                    record.statement_type.value,
                    record.assertion_basis.value,
                    record.verification_scope,
                    record.formal_base_revision,
                ),
            )
            # 多来源引用：每次写入都把主来源登记进关联表，保持两种表达一致。
            self._connection.execute(
                "INSERT OR IGNORE INTO asset_revision_source "
                "(asset_id, revision, source_id, source_version) VALUES (?, ?, ?, ?)",
                (
                    record.asset_id,
                    record.revision,
                    record.source_id,
                    record.source_version,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot add revision {record.asset_id} r{record.revision}: {exc}"
            ) from exc

    def get_revision(self, asset_id: str, revision: int) -> AssetRevisionRecord:
        row = self._connection.execute(
            "SELECT * FROM asset_revision WHERE asset_id = ? AND revision = ?",
            (asset_id, revision),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"revision not found: {asset_id} r{revision}")
        return _revision_from_row(row)

    def get_current_revision(self, asset_id: str) -> AssetRevisionRecord:
        row = self._connection.execute(
            "SELECT * FROM asset_revision WHERE asset_id = ? AND is_current = 1",
            (asset_id,),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"asset has no current revision: {asset_id}")
        return _revision_from_row(row)

    def latest_revision(self, asset_id: str) -> int | None:
        """返回该资产当前的最大修订号；资产不存在时返回 ``None``。

        用最大值而不是计数：修订号必须只增，若历史中有缺口，计数会算出一个
        已被占用的号码而触发主键冲突。取最大值加一始终安全。
        """
        row = self._connection.execute(
            "SELECT max(revision) FROM asset_revision WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        if row is None:
            return None
        value: object = row[0]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise StorageFailedError("max(revision) did not return an integer")
        return value

    def find_current_published_revision(self, asset_id: str) -> AssetRevisionRecord | None:
        """返回正式当前快照；尚无正式版本时返回 None。"""
        row = self._connection.execute(
            "SELECT * FROM asset_revision WHERE asset_id = ? "
            "AND is_current = 1 AND published_state = 'published'",
            (asset_id,),
        ).fetchone()
        return None if row is None else _revision_from_row(row)

    def find_formal_snapshot(self, asset_id: str) -> tuple[AssetRevisionRecord, int] | None:
        """用一次 SELECT 取得正式快照和最新竞争修订，避免两次读之间的竞争。"""
        row = self._connection.execute(
            "SELECT r.*, (SELECT MAX(x.revision) FROM asset_revision x "
            "WHERE x.asset_id = r.asset_id) AS latest_revision "
            "FROM asset_revision r WHERE r.asset_id = ? "
            "AND r.is_current = 1 AND r.published_state = 'published'",
            (asset_id,),
        ).fetchone()
        return (
            None if row is None else (_revision_from_row(row), _require_int(row, "latest_revision"))
        )

    def list_revision_sources(self, asset_id: str, revision: int) -> tuple[SourceLinkRecord, ...]:
        """列出某修订引用的全部来源版本（按来源与版本排序，顺序稳定）。

        ``asset_revision.source_id``／``source_version`` 只记录**主来源**一条；这条知识
        若由多份材料共同支持，其余引用只存在于关联表里。因此统计「一条修订被哪些材料
        支持」必须查关联表，只看主来源会漏掉其余证据（验收 V02：不能虚增、也不能漏计）。
        """
        rows = self._connection.execute(
            "SELECT source_id, source_version FROM asset_revision_source "
            "WHERE asset_id = ? AND revision = ? ORDER BY source_id, source_version",
            (asset_id, revision),
        ).fetchall()
        return tuple(
            SourceLinkRecord(
                source_id=_require_str(row, "source_id"),
                source_version=_require_int(row, "source_version"),
            )
            for row in rows
        )

    def add_branch(
        self,
        branch_id: str,
        *,
        asset_id: str,
        base_revision: int,
        state: BranchState,
        reason: str | None,
        created_at: str,
    ) -> None:
        try:
            self._connection.execute(
                "INSERT INTO branch (branch_id, asset_id, base_revision, state, reason, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (branch_id, asset_id, base_revision, state.value, reason, created_at),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(f"cannot add branch {branch_id}: {exc}") from exc

    def get_branch(self, branch_id: str) -> tuple[str, int, str, str | None]:
        """返回 ``(asset_id, base_revision, state, reason)``。"""
        row = self._connection.execute(
            "SELECT asset_id, base_revision, state, reason FROM branch WHERE branch_id = ?",
            (branch_id,),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"branch not found: {branch_id}")
        return (
            _require_str(row, "asset_id"),
            _require_int(row, "base_revision"),
            _require_str(row, "state"),
            _optional_str(row, "reason"),
        )

    def get_branch_proposal(self, branch_id: str) -> tuple[str | None, str | None]:
        """返回分支的拟议内容 ``(proposed_statement, proposed_statement_type)``。

        分支需要能表达它提出的是什么；未填写时为 ``(None, None)``，
        不伪造一个空陈述。
        """
        row = self._connection.execute(
            "SELECT proposed_statement, proposed_statement_type FROM branch WHERE branch_id = ?",
            (branch_id,),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"branch not found: {branch_id}")
        statement_type = _optional_str(row, "proposed_statement_type")
        if statement_type is not None:
            # 取值由数据库 CHECK 约束；这里再收窄一次，使非法值不会静默通过。
            StatementType(statement_type)
        return (_optional_str(row, "proposed_statement"), statement_type)

    def count_branches(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM branch").fetchone()[0])


def _revision_from_row(row: sqlite3.Row) -> AssetRevisionRecord:
    return AssetRevisionRecord(
        asset_id=_require_str(row, "asset_id"),
        revision=_require_int(row, "revision"),
        statement=_require_str(row, "statement"),
        scope=_optional_str(row, "scope"),
        published_state=PublishedState(_require_str(row, "published_state")),
        verification_state=VerificationState(_require_str(row, "verification_state")),
        source_id=_require_str(row, "source_id"),
        source_version=_require_int(row, "source_version"),
        base_revision=_optional_int(row, "base_revision"),
        is_current=_require_bool(row, "is_current"),
        created_at=_require_str(row, "created_at"),
        schema_version=_require_int(row, "schema_version"),
        statement_type=StatementType(_require_str(row, "statement_type")),
        assertion_basis=AssertionBasis(_require_str(row, "assertion_basis")),
        verification_scope=_optional_str(row, "verification_scope"),
        formal_base_revision=_optional_int(row, "formal_base_revision"),
    )


class AuditRepository:
    """审计事件与幂等记录的读写。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add_event(self, record: AuditEventRecord) -> None:
        """写入审计事件，并分配单调序号。

        序号在同一事务内取「当前最大值 + 1」，因此历史顺序等于真实的提交顺序；
        仅靠时间戳无法区分同一时刻的多条事件（迁移 v3 的由来）。
        """
        try:
            row = self._connection.execute(
                "SELECT coalesce(max(sequence), 0) FROM audit_event"
            ).fetchone()
            sequence = int(row[0]) + 1
            self._connection.execute(
                "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                "subject_id, subject_version, detail, sequence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.event_id,
                    record.occurred_at,
                    record.action,
                    record.subject_kind.value,
                    record.subject_id,
                    record.subject_version,
                    record.detail,
                    sequence,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise AuditFailedError(f"cannot record audit event {record.event_id}: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            # 底层存储故障同样按审计失败上报：调用方必须回滚而不是继续。
            raise AuditFailedError(f"audit event could not be persisted: {exc}") from exc

    def read_history_page(
        self,
        *,
        subject_kind: SubjectKind,
        subject_id: str,
        limit: int,
        after: HistoryCursor | None = None,
    ) -> HistoryPage:
        """按单调序号（即写入顺序）读取一页历史。

        使用键集分页而不是 OFFSET：``sequence`` 是确定且唯一的顺序，并发追加事件
        时不会像 OFFSET 那样漏读或重复。多取一行来判断是否还有后续，只有确实存在
        下一行时才返回 ``next_cursor``，因此恰好读满最后一页时不会产生空页
        （docs/EXTENSION_CONTRACTS.md 第 2 节）。
        """
        if limit <= 0:
            raise InvalidInputError("limit must be positive")
        if after is None:
            rows = self._connection.execute(
                "SELECT * FROM audit_event WHERE subject_kind = ? AND subject_id = ? "
                "ORDER BY sequence LIMIT ?",
                (subject_kind.value, subject_id, limit + 1),
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM audit_event WHERE subject_kind = ? AND subject_id = ? "
                "AND sequence > ? ORDER BY sequence LIMIT ?",
                (subject_kind.value, subject_id, after.sequence, limit + 1),
            ).fetchall()

        has_more = len(rows) > limit
        events = tuple(_event_from_row(row) for row in rows[:limit])
        next_cursor = HistoryCursor(sequence=events[-1].sequence) if has_more and events else None
        return HistoryPage(events=events, next_cursor=next_cursor)

    def read_subject_history_page(
        self,
        *,
        subject_kinds: tuple[SubjectKind, ...],
        subject_id: str,
        limit: int,
        after: HistoryCursor | None = None,
    ) -> HistoryPage:
        """按主体读一页历史，跨多个 ``subject_kind``。

        同一个业务对象的事件可能落在不同的主体类型下：知识条目的修订事件记为
        ``REVISION``，而停用／恢复这类「改状态但不新增修订」的事件记为 ``ASSET``，
        两者的 ``subject_id`` 都是同一个 ``asset_id``。若只查 ``REVISION``，停用事件
        就会在历史里凭空消失——「管了但查不到」比没有审计更糟，因为它看起来是
        「从没管过」。因此按主体读取时必须允许列出多个类型。

        分页语义与 ``read_history_page`` 完全一致（键集分页、多取一行探测后续）。
        """
        if limit <= 0:
            raise InvalidInputError("limit must be positive")
        if not subject_kinds:
            raise InvalidInputError("at least one subject kind is required")
        placeholders = ", ".join("?" for _ in subject_kinds)
        args: list[object] = [kind.value for kind in subject_kinds]
        sql = f"SELECT * FROM audit_event WHERE subject_kind IN ({placeholders}) AND subject_id = ?"
        args.append(subject_id)
        if after is not None:
            sql += " AND sequence > ?"
            args.append(after.sequence)
        sql += " ORDER BY sequence LIMIT ?"
        args.append(limit + 1)

        rows = self._connection.execute(sql, tuple(args)).fetchall()
        has_more = len(rows) > limit
        events = tuple(_event_from_row(row) for row in rows[:limit])
        next_cursor = HistoryCursor(sequence=events[-1].sequence) if has_more and events else None
        return HistoryPage(events=events, next_cursor=next_cursor)

    def count_events(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM audit_event").fetchone()[0])

    def add_idempotency_record(self, record: IdempotencyRecord) -> None:
        try:
            self._connection.execute(
                "INSERT INTO idempotency_record (subject_id, action, scope, "
                "request_fingerprint, result_reference, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.subject_id,
                    record.action,
                    record.scope,
                    record.request_fingerprint,
                    record.result_reference,
                    record.recorded_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"idempotency record already exists for "
                f"{record.subject_id}/{record.action}/{record.scope}"
            ) from exc

    def get_idempotency_record(
        self, *, subject_id: str, action: str, scope: str
    ) -> IdempotencyRecord | None:
        row = self._connection.execute(
            "SELECT * FROM idempotency_record WHERE subject_id = ? AND action = ? AND scope = ?",
            (subject_id, action, scope),
        ).fetchone()
        if row is None:
            return None
        return IdempotencyRecord(
            subject_id=_require_str(row, "subject_id"),
            action=_require_str(row, "action"),
            scope=_require_str(row, "scope"),
            request_fingerprint=_require_str(row, "request_fingerprint"),
            result_reference=_require_str(row, "result_reference"),
            recorded_at=_require_str(row, "recorded_at"),
        )

    def count_idempotency_records(self) -> int:
        return int(
            self._connection.execute("SELECT count(*) FROM idempotency_record").fetchone()[0]
        )


@dataclass(frozen=True, slots=True)
class ImportBatchRecord:
    """一个导入批次的持久化状态。

    ``scanned_total`` 是清点时的条目总数，各分类之和必须等于它——这是对账的依据。
    """

    batch_id: str
    started_at: str
    selection_roots: tuple[str, ...]
    state: ImportBatchState
    subject_id: str
    scanned_total: int
    note: str | None = None


@dataclass(frozen=True, slots=True)
class ImportItemRecord:
    """批次中的一项：清点结果 + 稳定写请求 + 完成状态。

    ``idempotency_key`` 与 ``payload_fingerprint`` 合起来就是**稳定写请求**：中断后
    据此按原键与相同载荷重放，取得已有结果并补记完成，不生成新键。

    ``upstream_references`` 保留清点时提取到的上游引用：派生材料据此判定归属，
    引用解析不到时应留待裁定，而不是当成普通材料直接导入
    （验收 V02：不虚增独立证据）。
    """

    batch_id: str
    item_index: int
    locator: str
    display_name: str
    source_format: SourceFormat
    derivation: DerivationKind
    snapshot_fingerprint: str
    byte_size: int
    outcome: ScanOutcome
    failure: ReadFailure | None = None
    review_reason: str | None = None
    idempotency_key: str | None = None
    payload_fingerprint: str | None = None
    registered_source_id: str | None = None
    registered_source_version: int | None = None
    detail: str | None = None
    upstream_references: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AggregateEntryRecord:
    """聚合文件中一个条目的映射结果。

    ``entry_key`` 是条目身份键（不随重排变化），``char_offset`` 是它在**该源版本**中
    的位置。两者分开保存，才能做到「文件快照变了但条目身份不变」。

    ``body_fingerprint`` **没有默认值**：它是版本间配对的唯一依据，给它默认值只会让
    漏传静默退化成空串（曾经如此：字段写进去了、值却是空的，修订关联永远为空而
    不报任何错）。要求必填，漏传就在构造处直接失败。
    """

    source_id: str
    source_version: int
    entry_key: str
    title: str
    char_offset: int
    byte_size: int
    basis: EntryBasis
    recorded_at: str
    # 去掉标题行后的正文指纹：判定「只改标题」与「正文被纠正」的依据。
    body_fingerprint: str
    review_reason: str | None = None
    # 正文被改写时指向上一版对应条目的身份键，使「旧条目 -> 新条目」可追溯。
    supersedes_key: str | None = None


@dataclass(frozen=True, slots=True)
class RestrictedSourceRecord:
    """受限原文的受控暂存记录。

    正文按内容寻址单独保存（``locator_stored``），因此原输入被修改或移走后仍能取回
    **当时**的内容。它独立于普通来源表，普通清单路径看不到它。
    """

    restricted_id: str
    locator: str
    display_name: str
    content_fingerprint: str
    locator_stored: str
    byte_size: int
    reasons: tuple[str, ...]
    detected_at: str
    batch_id: str | None = None
    released: bool = False
    # 人工设限已导入材料时指向该来源版本。
    source_id: str | None = None
    source_version: int | None = None


@dataclass(frozen=True, slots=True)
class ScreeningDecisionRecord:
    """人工筛查决定；设限与解除都留痕，且记录依据。"""

    decision_id: str
    restricted_id: str
    decision: ScreeningDecision
    reason: str
    decided_at: str
    subject_id: str


@dataclass(frozen=True, slots=True)
class SourceIdentityRecord:
    """可核对的来源身份映射条目。"""

    identity_kind: IdentityKind
    identity_value: str
    source_id: str
    source_version: int
    recorded_at: str


@dataclass(frozen=True, slots=True)
class MustKeepRecord:
    """必须保留项：关联到确切源版本与原文位置。"""

    source_id: str
    source_version: int
    marker: str
    excerpt: str
    char_offset: int
    origin: MarkerOrigin
    recorded_at: str


class ImportRepository:
    """导入批次、来源身份与必须保留项的读写。

    与 ``SourceRepository`` 一样只提供原语：对账与续跑决策在应用层。
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    # ---- 批次 ----

    def add_batch(self, record: ImportBatchRecord) -> None:
        try:
            self._connection.execute(
                "INSERT INTO import_batch (batch_id, started_at, selection_roots, state, "
                "subject_id, scanned_total, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.batch_id,
                    record.started_at,
                    # 多根用 JSON 存储：顺序有意义，且不引入分隔符歧义。
                    json.dumps(list(record.selection_roots), ensure_ascii=False),
                    record.state.value,
                    record.subject_id,
                    record.scanned_total,
                    record.note,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(f"cannot record import batch {record.batch_id}: {exc}") from exc

    def get_batch(self, batch_id: str) -> ImportBatchRecord:
        row = self._connection.execute(
            "SELECT * FROM import_batch WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"import batch not found: {batch_id}")
        return _batch_from_row(row)

    def find_batch(self, batch_id: str) -> ImportBatchRecord | None:
        row = self._connection.execute(
            "SELECT * FROM import_batch WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        return None if row is None else _batch_from_row(row)

    def set_batch_state(self, batch_id: str, state: ImportBatchState) -> None:
        cursor = self._connection.execute(
            "UPDATE import_batch SET state = ? WHERE batch_id = ?", (state.value, batch_id)
        )
        if cursor.rowcount == 0:
            raise InvalidInputError(f"import batch not found: {batch_id}")

    def count_batches(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM import_batch").fetchone()[0])

    # ---- 批次项 ----

    def add_item(self, record: ImportItemRecord) -> None:
        try:
            self._connection.execute(
                "INSERT INTO import_batch_item (batch_id, item_index, locator, display_name, "
                "source_format, derivation, snapshot_fingerprint, byte_size, outcome, failure, "
                "review_reason, idempotency_key, payload_fingerprint, registered_source_id, "
                "registered_source_version, detail, upstream_references) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.batch_id,
                    record.item_index,
                    record.locator,
                    record.display_name,
                    record.source_format.value,
                    record.derivation.value,
                    record.snapshot_fingerprint,
                    record.byte_size,
                    record.outcome.value,
                    None if record.failure is None else record.failure.value,
                    record.review_reason,
                    record.idempotency_key,
                    record.payload_fingerprint,
                    record.registered_source_id,
                    record.registered_source_version,
                    record.detail,
                    # 上游引用按 JSON 数组存；顺序无意义，且避免分隔符歧义。
                    json.dumps(list(record.upstream_references), ensure_ascii=False),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot record import item {record.item_index}: {exc}"
            ) from exc

    def list_items(self, batch_id: str) -> tuple[ImportItemRecord, ...]:
        rows = self._connection.execute(
            "SELECT * FROM import_batch_item WHERE batch_id = ? ORDER BY item_index",
            (batch_id,),
        ).fetchall()
        return tuple(_item_from_row(row) for row in rows)

    def set_item_outcome(
        self,
        *,
        batch_id: str,
        item_index: int,
        outcome: ScanOutcome,
        detail: str | None = None,
        failure: ReadFailure | None = None,
        review_reason: str | None = None,
        source_id: str | None = None,
        source_version: int | None = None,
    ) -> None:
        """更新清单项的完成状态。

        ``source_id``／``source_version`` 只在真正登记了来源时给出：受限、失败与
        待裁定项没有对应来源，强行填入占位值会让「这项指向哪个源版本」变成假信息。
        """
        cursor = self._connection.execute(
            "UPDATE import_batch_item SET outcome = ?, detail = ?, failure = ?, "
            "review_reason = ?, registered_source_id = ?, registered_source_version = ? "
            "WHERE batch_id = ? AND item_index = ?",
            (
                outcome.value,
                detail,
                None if failure is None else failure.value,
                # 待裁定项的原因写进 review_reason，而不是只塞在 detail 里：
                # 原因是有结构的字段，调用方据它决定后续动作，不该埋在自由文本中。
                review_reason if outcome is ScanOutcome.NEEDS_REVIEW else None,
                source_id,
                source_version,
                batch_id,
                item_index,
            ),
        )
        if cursor.rowcount == 0:
            raise InvalidInputError(f"import item not found: {batch_id}#{item_index}")

    def count_items(self, batch_id: str) -> int:
        return int(
            self._connection.execute(
                "SELECT count(*) FROM import_batch_item WHERE batch_id = ?", (batch_id,)
            ).fetchone()[0]
        )

    # ---- 来源身份 ----

    def add_identity(self, record: SourceIdentityRecord) -> None:
        """记录一条来源身份映射。

        用 ``INSERT OR IGNORE`` 而不是报冲突：续跑会把**同一项**再登记一次，此时
        身份映射已经存在且内容相同，重复写入不是错误。真正的冲突（同一身份指向
        不同来源版本）由下面的显式检查发现并报错，不会被忽略掉。
        """
        existing = self.find_identity(record.identity_kind, record.identity_value)
        if existing is not None:
            if (
                existing.source_id != record.source_id
                or existing.source_version != record.source_version
            ):
                raise InvalidInputError(
                    "source identity already points at a different source version: "
                    f"{record.identity_value}"
                )
            return
        try:
            self._connection.execute(
                "INSERT INTO source_identity (identity_kind, identity_value, source_id, "
                "source_version, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (
                    record.identity_kind.value,
                    record.identity_value,
                    record.source_id,
                    record.source_version,
                    record.recorded_at,
                ),
            )
        except sqlite3.IntegrityError as exc:  # pragma: no cover - 并发插入同名身份
            raise InvalidInputError(
                f"source identity already recorded: {record.identity_value}"
            ) from exc

    def find_identity(self, kind: IdentityKind, value: str) -> SourceIdentityRecord | None:
        row = self._connection.execute(
            "SELECT * FROM source_identity WHERE identity_kind = ? AND identity_value = ?",
            (kind.value, value),
        ).fetchone()
        if row is None:
            return None
        return SourceIdentityRecord(
            identity_kind=IdentityKind(_require_str(row, "identity_kind")),
            identity_value=_require_str(row, "identity_value"),
            source_id=_require_str(row, "source_id"),
            source_version=_require_int(row, "source_version"),
            recorded_at=_require_str(row, "recorded_at"),
        )

    def count_identities(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM source_identity").fetchone()[0])

    # ---- 必须保留项 ----

    def add_must_keep(self, record: MustKeepRecord) -> None:
        """记录一条必须保留项。

        与身份映射同理：续跑会重复记录同一项，主键相同即视为已记录而不是错误。
        """
        try:
            self._connection.execute(
                "INSERT OR IGNORE INTO must_keep_item (source_id, source_version, marker, "
                "excerpt, char_offset, origin, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.source_id,
                    record.source_version,
                    record.marker,
                    record.excerpt,
                    record.char_offset,
                    record.origin.value,
                    record.recorded_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(f"cannot record must-keep item: {exc}") from exc

    def list_must_keep(self, source_id: str, source_version: int) -> tuple[MustKeepRecord, ...]:
        rows = self._connection.execute(
            "SELECT * FROM must_keep_item WHERE source_id = ? AND source_version = ? "
            "ORDER BY char_offset",
            (source_id, source_version),
        ).fetchall()
        return tuple(
            MustKeepRecord(
                source_id=_require_str(row, "source_id"),
                source_version=_require_int(row, "source_version"),
                marker=_require_str(row, "marker"),
                excerpt=_require_str(row, "excerpt"),
                char_offset=_require_int(row, "char_offset"),
                origin=MarkerOrigin(_require_str(row, "origin")),
                recorded_at=_require_str(row, "recorded_at"),
            )
            for row in rows
        )

    def count_must_keep(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM must_keep_item").fetchone()[0])

    # ---- 上游解析 ----

    def exists_source_with_origin(self, normalized_origin: str) -> bool:
        """是否已有登记的来源来自这个（已规范化的）定位。

        用于**上游解析**：派生材料写下的上游引用是路径或标识，「能否追溯」就是看有没有
        对应定位的来源。比对任一版本即可——同一上游可能已有多版，存在任一个都说明这个
        引用对得上，不该因为不是最新版就判为无法追溯。
        """
        row = self._connection.execute(
            "SELECT 1 FROM source WHERE origin_uri IS NOT NULL AND "
            "lower(replace(replace(rtrim(origin_uri, '/'), '\\', '/'), '\\', '/')) = ? LIMIT 1",
            (normalized_origin,),
        ).fetchone()
        return row is not None

    # ---- 聚合条目映射 ----

    def add_aggregate_entry(self, record: AggregateEntryRecord) -> None:
        """记录一个条目的映射结果。

        主键是 ``(source_id, source_version, char_offset)``：同一身份键在文件里出现
        多次时**每处各占一行**。早先用 ``entry_key`` 作主键，两处相同条目会被
        ``INSERT OR REPLACE`` 压成一行、只留最后一处位置，另一处再也回不到原文。

        重复依然要能被发现：那是调用方据 ``review_reason`` 判定的歧义，不是可以
        悄悄丢掉的重复。
        """
        try:
            self._connection.execute(
                "INSERT OR REPLACE INTO aggregate_entry (source_id, source_version, "
                "char_offset, entry_key, title, byte_size, basis, body_fingerprint, "
                "review_reason, supersedes_key, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.source_id,
                    record.source_version,
                    record.char_offset,
                    record.entry_key,
                    record.title,
                    record.byte_size,
                    record.basis.value,
                    record.body_fingerprint,
                    record.review_reason,
                    record.supersedes_key,
                    record.recorded_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(f"cannot record aggregate entry: {exc}") from exc

    def list_aggregate_entries(
        self, source_id: str, source_version: int
    ) -> tuple[AggregateEntryRecord, ...]:
        rows = self._connection.execute(
            "SELECT * FROM aggregate_entry WHERE source_id = ? AND source_version = ? "
            "ORDER BY char_offset",
            (source_id, source_version),
        ).fetchall()
        return tuple(
            AggregateEntryRecord(
                source_id=_require_str(row, "source_id"),
                source_version=_require_int(row, "source_version"),
                entry_key=_require_str(row, "entry_key"),
                title=_require_str(row, "title"),
                char_offset=_require_int(row, "char_offset"),
                byte_size=_require_int(row, "byte_size"),
                basis=EntryBasis(_require_str(row, "basis")),
                body_fingerprint=_require_str(row, "body_fingerprint"),
                review_reason=_optional_str(row, "review_reason"),
                supersedes_key=_optional_str(row, "supersedes_key"),
                recorded_at=_require_str(row, "recorded_at"),
            )
            for row in rows
        )

    def find_entry_key_versions(self, source_id: str, entry_key: str) -> tuple[int, ...]:
        """该条目身份键出现过的源版本（升序）。"""
        rows = self._connection.execute(
            "SELECT DISTINCT source_version FROM aggregate_entry "
            "WHERE source_id = ? AND entry_key = ? ORDER BY source_version",
            (source_id, entry_key),
        ).fetchall()
        return tuple(int(row["source_version"]) for row in rows)

    def count_aggregate_entries(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM aggregate_entry").fetchone()[0])

    # ---- 受限原文受控暂存 ----

    def add_restricted(self, record: RestrictedSourceRecord) -> None:
        """暂存一份受限原文的元信息。

        续跑会重复登记同一项：``restricted_id`` 相同即视为已暂存，但内容指纹不同
        说明**不是同一份内容**，必须报错而不是覆盖。

        **批次关联单独记录**（``restricted_batch``）：同一份受限内容可能在多个批次
        里被再次遇到，只把批次存在一行里会让后来的批次看不到这个受限项
        （实测：第二批显示受限 1 项、列表却为空）。
        """
        existing = self.find_restricted(record.restricted_id)
        if existing is None:
            try:
                self._connection.execute(
                    "INSERT INTO restricted_source (restricted_id, batch_id, locator, "
                    "display_name, content_fingerprint, locator_stored, byte_size, reasons, "
                    "detected_at, released, source_id, source_version) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.restricted_id,
                        record.batch_id,
                        record.locator,
                        record.display_name,
                        record.content_fingerprint,
                        record.locator_stored,
                        record.byte_size,
                        json.dumps(list(record.reasons), ensure_ascii=False),
                        record.detected_at,
                        1 if record.released else 0,
                        record.source_id,
                        record.source_version,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise InvalidInputError(f"cannot record restricted source: {exc}") from exc
        elif existing.content_fingerprint != record.content_fingerprint:
            raise InvalidInputError(
                f"restricted id {record.restricted_id} already holds different content"
            )
        if record.batch_id is not None:
            self.link_restricted_batch(
                record.restricted_id,
                batch_id=record.batch_id,
                encountered_at=record.detected_at,
            )

    def link_restricted_batch(
        self, restricted_id: str, *, batch_id: str, encountered_at: str
    ) -> None:
        """把受限项与一个批次关联起来；同一对重复关联是幂等的。"""
        try:
            self._connection.execute(
                "INSERT OR IGNORE INTO restricted_batch (restricted_id, batch_id, "
                "encountered_at) VALUES (?, ?, ?)",
                (restricted_id, batch_id, encountered_at),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot link restricted {restricted_id} to batch {batch_id}: {exc}"
            ) from exc

    def find_restricted(self, restricted_id: str) -> RestrictedSourceRecord | None:
        row = self._connection.execute(
            "SELECT * FROM restricted_source WHERE restricted_id = ?", (restricted_id,)
        ).fetchone()
        return None if row is None else _restricted_from_row(row)

    def list_restricted(self, batch_id: str) -> tuple[RestrictedSourceRecord, ...]:
        """列出与某批次关联的受限项。

        走链接表而不是 ``restricted_source.batch_id``：同一份受限内容在多个批次出现时
        两个批次都应看得到它，否则后一批会「显示受限 1 项却无对象可处理」。
        """
        rows = self._connection.execute(
            "SELECT s.* FROM restricted_source AS s "
            "JOIN restricted_batch AS b ON b.restricted_id = s.restricted_id "
            "WHERE b.batch_id = ? ORDER BY b.encountered_at, s.restricted_id",
            (batch_id,),
        ).fetchall()
        return tuple(_restricted_from_row(row) for row in rows)

    def list_restricted_batches(self, restricted_id: str) -> tuple[str, ...]:
        """列出某个受限项出现过的全部批次。"""
        rows = self._connection.execute(
            "SELECT batch_id FROM restricted_batch WHERE restricted_id = ? ORDER BY encountered_at",
            (restricted_id,),
        ).fetchall()
        return tuple(str(row["batch_id"]) for row in rows)

    def set_restricted_released(self, restricted_id: str, *, released: bool) -> None:
        cursor = self._connection.execute(
            "UPDATE restricted_source SET released = ? WHERE restricted_id = ?",
            (1 if released else 0, restricted_id),
        )
        if cursor.rowcount == 0:
            raise InvalidInputError(f"restricted source not found: {restricted_id}")

    def is_restricted_content(self, content_fingerprint: str) -> bool:
        """该内容是否已被暂存为受限（且尚未解除）。

        **跨批次**查询是刻意的：同一份内容在上一批已被判定受限，下一批就不该因为
        重新读到它就当作普通材料导入。解除后（``released=1``）则不再拦截。
        """
        row = self._connection.execute(
            "SELECT 1 FROM restricted_source WHERE content_fingerprint = ? AND released = 0 "
            "LIMIT 1",
            (content_fingerprint,),
        ).fetchone()
        return row is not None

    def count_restricted(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM restricted_source").fetchone()[0])

    # ---- 人工筛查决定 ----

    def add_screening_decision(self, record: ScreeningDecisionRecord) -> None:
        try:
            self._connection.execute(
                "INSERT INTO screening_decision (decision_id, restricted_id, decision, reason, "
                "decided_at, subject_id) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.decision_id,
                    record.restricted_id,
                    record.decision.value,
                    record.reason,
                    record.decided_at,
                    record.subject_id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(f"cannot record screening decision: {exc}") from exc

    def list_screening_decisions(self, restricted_id: str) -> tuple[ScreeningDecisionRecord, ...]:
        rows = self._connection.execute(
            "SELECT * FROM screening_decision WHERE restricted_id = ? ORDER BY decided_at, rowid",
            (restricted_id,),
        ).fetchall()
        return tuple(
            ScreeningDecisionRecord(
                decision_id=_require_str(row, "decision_id"),
                restricted_id=_require_str(row, "restricted_id"),
                decision=ScreeningDecision(_require_str(row, "decision")),
                reason=_require_str(row, "reason"),
                decided_at=_require_str(row, "decided_at"),
                subject_id=_require_str(row, "subject_id"),
            )
            for row in rows
        )

    def count_screening_decisions(self) -> int:
        return int(
            self._connection.execute("SELECT count(*) FROM screening_decision").fetchone()[0]
        )


def _batch_from_row(row: sqlite3.Row) -> ImportBatchRecord:
    raw_roots = _require_str(row, "selection_roots")
    try:
        roots = tuple(str(item) for item in json.loads(raw_roots))
    except (ValueError, TypeError) as exc:
        raise StorageFailedError(f"stored selection roots are malformed: {raw_roots}") from exc
    return ImportBatchRecord(
        batch_id=_require_str(row, "batch_id"),
        started_at=_require_str(row, "started_at"),
        selection_roots=roots,
        state=ImportBatchState(_require_str(row, "state")),
        subject_id=_require_str(row, "subject_id"),
        scanned_total=_require_int(row, "scanned_total"),
        note=_optional_str(row, "note"),
    )


def _restricted_from_row(row: sqlite3.Row) -> RestrictedSourceRecord:
    raw_reasons = _require_str(row, "reasons")
    try:
        reasons = tuple(str(item) for item in json.loads(raw_reasons))
    except (ValueError, TypeError) as exc:
        raise StorageFailedError(f"stored screening reasons are malformed: {raw_reasons}") from exc
    return RestrictedSourceRecord(
        restricted_id=_require_str(row, "restricted_id"),
        locator=_require_str(row, "locator"),
        display_name=_require_str(row, "display_name"),
        content_fingerprint=_require_str(row, "content_fingerprint"),
        locator_stored=_require_str(row, "locator_stored"),
        byte_size=_require_int(row, "byte_size"),
        reasons=reasons,
        detected_at=_require_str(row, "detected_at"),
        batch_id=_optional_str(row, "batch_id"),
        released=bool(_require_int(row, "released")),
        source_id=_optional_str(row, "source_id"),
        source_version=_optional_int(row, "source_version"),
    )


def _item_from_row(row: sqlite3.Row) -> ImportItemRecord:
    failure = _optional_str(row, "failure")
    return ImportItemRecord(
        batch_id=_require_str(row, "batch_id"),
        item_index=_require_int(row, "item_index"),
        locator=_require_str(row, "locator"),
        display_name=_require_str(row, "display_name"),
        source_format=SourceFormat(_require_str(row, "source_format")),
        derivation=DerivationKind(_require_str(row, "derivation")),
        snapshot_fingerprint=_require_str(row, "snapshot_fingerprint"),
        byte_size=_require_int(row, "byte_size"),
        outcome=ScanOutcome(_require_str(row, "outcome")),
        failure=None if failure is None else ReadFailure(failure),
        review_reason=_optional_str(row, "review_reason"),
        idempotency_key=_optional_str(row, "idempotency_key"),
        payload_fingerprint=_optional_str(row, "payload_fingerprint"),
        registered_source_id=_optional_str(row, "registered_source_id"),
        registered_source_version=_optional_int(row, "registered_source_version"),
        detail=_optional_str(row, "detail"),
        upstream_references=_json_string_tuple(row, "upstream_references"),
    )


def _json_string_tuple(row: sqlite3.Row, column: str) -> tuple[str, ...]:
    """读取按 JSON 数组存的字符串元组；NULL 或空表示没有。"""
    raw = _optional_str(row, column)
    if raw is None or raw == "":
        return ()
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise StorageFailedError(f"stored {column} is not valid JSON: {raw}") from exc
    if not isinstance(parsed, list):
        raise StorageFailedError(f"stored {column} is not a JSON array: {raw}")
    return tuple(str(item) for item in parsed)


def _event_from_row(row: sqlite3.Row) -> AuditEventRecord:
    return AuditEventRecord(
        event_id=_require_str(row, "event_id"),
        occurred_at=_require_str(row, "occurred_at"),
        action=_require_str(row, "action"),
        subject_kind=SubjectKind(_require_str(row, "subject_kind")),
        subject_id=_require_str(row, "subject_id"),
        subject_version=_optional_int(row, "subject_version"),
        detail=_optional_str(row, "detail"),
        sequence=_require_int(row, "sequence"),
    )
