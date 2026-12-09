"""共享知识的仓储层：条目分区、修订元信息、标签与裁定记录。

只提供数据访问原语。权限、幂等、版本竞争与「是否需要审核」的判定集中在
``application.knowledge`` 与 ``application.writes``——本模块不实现业务判断，
只如实读写记录并把底层错误转成稳定分类（与 ``adapters.sqlite.repository`` 同一分工）。

**索引查询不返回正文**：``list_index`` 的 SELECT 只取元信息与 ``group_concat`` 出来的
标签名，从不选取正文所在的 ``asset_revision.statement``。这不只是省流量——它让
「索引列表夹带全文」在实现上不可能发生，而不是靠调用方记得裁剪
（任务书 §节点二「索引优先」）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from experience_core.adapters.sqlite.repository import SourceLinkRecord
from experience_core.adapters.sqlite.rowvalues import (
    optional_int,
    optional_str,
    require_bool,
    require_int,
    require_str,
)
from experience_core.domain.evidence import MAX_CITATIONS, EvidenceCitationInput
from experience_core.domain.knowledge import (
    KnowledgeIndexCursor,
    KnowledgeMetadata,
    KnowledgePartition,
    KnowledgeState,
    ReviewDecision,
)
from experience_core.domain.storage import (
    AssertionBasis,
    CandidateChangeKind,
    EvidenceRole,
    PublishedState,
    SourceState,
    VerificationState,
)
from experience_core.errors import InvalidInputError, StorageFailedError

# 索引项共用的 SELECT 片段。两处查询（列表与单条）必须用同一份列定义与同一份
# 标签聚合，否则「列表有标签、单条没有」这类漂移不会被测试发现。
#
# 标签用相关子查询 group_concat 而不是 JOIN：JOIN 会让一个多标签修订产生多行，
# 从而让 LIMIT 少返回条目、并让同一资产在分页中重复出现。
_INDEX_SELECT = (
    "e.asset_id AS asset_id, r.revision AS revision, "
    "r.published_state AS published_state, r.verification_state AS verification_state, "
    "r.is_current AS is_current, r.created_at AS created_at, "
    "r.source_id AS source_id, r.source_version AS source_version, "
    "r.statement_type AS statement_type, r.scope AS scope, r.base_revision AS base_revision, "
    "r.assertion_basis AS assertion_basis, r.verification_scope AS verification_scope, "
    "e.partition AS partition, e.state AS state, m.title AS title, m.summary AS summary, "
    # 依据是否仍然有效：该修订引用的**任一**来源版本被置为 invalidated 即为「已失效」。
    # 判断在读取侧完成，使「来源撤回后不再作为当前有效依据」对所有读取路径一致生效，
    # 而不是靠每个调用方记得再查一次来源状态（验收 V08、V11）。
    "EXISTS(SELECT 1 FROM asset_revision_source ars "
    " JOIN source_state ss ON ss.source_id = ars.source_id "
    " AND ss.source_version = ars.source_version "
    " WHERE ars.asset_id = r.asset_id AND ars.revision = r.revision "
    " AND ss.state = 'invalidated') AS has_invalidated_source, "
    "(SELECT group_concat(kt.tag, char(31)) FROM knowledge_revision_tag kt "
    " WHERE kt.asset_id = r.asset_id AND kt.revision = r.revision) AS tag_blob"
)
_INDEX_FROM = (
    "FROM knowledge_entry e "
    "JOIN asset_revision r ON r.asset_id = e.asset_id "
    "JOIN knowledge_revision_metadata m "
    "ON m.asset_id = r.asset_id AND m.revision = r.revision"
)


def _latest_revision_only(*, published_only: bool) -> str:
    """限定「每个资产只取一行」的子查询。

    ``published_only`` 必须与调用方是否过滤待审一致：若在过滤待审的同时仍取
    ``MAX(revision)``，当某资产存在一条更新的待审修订时，该资产会先被限定到那条待审
    修订、再被待审过滤排除，于是**连它已有的正式内容一起从索引里消失**。这正是
    「待审不能挤掉正式版」要防的失败模式，所以这里按需限定。
    """
    condition = " AND x.published_state = 'published'" if published_only else ""
    return (
        "r.revision = (SELECT MAX(x.revision) FROM asset_revision x "
        f"WHERE x.asset_id = e.asset_id{condition})"
    )


# 标签聚合分隔符用 ASCII 单元分隔符：标签本身禁止控制字符，因此不会与内容碰撞。
_TAG_SEPARATOR = "\x1f"


@dataclass(frozen=True, slots=True)
class KnowledgeEntryRecord:
    """条目的分区与生命周期状态。"""

    asset_id: str
    partition: KnowledgePartition
    state: KnowledgeState
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class KnowledgeRevisionRecord:
    """一条知识修订在索引中的投影。

    ``is_current``／``published_state``／``verification_state`` 来自 ``asset_revision``；
    ``title``／``summary``／``tags`` 来自按修订留存的元信息。因此一条索引项天然带
    修订号与发布状态，调用方可据它判断该条是否可作正式依据，以及要不要读正文。
    """

    asset_id: str
    revision: int
    published_state: PublishedState
    verification_state: VerificationState
    is_current: bool
    created_at: str
    source_id: str
    source_version: int
    partition: KnowledgePartition
    entry_state: KnowledgeState
    title: str
    summary: str
    tags: tuple[str, ...]
    statement_type: str
    scope: str | None
    base_revision: int | None
    # 谁在说这句话／验证到哪一步（v13）。既有记录为 unknown，不冒充任何一种主体。
    assertion_basis: AssertionBasis
    verification_scope: str | None
    # 该修订引用的来源里是否有已失效者（v13）。为真时不得当作当前有效依据自动引用。
    has_invalidated_source: bool


@dataclass(frozen=True, slots=True)
class KnowledgeProfileRecord:
    """简介项：只含聚合所需的元信息，**不含正文**。

    带 ``verification_state`` 与 ``statement_type``，使简介不会把未验证推断当成确定
    事实（Codex 复核 R2；原方案要求未验证标记随使用保留）。
    """

    asset_id: str
    revision: int
    title: str
    summary: str
    tags: tuple[str, ...]
    updated_at: str
    verification_state: str
    statement_type: str
    # 简介是交给模型的背景，同样要带「谁在说、验证到哪一步」，以及「依据是否已失效」：
    # 只给 verification_state 无法区分修复方自测与独立验收，也看不出依据已被撤回（v13）。
    assertion_basis: str
    verification_scope: str | None
    has_invalidated_source: bool


@dataclass(frozen=True, slots=True)
class KnowledgeReviewDecisionRecord:
    """一次人工裁定的留痕。"""

    decision_id: str
    asset_id: str
    revision: int
    decision: ReviewDecision
    reason: str
    decided_at: str
    subject_id: str


@dataclass(frozen=True, slots=True)
class CandidateChangeRecord:
    """候选相对正式全文的一条差异及依据（迁移 v13）。

    ``ordinal`` 从 1 开始，决定回读顺序；它是主键的一部分，因此同一修订内不会出现
    两条同号差异，回读顺序也稳定（不依赖 rowid）。
    """

    asset_id: str
    revision: int
    ordinal: int
    change_kind: CandidateChangeKind
    anchor: str
    replacement: str
    basis: str
    recorded_at: str


@dataclass(frozen=True, slots=True)
class RevisionSourceRoleRecord:
    """一条来源在某次修订里的证据角色（迁移 v13）。"""

    asset_id: str
    revision: int
    source_id: str
    source_version: int
    role: EvidenceRole
    note: str | None
    recorded_at: str


@dataclass(frozen=True, slots=True)
class RevisionCitationRecord:
    """一个修订中的结论及其确切原文字符定位。"""

    asset_id: str
    revision: int
    ordinal: int
    source_id: str
    source_version: int
    statement_start: int
    statement_end: int
    source_start: int
    source_end: int

    def to_input(self) -> EvidenceCitationInput:
        return EvidenceCitationInput(
            source_id=self.source_id,
            source_version=self.source_version,
            statement_start=self.statement_start,
            statement_end=self.statement_end,
            source_start=self.source_start,
            source_end=self.source_end,
        )


@dataclass(frozen=True, slots=True)
class SourceStateRecord:
    """来源版本的失效状态（迁移 v13）。"""

    source_id: str
    source_version: int
    state: SourceState
    reason: str
    changed_at: str
    subject_id: str


class KnowledgeRepository:
    """共享知识的读写。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    # ---- 条目与分区 -------------------------------------------------------

    def add_entry(self, record: KnowledgeEntryRecord) -> None:
        """登记条目的分区与状态。

        条目身份必须已存在于 ``asset``：知识分区是既有资产维度之上的补充，
        不是第二套资产表（任务书「唯一事实源」）。
        """
        try:
            self._connection.execute(
                "INSERT INTO knowledge_entry (asset_id, partition, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    record.asset_id,
                    record.partition.value,
                    record.state.value,
                    record.created_at,
                    record.updated_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"knowledge entry already exists or asset is missing: {record.asset_id}"
            ) from exc

    def get_entry(self, asset_id: str) -> KnowledgeEntryRecord:
        row = self._connection.execute(
            "SELECT * FROM knowledge_entry WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"unknown knowledge entry: {asset_id}")
        return _entry_from_row(row)

    def find_entry(self, asset_id: str) -> KnowledgeEntryRecord | None:
        row = self._connection.execute(
            "SELECT * FROM knowledge_entry WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        return None if row is None else _entry_from_row(row)

    def set_entry_state(self, asset_id: str, *, state: KnowledgeState, updated_at: str) -> None:
        """变更生命周期状态（停用或恢复）。

        停用不清除任何修订或正文：回查与恢复都依赖它们仍在。
        """
        cursor = self._connection.execute(
            "UPDATE knowledge_entry SET state = ?, updated_at = ? WHERE asset_id = ?",
            (state.value, updated_at, asset_id),
        )
        if cursor.rowcount != 1:
            raise InvalidInputError(f"unknown knowledge entry: {asset_id}")

    def touch_entry(self, asset_id: str, *, updated_at: str) -> None:
        """仅推进条目的更新时间。

        新增修订（含待审）都会改变「这条知识当前是什么」，因此条目时间随之更新，
        使索引能按最近变化排序；分区与状态不受影响。
        """
        cursor = self._connection.execute(
            "UPDATE knowledge_entry SET updated_at = ? WHERE asset_id = ?",
            (updated_at, asset_id),
        )
        if cursor.rowcount != 1:
            raise InvalidInputError(f"unknown knowledge entry: {asset_id}")

    def count_entries(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM knowledge_entry").fetchone()[0])

    # ---- 修订元信息 -------------------------------------------------------

    def save_revision_metadata(
        self, asset_id: str, revision: int, metadata: KnowledgeMetadata
    ) -> None:
        """保存某修订的标题、摘要与标签。

        标签先补进共享的 ``tag`` 字典，再写关联表：字典是标签名的唯一来源，
        与技能／备忘的标签共用同一个命名空间。
        """
        self._connection.executemany(
            "INSERT OR IGNORE INTO tag(name) VALUES(?)", ((name,) for name in metadata.tags)
        )
        self._connection.execute(
            "INSERT INTO knowledge_revision_metadata (asset_id, revision, title, summary) "
            "VALUES (?, ?, ?, ?)",
            (asset_id, revision, metadata.title, metadata.summary),
        )
        self._connection.executemany(
            "INSERT INTO knowledge_revision_tag (asset_id, revision, tag) VALUES (?, ?, ?)",
            ((asset_id, revision, name) for name in metadata.tags),
        )

    def revision_tags(self, asset_id: str, revision: int) -> tuple[str, ...]:
        return tuple(
            str(row[0])
            for row in self._connection.execute(
                "SELECT tag FROM knowledge_revision_tag WHERE asset_id = ? AND revision = ? "
                "ORDER BY tag",
                (asset_id, revision),
            )
        )

    def get_revision_metadata(self, asset_id: str, revision: int) -> tuple[str, str]:
        """返回 ``(title, summary)``；缺失说明修订与元信息不一致，直接报错。"""
        row = self._connection.execute(
            "SELECT title, summary FROM knowledge_revision_metadata "
            "WHERE asset_id = ? AND revision = ?",
            (asset_id, revision),
        ).fetchone()
        if row is None:
            raise StorageFailedError(
                f"knowledge revision {asset_id} r{revision} has no metadata row"
            )
        return (require_str(row, "title"), require_str(row, "summary"))

    # ---- 查询：索引 -------------------------------------------------------

    def list_index(
        self,
        *,
        partition: KnowledgePartition | None,
        include_pending: bool,
        include_retired: bool,
        limit: int,
        cursor: KnowledgeIndexCursor | None,
        query: str | None,
        tag: str | None,
        include_invalidated: bool = False,
    ) -> tuple[tuple[KnowledgeRevisionRecord, ...], KnowledgeIndexCursor | None]:
        """按稳定顺序取一页索引项（每个资产只取最新修订）。

        排序键 ``(created_at DESC, asset_id ASC)``：``created_at`` 可能并列（同一秒写入
        多条），因此必须有唯一的第二键，否则分页会在并列处漏读或重复。多取一行判断
        是否还有下一页，避免恰好读满时给出空页。

        ``include_pending`` 为假时只返回已发布修订——**待审默认不出现在索引里**，
        这是「待审不混入默认读取」的实现落点，不依赖调用方记得过滤。
        ``include_retired`` 为假时排除已停用条目——停用后检索不再引用它。
        """
        conditions: list[str] = [_latest_revision_only(published_only=not include_pending)]
        args: list[object] = []
        if not include_retired:
            conditions.append("e.state = 'active'")
        if partition is not None:
            conditions.append("e.partition = ?")
            args.append(partition.value)
        if not include_pending:
            conditions.append("r.published_state = 'published'")
        if not include_invalidated:
            conditions.append(
                "NOT EXISTS(SELECT 1 FROM asset_revision_source ars "
                "JOIN source_state ss ON ss.source_id = ars.source_id "
                "AND ss.source_version = ars.source_version "
                "WHERE ars.asset_id = r.asset_id AND ars.revision = r.revision "
                "AND ss.state = 'invalidated')"
            )
        keyword_condition = None
        if query:
            # 字面子串匹配（不区分大小写），不冒充语义检索。元字符转义后再用 ESCAPE。
            # 条目 ID 以**整体相等**参与匹配：按确切 ID 回查旧条目必须能找到，否则会把
            # 「条目存在但元信息里没有该串」误报成不存在（记忆四「旧条目发现与正文回退」）。
            # 但不能按子串匹配 ID——实测 `--query dsh` 会命中全部 `dsh-*` 条目，把它们
            # 排在真正的内容命中之前，把关键词检索退化成「按 ID 前缀罗列」。ID 是稳定
            # 标识，不是关键词。
            needle = "%" + _escape_like(query.casefold()) + "%"
            keyword_condition = (
                "(lower(e.asset_id) = ? "
                "OR lower(m.title) LIKE ? ESCAPE '\\' OR lower(m.summary) LIKE ? ESCAPE '\\' "
                "OR EXISTS(SELECT 1 FROM knowledge_revision_tag st "
                "WHERE st.asset_id = r.asset_id AND st.revision = r.revision "
                "AND lower(st.tag) LIKE ? ESCAPE '\\'))"
            )
            keyword_args: list[object] = [query.casefold(), needle, needle, needle]
        else:
            keyword_args = []
        tag_condition = None
        if tag:
            tag_condition = (
                "EXISTS(SELECT 1 FROM knowledge_revision_tag kt WHERE kt.asset_id = r.asset_id "
                "AND kt.revision = r.revision AND kt.tag = ?)"
            )
        if keyword_condition is not None and tag_condition is not None:
            # 关键词与标签取**并集**：主题条目常常只满足其中一侧（旧条目没有主题标签，
            # 另一些条目标签齐全但正文不含检索词）。按交集处理会让「按主题找目标知识」
            # 在任一侧缺失时静默漏项，正是记忆四点名的 DSH 标签漏检成因。
            conditions.append(f"({keyword_condition} OR {tag_condition})")
            args.extend([*keyword_args, tag])
        elif keyword_condition is not None:
            conditions.append(keyword_condition)
            args.extend(keyword_args)
        elif tag_condition is not None:
            conditions.append(tag_condition)
            args.append(tag)
        if cursor is not None:
            # 键集分页：排序是 created_at DESC, asset_id ASC，所以「后一页」是
            # created_at 更早，或 created_at 相同但 asset_id 更大。不能写成两个字段
            # 同向的元组比较——那会在时间并列时漏掉另一半。
            conditions.append("(r.created_at < ? OR (r.created_at = ? AND e.asset_id > ?))")
            args.extend([cursor.created_at, cursor.created_at, cursor.asset_id])

        sql = (
            f"SELECT {_INDEX_SELECT} {_INDEX_FROM} "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY r.created_at DESC, e.asset_id ASC LIMIT ?"
        )
        rows = self._connection.execute(sql, (*args, limit + 1)).fetchall()
        has_more = len(rows) > limit
        records = tuple(_index_from_row(row) for row in rows[:limit])
        next_cursor = (
            KnowledgeIndexCursor(created_at=records[-1].created_at, asset_id=records[-1].asset_id)
            if has_more and records
            else None
        )
        return (records, next_cursor)

    def get_index_item(self, asset_id: str, revision: int) -> KnowledgeRevisionRecord:
        """按 ID 与修订取一条索引项（不含正文）。

        这里**不**限制为最新修订：历史修订必须可回查，否则「更正保留旧版」在读取
        侧就不成立。
        """
        row = self._connection.execute(
            f"SELECT {_INDEX_SELECT} {_INDEX_FROM} WHERE e.asset_id = ? AND r.revision = ?",
            (asset_id, revision),
        ).fetchone()
        if row is None:
            raise InvalidInputError(f"unknown knowledge revision: {asset_id} r{revision}")
        return _index_from_row(row)

    # ---- 查询：简介与待审 -------------------------------------------------

    def list_profile_items(
        self, *, partition: KnowledgePartition, limit: int
    ) -> tuple[KnowledgeProfileRecord, ...]:
        """取正式、有效条目的**最新已发布修订**，用于聚合简介。

        只取 ``published`` 且 ``active``：待审与停用都不进入简介
        （任务书：「纠正或停用后更新」）。**不返回正文**。

        同时返回 ``verification_state`` 与 ``statement_type``（Codex 复核 R2）：简介是
        交给模型的背景，若只说「偏好是什么」而不说「这条尚未验证、它是事实还是推断」，
        模型就会把未验证的推断当成确定事实使用。原方案要求未验证标记随检索与转述保留。
        """
        rows = self._connection.execute(
            "SELECT e.asset_id AS asset_id, r.revision AS revision, m.title AS title, "
            "m.summary AS summary, r.created_at AS created_at, "
            "r.verification_state AS verification_state, "
            "r.assertion_basis AS assertion_basis, "
            "r.verification_scope AS verification_scope, "
            "r.statement_type AS statement_type, "
            "EXISTS(SELECT 1 FROM asset_revision_source ars "
            " JOIN source_state ss ON ss.source_id = ars.source_id "
            " AND ss.source_version = ars.source_version "
            " WHERE ars.asset_id = r.asset_id AND ars.revision = r.revision "
            " AND ss.state = 'invalidated') AS has_invalidated_source, "
            "(SELECT group_concat(kt.tag, char(31)) FROM knowledge_revision_tag kt "
            " WHERE kt.asset_id = r.asset_id AND kt.revision = r.revision) AS tag_blob "
            "FROM knowledge_entry e "
            "JOIN asset_revision r ON r.asset_id = e.asset_id "
            "JOIN knowledge_revision_metadata m "
            "ON m.asset_id = r.asset_id AND m.revision = r.revision "
            "WHERE e.partition = ? AND e.state = 'active' "
            "AND r.revision = (SELECT MAX(x.revision) FROM asset_revision x "
            "WHERE x.asset_id = e.asset_id AND x.published_state = 'published') "
            "AND NOT EXISTS(SELECT 1 FROM asset_revision_source ars "
            "JOIN source_state ss ON ss.source_id = ars.source_id "
            "AND ss.source_version = ars.source_version "
            "WHERE ars.asset_id = r.asset_id AND ars.revision = r.revision "
            "AND ss.state = 'invalidated') "
            "ORDER BY r.created_at DESC, e.asset_id ASC LIMIT ?",
            (partition.value, limit),
        ).fetchall()
        return tuple(
            KnowledgeProfileRecord(
                asset_id=require_str(row, "asset_id"),
                revision=require_int(row, "revision"),
                title=require_str(row, "title"),
                summary=require_str(row, "summary"),
                tags=_split_tags(row["tag_blob"]),
                updated_at=require_str(row, "created_at"),
                verification_state=require_str(row, "verification_state"),
                statement_type=require_str(row, "statement_type"),
                assertion_basis=require_str(row, "assertion_basis"),
                verification_scope=optional_str(row, "verification_scope"),
                has_invalidated_source=require_bool(row, "has_invalidated_source"),
            )
            for row in rows
        )

    def list_pending(self, *, limit: int) -> tuple[KnowledgeRevisionRecord, ...]:
        """列出**全部**尚未被裁定的待审修订，而不是每个资产只列最新那一条。

        这里刻意不加 ``_latest_revision_only``（Codex 复核 R1）：同一知识可以先后积累
        多个待审提案（例如 r2、r3），它们都要能被用户逐条裁定。若只取最大修订，较早的
        提案 r2 既不在待审列表里、也没有裁定记录，就变成**不可达**——用户无法批准它，
        也无法驳回它。列表按资产与修订排序，使同一条目的多个提案相邻且顺序稳定。
        """
        sql = (
            f"SELECT {_INDEX_SELECT} {_INDEX_FROM} "
            "WHERE r.published_state = 'pending_review' "
            "AND NOT EXISTS(SELECT 1 FROM knowledge_review_decision d "
            "WHERE d.asset_id = r.asset_id AND d.revision = r.revision) "
            "ORDER BY r.created_at DESC, e.asset_id ASC, r.revision ASC LIMIT ?"
        )
        rows = self._connection.execute(sql, (limit,)).fetchall()
        return tuple(_index_from_row(row) for row in rows)

    def list_blocking_candidates(
        self, *, asset_id: str, formal_base_revision: int
    ) -> tuple[int, ...]:
        """列出会因「正式修订前移」而无法再批准的待审修订号。

        批准要求候选的 ``formal_base_revision`` 仍等于当前正式修订。任何把正式修订
        推进到新编号的写入（包括只改标签的整理）都会让这些候选报 ``REVISION_CONFLICT``，
        它们既不能批准、也不可能再被重新组装成同一提案。整理标签与候选批准之间没有
        业务冲突，因此这里只**报告**，由调用方决定是继续还是先裁定候选。
        """
        rows = self._connection.execute(
            "SELECT r.revision FROM asset_revision r "
            "WHERE r.asset_id = ? AND r.published_state = 'pending_review' "
            "AND r.formal_base_revision IS NOT NULL AND r.formal_base_revision = ? "
            "AND NOT EXISTS(SELECT 1 FROM knowledge_review_decision d "
            "WHERE d.asset_id = r.asset_id AND d.revision = r.revision) "
            "ORDER BY r.revision ASC",
            (asset_id, formal_base_revision),
        ).fetchall()
        return tuple(require_int(row, "revision") for row in rows)

    def find_revision_with_state(self, asset_id: str, revision: int) -> tuple[str, bool] | None:
        """返回 ``(published_state, has_decision)``；修订不存在时返回 ``None``。"""
        row = self._connection.execute(
            "SELECT r.published_state AS published_state, "
            "EXISTS(SELECT 1 FROM knowledge_review_decision d "
            "WHERE d.asset_id = r.asset_id AND d.revision = r.revision) AS decided "
            "FROM asset_revision r WHERE r.asset_id = ? AND r.revision = ?",
            (asset_id, revision),
        ).fetchone()
        if row is None:
            return None
        return (require_str(row, "published_state"), bool(require_int(row, "decided")))

    # ---- 裁定留痕 ---------------------------------------------------------

    def add_review_decision(self, record: KnowledgeReviewDecisionRecord) -> None:
        try:
            self._connection.execute(
                "INSERT INTO knowledge_review_decision (decision_id, asset_id, revision, "
                "decision, reason, decided_at, subject_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.decision_id,
                    record.asset_id,
                    record.revision,
                    record.decision.value,
                    record.reason,
                    record.decided_at,
                    record.subject_id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot record review decision for {record.asset_id} r{record.revision}"
            ) from exc

    def list_review_decisions(
        self, asset_id: str, revision: int
    ) -> tuple[KnowledgeReviewDecisionRecord, ...]:
        rows = self._connection.execute(
            "SELECT * FROM knowledge_review_decision WHERE asset_id = ? AND revision = ? "
            "ORDER BY decided_at, decision_id",
            (asset_id, revision),
        ).fetchall()
        return tuple(_decision_from_row(row) for row in rows)

    def count_review_decisions(self) -> int:
        return int(
            self._connection.execute("SELECT count(*) FROM knowledge_review_decision").fetchone()[0]
        )

    # ---- 候选差异（v13）---------------------------------------------------

    def save_candidate_changes(self, records: tuple[CandidateChangeRecord, ...]) -> None:
        """保存某修订的差异清单；与修订**同一事务**提交。

        差异行与修订必须同生共死：只写入修订而没有差异，会让「这次改了什么、为什么改」
        在库内无迹可查，而回读时又无法区分「没有差异」与「差异没写进去」。
        """
        if not records:
            raise InvalidInputError("候选差异清单不能为空。")
        self._connection.executemany(
            "INSERT INTO knowledge_candidate_change (asset_id, revision, ordinal, change_kind, "
            "anchor, replacement, basis, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    record.asset_id,
                    record.revision,
                    record.ordinal,
                    record.change_kind.value,
                    record.anchor,
                    record.replacement,
                    record.basis,
                    record.recorded_at,
                )
                for record in records
            ),
        )

    def list_candidate_changes(
        self,
        asset_id: str,
        revision: int,
        *,
        limit: int | None = None,
        after_ordinal: int = 0,
    ) -> tuple[CandidateChangeRecord, ...]:
        """按 ``ordinal`` 回读某修订的差异清单（顺序稳定，不依赖 rowid）。"""
        limit_clause = " LIMIT ?" if limit is not None else ""
        args: tuple[object, ...] = (asset_id, revision, after_ordinal)
        if limit is not None:
            args = (*args, limit)
        rows = self._connection.execute(
            "SELECT asset_id, revision, ordinal, change_kind, anchor, replacement, basis, "
            "recorded_at FROM knowledge_candidate_change "
            "WHERE asset_id = ? AND revision = ? AND ordinal > ? ORDER BY ordinal" + limit_clause,
            args,
        ).fetchall()
        return tuple(
            CandidateChangeRecord(
                asset_id=require_str(row, "asset_id"),
                revision=require_int(row, "revision"),
                ordinal=require_int(row, "ordinal"),
                change_kind=CandidateChangeKind(require_str(row, "change_kind")),
                anchor=require_str(row, "anchor"),
                replacement=require_str(row, "replacement"),
                basis=require_str(row, "basis"),
                recorded_at=require_str(row, "recorded_at"),
            )
            for row in rows
        )

    def count_candidate_changes(self) -> int:
        return int(
            self._connection.execute("SELECT count(*) FROM knowledge_candidate_change").fetchone()[
                0
            ]
        )

    # ---- 逐项引用（v14）---------------------------------------------------

    def save_revision_citations(self, records: tuple[RevisionCitationRecord, ...]) -> None:
        """保存结论与原文定位；调用方把引用和修订放在同一事务内。"""
        if len(records) > MAX_CITATIONS:
            raise InvalidInputError(f"一次修订最多 {MAX_CITATIONS} 项引用。")
        self._connection.executemany(
            "INSERT INTO knowledge_revision_citation "
            "(asset_id, revision, ordinal, source_id, source_version, statement_start, "
            "statement_end, source_start, source_end) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    record.asset_id,
                    record.revision,
                    record.ordinal,
                    record.source_id,
                    record.source_version,
                    record.statement_start,
                    record.statement_end,
                    record.source_start,
                    record.source_end,
                )
                for record in records
            ),
        )

    def list_revision_citations(
        self, asset_id: str, revision: int
    ) -> tuple[RevisionCitationRecord, ...]:
        """按 ordinal 读取一个修订的引用；超出写入上限说明存储已损坏。"""
        rows = self._connection.execute(
            "SELECT * FROM knowledge_revision_citation "
            "WHERE asset_id = ? AND revision = ? ORDER BY ordinal LIMIT ?",
            (asset_id, revision, MAX_CITATIONS + 1),
        ).fetchall()
        if len(rows) > MAX_CITATIONS:
            raise StorageFailedError("knowledge revision exceeds the citation limit")
        return tuple(
            RevisionCitationRecord(
                asset_id=require_str(row, "asset_id"),
                revision=require_int(row, "revision"),
                ordinal=require_int(row, "ordinal"),
                source_id=require_str(row, "source_id"),
                source_version=require_int(row, "source_version"),
                statement_start=require_int(row, "statement_start"),
                statement_end=require_int(row, "statement_end"),
                source_start=require_int(row, "source_start"),
                source_end=require_int(row, "source_end"),
            )
            for row in rows
        )

    def list_revision_source_links(
        self,
        asset_id: str,
        revision: int,
        *,
        limit: int,
        after: SourceLinkRecord | None = None,
    ) -> tuple[SourceLinkRecord, ...]:
        """按来源身份与版本取得有界关联页；多取一项可判断是否还有下一页。"""
        condition = ""
        args: list[object] = [asset_id, revision]
        if after is not None:
            condition = "AND (source_id > ? OR (source_id = ? AND source_version > ?)) "
            args.extend((after.source_id, after.source_id, after.source_version))
        rows = self._connection.execute(
            "SELECT source_id, source_version FROM asset_revision_source "
            f"WHERE asset_id = ? AND revision = ? {condition}"
            "ORDER BY source_id, source_version LIMIT ?",
            (*args, limit + 1),
        ).fetchall()
        return tuple(
            SourceLinkRecord(require_str(row, "source_id"), require_int(row, "source_version"))
            for row in rows
        )

    # ---- 证据角色（v13）---------------------------------------------------

    def save_revision_source_role(self, record: RevisionSourceRoleRecord) -> None:
        """登记一条来源在某次修订里的证据角色。

        外键指向 ``asset_revision_source``，因此只能给**已经关联到该修订**的来源定角色：
        角色是既有来源关系的补充说明，不是第二份来源关系，不能凭空造出一条引用。
        """
        try:
            self._connection.execute(
                "INSERT INTO knowledge_revision_source_role (asset_id, revision, source_id, "
                "source_version, role, note, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.asset_id,
                    record.revision,
                    record.source_id,
                    record.source_version,
                    record.role.value,
                    record.note,
                    record.recorded_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot record evidence role for {record.asset_id} r{record.revision}: "
                f"{record.source_id} v{record.source_version}（该来源未关联到此修订？）"
            ) from exc

    def list_revision_source_roles(
        self, asset_id: str, revision: int
    ) -> tuple[RevisionSourceRoleRecord, ...]:
        rows = self._connection.execute(
            "SELECT * FROM knowledge_revision_source_role WHERE asset_id = ? AND revision = ? "
            "ORDER BY source_id, source_version",
            (asset_id, revision),
        ).fetchall()
        return tuple(
            RevisionSourceRoleRecord(
                asset_id=require_str(row, "asset_id"),
                revision=require_int(row, "revision"),
                source_id=require_str(row, "source_id"),
                source_version=require_int(row, "source_version"),
                role=EvidenceRole(require_str(row, "role")),
                note=optional_str(row, "note"),
                recorded_at=require_str(row, "recorded_at"),
            )
            for row in rows
        )

    def find_revision_source_role(
        self, asset_id: str, revision: int, source_id: str, source_version: int
    ) -> RevisionSourceRoleRecord | None:
        """取某来源在某修订里的角色；未登记时返回 ``None``。"""
        row = self._connection.execute(
            "SELECT * FROM knowledge_revision_source_role WHERE asset_id = ? AND revision = ? "
            "AND source_id = ? AND source_version = ?",
            (asset_id, revision, source_id, source_version),
        ).fetchone()
        if row is None:
            return None
        return RevisionSourceRoleRecord(
            asset_id=require_str(row, "asset_id"),
            revision=require_int(row, "revision"),
            source_id=require_str(row, "source_id"),
            source_version=require_int(row, "source_version"),
            role=EvidenceRole(require_str(row, "role")),
            note=optional_str(row, "note"),
            recorded_at=require_str(row, "recorded_at"),
        )

    def replace_revision_source_role(self, record: RevisionSourceRoleRecord) -> None:
        """写入或替换一条证据角色。

        「替换」而不是「拒绝重复」：显式声明的角色应当能覆盖继承来的默认角色，
        否则调用方无法纠正一条从上一修订继承下来的角色判断。
        """
        try:
            self._connection.execute(
                "INSERT INTO knowledge_revision_source_role (asset_id, revision, source_id, "
                "source_version, role, note, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(asset_id, revision, source_id, source_version) DO UPDATE SET "
                "role = excluded.role, note = excluded.note, recorded_at = excluded.recorded_at",
                (
                    record.asset_id,
                    record.revision,
                    record.source_id,
                    record.source_version,
                    record.role.value,
                    record.note,
                    record.recorded_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot record evidence role for {record.asset_id} r{record.revision}: "
                f"{record.source_id} v{record.source_version}（该来源未关联到此修订？）"
            ) from exc

    def copy_asset_revision_sources(
        self,
        *,
        asset_id: str,
        revision: int,
        links: tuple[SourceLinkRecord, ...],
    ) -> None:
        """把一组来源关联复制到指定修订（已存在者跳过）。

        复制的是**关联**而不是来源记录本身——来源版本与原文是共享的，不因被多个修订
        引用而复制。
        """
        if not links:
            return
        try:
            self._connection.executemany(
                "INSERT OR IGNORE INTO asset_revision_source "
                "(asset_id, revision, source_id, source_version) VALUES (?, ?, ?, ?)",
                ((asset_id, revision, link.source_id, link.source_version) for link in links),
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidInputError(
                f"cannot link sources to {asset_id} r{revision}: {exc}"
            ) from exc

    def count_revision_source_roles(self) -> int:
        return int(
            self._connection.execute(
                "SELECT count(*) FROM knowledge_revision_source_role"
            ).fetchone()[0]
        )

    # ---- 来源失效（v13）---------------------------------------------------

    def set_source_state(self, record: SourceStateRecord) -> None:
        """设置来源版本的失效状态（同一来源版本只有一行，重设即覆盖）。

        覆盖而不是追加版本：这是一条**判断**（这份材料已不可作为当前依据），不是材料
        本身的新版本；材料版本由 ``source`` 的追加语义承担，两者不能混为一谈。
        变更过程由审计事件留痕。
        """
        self._connection.execute(
            "INSERT INTO source_state (source_id, source_version, state, reason, changed_at, "
            "subject_id) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id, source_version) DO UPDATE SET "
            "state = excluded.state, reason = excluded.reason, "
            "changed_at = excluded.changed_at, subject_id = excluded.subject_id",
            (
                record.source_id,
                record.source_version,
                record.state.value,
                record.reason,
                record.changed_at,
                record.subject_id,
            ),
        )

    def get_source_state(self, source_id: str, source_version: int) -> SourceStateRecord | None:
        """取来源版本的失效记录；从未失效过的来源返回 ``None``（即视为 active）。"""
        row = self._connection.execute(
            "SELECT * FROM source_state WHERE source_id = ? AND source_version = ?",
            (source_id, source_version),
        ).fetchone()
        if row is None:
            return None
        return SourceStateRecord(
            source_id=require_str(row, "source_id"),
            source_version=require_int(row, "source_version"),
            state=SourceState(require_str(row, "state")),
            reason=require_str(row, "reason"),
            changed_at=require_str(row, "changed_at"),
            subject_id=require_str(row, "subject_id"),
        )

    def count_source_states(self) -> int:
        return int(self._connection.execute("SELECT count(*) FROM source_state").fetchone()[0])

    def list_affected_by_source(
        self, *, source_id: str, source_version: int
    ) -> tuple[KnowledgeRevisionRecord, ...]:
        """列出引用了某个来源版本的知识修订（含待审与已停用）。

        失效一个来源时必须能回答「哪些知识受影响」，因此这里**不过滤**发布状态与条目
        状态：待审提案与已停用条目同样依赖那份材料，漏掉它们会让「受影响引用可发现」
        （验收 V11）不成立。
        """
        sql = (
            "WITH RECURSIVE affected_sources(source_id, source_version) AS ("
            "SELECT source_id, source_version FROM source WHERE source_id = ? AND source_version = ? "
            "UNION SELECT child.source_id, child.source_version FROM source child "
            "JOIN affected_sources parent ON child.derived_from_source_id = parent.source_id "
            "AND child.derived_from_source_version = parent.source_version "
            # v17：汇编材料用 source_upstream 登记多个上游；反向发现受影响内容时必须
            # 一并沿这条关系传播，否则「撤回某条原记录」会漏掉引用它的派生总结。
            "UNION SELECT link.source_id, link.source_version FROM source_upstream link "
            "JOIN affected_sources parent ON link.parent_source_id = parent.source_id "
            "AND link.parent_source_version = parent.source_version "
            "WHERE NOT is_unresolved_upstream_note(link.note)) "
            f"SELECT {_INDEX_SELECT} {_INDEX_FROM} "
            "WHERE EXISTS(SELECT 1 FROM asset_revision_source ars "
            "WHERE ars.asset_id = r.asset_id AND ars.revision = r.revision "
            "AND EXISTS(SELECT 1 FROM affected_sources affected "
            "WHERE affected.source_id = ars.source_id "
            "AND affected.source_version = ars.source_version)) "
            "ORDER BY e.asset_id ASC, r.revision ASC"
        )
        rows = self._connection.execute(sql, (source_id, source_version)).fetchall()
        return tuple(_index_from_row(row) for row in rows)

    # ---- 查重 -------------------------------------------------------------

    def find_duplicate_candidates(
        self,
        *,
        partition: KnowledgePartition,
        summary: str,
        limit: int,
        exclude_asset_id: str | None = None,
    ) -> tuple[KnowledgeRevisionRecord, ...]:
        """在同一分区内找摘要或标题字面相近的正式条目，供提交前比对。

        这是**提示查重**而不是自动合并：重复转述不能算作新证据，但也不能据此静默
        丢弃用户提交的内容，因此只回显候选由调用方决定。

        ``exclude_asset_id`` 用来排除刚提交的那一条自身：不加排除时新写入的条目会
        立刻在自己的查重结果里出现（摘要必然匹配自己），把真正的重复候选挤下去。
        """
        needle = "%" + _escape_like(summary.strip().casefold()[:40]) + "%"
        conditions = [
            "e.partition = ?",
            "e.state = 'active'",
            "r.published_state = 'published'",
            _latest_revision_only(published_only=True),
            "(lower(m.summary) LIKE ? ESCAPE '\\' OR lower(m.title) LIKE ? ESCAPE '\\')",
        ]
        args: list[object] = [partition.value, needle, needle]
        if exclude_asset_id is not None:
            conditions.append("e.asset_id != ?")
            args.append(exclude_asset_id)
        sql = (
            f"SELECT {_INDEX_SELECT} {_INDEX_FROM} "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY r.created_at DESC, e.asset_id ASC LIMIT ?"
        )
        rows = self._connection.execute(sql, (*args, limit)).fetchall()
        return tuple(_index_from_row(row) for row in rows)


def _escape_like(value: str) -> str:
    """转义 LIKE 元字符，使查询词按字面匹配。

    反斜杠必须先转义，否则 ``\\%`` 会被二次解释，用户搜 ``%`` 会匹配到全部记录。
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _split_tags(value: object) -> tuple[str, ...]:
    """把 group_concat 的结果还原为标签元组；无标签时为空的元组。"""
    if value is None:
        return ()
    if not isinstance(value, str):
        raise StorageFailedError("tag aggregation did not return TEXT")
    return tuple(part for part in value.split(_TAG_SEPARATOR) if part)


def _entry_from_row(row: sqlite3.Row) -> KnowledgeEntryRecord:
    return KnowledgeEntryRecord(
        asset_id=require_str(row, "asset_id"),
        partition=KnowledgePartition(require_str(row, "partition")),
        state=KnowledgeState(require_str(row, "state")),
        created_at=require_str(row, "created_at"),
        updated_at=require_str(row, "updated_at"),
    )


def _index_from_row(row: sqlite3.Row) -> KnowledgeRevisionRecord:
    return KnowledgeRevisionRecord(
        asset_id=require_str(row, "asset_id"),
        revision=require_int(row, "revision"),
        published_state=PublishedState(require_str(row, "published_state")),
        verification_state=VerificationState(require_str(row, "verification_state")),
        is_current=require_bool(row, "is_current"),
        created_at=require_str(row, "created_at"),
        source_id=require_str(row, "source_id"),
        source_version=require_int(row, "source_version"),
        partition=KnowledgePartition(require_str(row, "partition")),
        entry_state=KnowledgeState(require_str(row, "state")),
        title=require_str(row, "title"),
        summary=require_str(row, "summary"),
        tags=_split_tags(row["tag_blob"]),
        statement_type=require_str(row, "statement_type"),
        scope=optional_str(row, "scope"),
        base_revision=optional_int(row, "base_revision"),
        assertion_basis=AssertionBasis(require_str(row, "assertion_basis")),
        verification_scope=optional_str(row, "verification_scope"),
        has_invalidated_source=require_bool(row, "has_invalidated_source"),
    )


def _decision_from_row(row: sqlite3.Row) -> KnowledgeReviewDecisionRecord:
    return KnowledgeReviewDecisionRecord(
        decision_id=require_str(row, "decision_id"),
        asset_id=require_str(row, "asset_id"),
        revision=require_int(row, "revision"),
        decision=ReviewDecision(require_str(row, "decision")),
        reason=require_str(row, "reason"),
        decided_at=require_str(row, "decided_at"),
        subject_id=require_str(row, "subject_id"),
    )
