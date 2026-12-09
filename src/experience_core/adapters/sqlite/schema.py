"""版本化 schema 定义与迁移。

迁移机制依据本模块实验结论
（docs/research/S1_01_2_STORAGE_CANDIDATE.md §2.3）：

- 每个迁移版本在**一个事务**内完成「DDL + 版本记录 + ``user_version``」，
  失败整体回滚，不留下半迁移状态；实测 ``user_version`` 随事务一起回滚。
- ``schema_migrations`` 表保存已应用版本及校验和，``PRAGMA user_version``
  作为快速读取的镜像；两者不一致即视为损坏，不猜测修复。
- 迁移只增不改：已发布版本的内容不得修改，只能追加新版本。

本模块只建立当前子项（S1-01.2）需要的表：源、资产、修订、分支、事件与幂等。
不提前建立技能、项目、标签、规则等后续表，避免为未实现功能制造空壳
（docs/CODING_STANDARDS.md 第 2 节）。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.adapters.sqlite.connection import transaction
from experience_core.domain.entries import EntryBasis, ScreeningDecision
from experience_core.domain.identity import MarkerOrigin
from experience_core.domain.imports import (
    IdentityKind,
    ImportBatchState,
    ScanOutcome,
)
from experience_core.domain.knowledge import (
    KnowledgePartition,
    KnowledgeState,
    ReviewDecision,
)
from experience_core.domain.storage import (
    AssertionBasis,
    AssetKind,
    BranchState,
    CandidateChangeKind,
    EvidenceRole,
    PublishedState,
    SourceState,
    StatementType,
    VerificationState,
)
from experience_core.domain.summary import SummaryInputRole
from experience_core.errors import StorageFailedError

_SCHEMA_MIGRATIONS_DDL: Final = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER NOT NULL PRIMARY KEY,
    name        TEXT    NOT NULL,
    checksum    TEXT    NOT NULL,
    applied_at  TEXT    NOT NULL
) STRICT
"""

# 首个版本：S1-01.2 所需的源、资产、修订、分支、事件与幂等记录。
_V1_STATEMENTS: Final[tuple[str, ...]] = (
    # 源材料：稳定源身份 + 源版本 + 内容指纹；指纹用于去重与变化识别，不证明真实性。
    """
    CREATE TABLE source (
        source_id           TEXT    NOT NULL,
        source_version      INTEGER NOT NULL CHECK (source_version > 0),
        content_fingerprint TEXT    NOT NULL CHECK (length(content_fingerprint) = 64),
        display_name        TEXT    NOT NULL,
        origin_uri          TEXT,
        sensitivity         TEXT    NOT NULL CHECK (sensitivity IN ('normal', 'restricted')),
        imported_at         TEXT    NOT NULL,
        occurred_at         TEXT,
        occurred_at_known   INTEGER NOT NULL CHECK (occurred_at_known IN (0, 1)),
        -- 主键是 (source_id, source_version)：同一源可以有多条版本记录，
        -- 这正是「同源新版本」的底座。只用 source_id 作主键会锁死为单版本。
        PRIMARY KEY (source_id, source_version)
    ) STRICT
    """,
    # 原文定位：事务只引用可定位版本；原文字节保存在受控文件中，不存进数据库。
    """
    CREATE TABLE source_text (
        source_id      TEXT    NOT NULL,
        source_version INTEGER NOT NULL,
        locator        TEXT    NOT NULL,
        byte_size      INTEGER NOT NULL CHECK (byte_size >= 0),
        encoding       TEXT    NOT NULL,
        stored_at      TEXT    NOT NULL,
        PRIMARY KEY (source_id, source_version),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    # 资产身份：种类不在此决定发布权限；短技巧仍属知识。
    """
    CREATE TABLE asset (
        asset_id     TEXT NOT NULL PRIMARY KEY,
        kind         TEXT NOT NULL CHECK (kind IN ('knowledge', 'skill')),
        created_at   TEXT NOT NULL
    ) STRICT
    """,
    # 修订快照：发布状态与验证状态独立；current 标记由应用在同一事务内维护。
    """
    CREATE TABLE asset_revision (
        asset_id          TEXT    NOT NULL,
        revision          INTEGER NOT NULL CHECK (revision > 0),
        statement         TEXT    NOT NULL,
        scope             TEXT,
        published_state   TEXT    NOT NULL CHECK (published_state IN ('published', 'pending_review')),
        verification_state TEXT   NOT NULL CHECK (verification_state IN ('unverified', 'verified')),
        source_id         TEXT    NOT NULL,
        source_version    INTEGER NOT NULL,
        base_revision     INTEGER CHECK (base_revision IS NULL OR base_revision > 0),
        is_current        INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        created_at        TEXT    NOT NULL,
        PRIMARY KEY (asset_id, revision),
        FOREIGN KEY (asset_id) REFERENCES asset(asset_id),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version),
        FOREIGN KEY (asset_id, base_revision)
            REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    # 分支：与基础版本关联的独立演进方向；保留分支不等于批准。
    """
    CREATE TABLE branch (
        branch_id     TEXT    NOT NULL PRIMARY KEY,
        asset_id      TEXT    NOT NULL,
        base_revision INTEGER NOT NULL CHECK (base_revision > 0),
        state         TEXT    NOT NULL CHECK (state IN ('open', 'approved', 'rejected', 'retained')),
        reason        TEXT,
        created_at    TEXT    NOT NULL,
        FOREIGN KEY (asset_id, base_revision)
            REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    # 审计事件：正式写入必须与事件同事务提交，否则回滚。
    """
    CREATE TABLE audit_event (
        event_id     TEXT NOT NULL PRIMARY KEY,
        occurred_at  TEXT NOT NULL,
        action       TEXT NOT NULL,
        subject_kind TEXT NOT NULL CHECK (subject_kind IN ('source', 'asset', 'revision', 'branch')),
        subject_id   TEXT NOT NULL,
        subject_version INTEGER,
        detail       TEXT
    ) STRICT
    """,
    # 幂等记录：以（主体、操作、范围）为键；请求指纹区分同键同载荷与同键异载荷。
    """
    CREATE TABLE idempotency_record (
        subject_id        TEXT    NOT NULL,
        action            TEXT    NOT NULL,
        scope             TEXT    NOT NULL,
        request_fingerprint TEXT  NOT NULL CHECK (length(request_fingerprint) = 64),
        result_reference  TEXT    NOT NULL,
        recorded_at       TEXT    NOT NULL,
        PRIMARY KEY (subject_id, action, scope)
    ) STRICT
    """,
    "CREATE INDEX idx_asset_revision_current ON asset_revision(asset_id, is_current)",
    # 部分唯一索引把「每个资产至多一个 current 修订」变成数据库不变量，
    # 而不是只靠应用层先清后写的顺序。即使将来有其它写入路径也不会破坏该约束。
    "CREATE UNIQUE INDEX ux_asset_revision_one_current "
    "ON asset_revision(asset_id) WHERE is_current = 1",
    "CREATE INDEX idx_branch_asset ON branch(asset_id)",
    "CREATE INDEX idx_audit_subject ON audit_event(subject_kind, subject_id)",
    # 指纹用于去重与变化识别；没有索引会让导入规模上升后退化为全表扫描。
    "CREATE INDEX idx_source_fingerprint ON source(content_fingerprint)",
)

# 第二个版本：补齐记录级 schema_version 与 S1-02/S1-04 需要的语义列与关系。
# 已应用的 v1 不得改动，只能追加新版本（本模块的迁移原则）。
_V2_STATEMENTS: Final[tuple[str, ...]] = (
    # 记录级 schema_version：与内容 revision 独立（Handoff §7）。
    "ALTER TABLE source ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE asset ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE asset_revision ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE branch ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1",
    # 知识类型：区分事实、想法、决定、偏好（Handoff §3「陈述及类型」）。
    # 取值由 CHECK 在数据库层约束，不只依赖应用层。
    "ALTER TABLE asset_revision ADD COLUMN statement_type TEXT NOT NULL DEFAULT 'fact' "
    "CHECK (statement_type IN ('fact', 'idea', 'decision', 'preference'))",
    # 派生来源链：记录派生内容的上游来源，避免把重复转述当作独立证据。
    "ALTER TABLE source ADD COLUMN derived_from_source_id TEXT",
    "ALTER TABLE source ADD COLUMN derived_from_source_version INTEGER",
    # 多来源支持：一条知识可以引用多个来源，S1-04 的冲突判定需要它。
    """
    CREATE TABLE asset_revision_source (
        asset_id       TEXT    NOT NULL,
        revision       INTEGER NOT NULL,
        source_id      TEXT    NOT NULL,
        source_version INTEGER NOT NULL,
        PRIMARY KEY (asset_id, revision, source_id, source_version),
        FOREIGN KEY (asset_id, revision)
            REFERENCES asset_revision(asset_id, revision),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    # 回填既有的单一来源引用，使新旧表达一致。
    """
    INSERT INTO asset_revision_source (asset_id, revision, source_id, source_version)
    SELECT asset_id, revision, source_id, source_version FROM asset_revision
    """,
    # 分支的拟议修订引用：分支需要能表达它提出的是什么。
    "ALTER TABLE branch ADD COLUMN proposed_statement TEXT",
    "ALTER TABLE branch ADD COLUMN proposed_statement_type TEXT",
    "CREATE INDEX idx_asset_revision_source ON asset_revision_source(source_id, source_version)",
)

# 第三个版本：给审计事件加单调序号，使历史具备**确定的写入顺序**。
#
# 原先按 (occurred_at, event_id) 排序，而 event_id 是随机 UUID：同一时间戳的多条
# 事件顺序随机，历史读起来不是写入顺序，键集分页也可能在并列时间上错乱。
# 序号由应用在同一事务内取「当前最大值 + 1」，与事件写入同事务提交。
_V3_STATEMENTS: Final[tuple[str, ...]] = (
    "ALTER TABLE audit_event ADD COLUMN sequence INTEGER",
    # 回填既有事件：按 rowid（真实插入顺序）编号。
    """
    UPDATE audit_event SET sequence = (
        SELECT count(*) FROM audit_event AS earlier
        WHERE earlier.rowid <= audit_event.rowid
    )
    """,
    "CREATE UNIQUE INDEX ux_audit_event_sequence ON audit_event(sequence)",
    "CREATE INDEX idx_audit_subject_sequence ON audit_event(subject_kind, subject_id, sequence)",
)

# 第四个版本：把 audit_event.sequence 收紧为 NOT NULL + 正数。
#
# v3 用 ADD COLUMN 加列，而 SQLite 不允许 ADD COLUMN 带 NOT NULL 且无默认值，于是该
# 列可空；一行 NULL 会让历史读取抛存储错误，使「单调序号」的保证失效。SQLite 不能
# 直接把列改成 NOT NULL，因此按官方推荐做法重建表并搬移数据。
#
# 这里**不**切换 PRAGMA foreign_keys：该 pragma 在事务内是静默无效的（见本模块实验
# 记录 §2.1），而且 audit_event 没有被其它表引用、自身也没有外键，重建不会影响引用
# 完整性。旧索引随旧表删除，最后统一重建，避免重名。
_V4_STATEMENTS: Final[tuple[str, ...]] = (
    "DROP INDEX IF EXISTS ux_audit_event_sequence",
    "DROP INDEX IF EXISTS idx_audit_subject_sequence",
    "DROP INDEX IF EXISTS idx_audit_subject",
    "ALTER TABLE audit_event RENAME TO audit_event_v3",
    """
    CREATE TABLE audit_event (
        event_id     TEXT NOT NULL PRIMARY KEY,
        occurred_at  TEXT NOT NULL,
        action       TEXT NOT NULL,
        subject_kind TEXT NOT NULL CHECK (subject_kind IN ('source', 'asset', 'revision', 'branch')),
        subject_id   TEXT NOT NULL,
        subject_version INTEGER,
        detail       TEXT,
        sequence     INTEGER NOT NULL CHECK (sequence > 0)
    ) STRICT
    """,
    # 按旧序号排序重新编号：既填补历史缺口，也保证新序号连续且从 1 开始。
    # 先把 NULL 排到最后：SQLite 升序时 NULL 在最前，会让遗留的空序号行无视
    # rowid 跳到最前，破坏「按真实插入顺序编号」的意图。
    """
    INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, subject_id,
                             subject_version, detail, sequence)
    SELECT event_id, occurred_at, action, subject_kind, subject_id,
           subject_version, detail,
           row_number() OVER (ORDER BY (sequence IS NULL), sequence, rowid)
    FROM audit_event_v3
    """,
    "DROP TABLE audit_event_v3",
    "CREATE UNIQUE INDEX ux_audit_event_sequence ON audit_event(sequence)",
    "CREATE INDEX idx_audit_subject_sequence ON audit_event(subject_kind, subject_id, sequence)",
)

# 每个已发布版本的枚举取值由领域层定义；测试从真实 DDL 的 CHECK 子句解析出
# 取值再与本表比对，因此 DDL 才是权威来源（本表只声明“期望覆盖哪些列”）。
_ENUM_CHECK_COLUMNS: Final = {
    "asset.kind": AssetKind,
    "branch.state": BranchState,
    "asset_revision.published_state": PublishedState,
    "asset_revision.verification_state": VerificationState,
    "asset_revision.statement_type": StatementType,
    "import_batch.state": ImportBatchState,
    "import_batch_item.outcome": ScanOutcome,
    "source_identity.identity_kind": IdentityKind,
    "must_keep_item.origin": MarkerOrigin,
    "aggregate_entry.basis": EntryBasis,
    "screening_decision.decision": ScreeningDecision,
    "knowledge_entry.partition": KnowledgePartition,
    "knowledge_entry.state": KnowledgeState,
    "knowledge_review_decision.decision": ReviewDecision,
    "asset_revision.assertion_basis": AssertionBasis,
    "knowledge_candidate_change.change_kind": CandidateChangeKind,
    "knowledge_revision_source_role.role": EvidenceRole,
    "source_state.state": SourceState,
    "knowledge_summary_input.role": SummaryInputRole,
    "knowledge_summary_input.entry_state": KnowledgeState,
}

_ENUM_CHECK_PATTERN: Final = re.compile(
    r"CHECK\s*\(\s*(?P<column>\w+)\s+IN\s*\((?P<values>[^)]*)\)\s*\)",
    re.IGNORECASE | re.DOTALL,
)
_QUOTED_VALUE_PATTERN: Final = re.compile(r"'([^']*)'")
# 从语句中定位所属表：CREATE TABLE name 或 ALTER TABLE name。
_TABLE_PATTERN: Final = re.compile(
    r"\b(?:CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|ALTER\s+TABLE)\s+(?P<table>\w+)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Migration:
    """一个不可变的迁移版本。"""

    version: int
    name: str
    statements: tuple[str, ...]
    # 可选的**前置校验**：在建表／建索引之前检查历史数据是否满足新约束。
    #
    # 存在的理由：新约束可能让**旧数据**变得非法（例如「同一修订至多一条裁定」，
    # 而更早的版本允许并发留下两条）。若不预检，冲突会表现为裸
    # ``sqlite3.IntegrityError``，既不是本项目的分类错误，也让调用方看到 traceback。
    # 预检把它变成可预期的 ``STORAGE_FAILED``／退出码 3，并明确指出冲突位置。
    #
    # 预检**只读**：它报告冲突并拒绝升级，不删改任何证据行；如何取舍由人决定。
    # 不参与 :meth:`checksum`（校验和只覆盖 name 与 statements），因此给既有迁移
    # 补预检不会让已应用版本被误判为「内容被改写」。
    precheck: Callable[[sqlite3.Connection], None] | None = None

    def checksum(self) -> str:
        """计算迁移内容校验和，用于发现已应用版本被改写。"""
        payload = "\n".join((self.name, *self.statements)).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


# 第五个版本：批量导入的持久化状态（S1-02.3）。
#
# 设计要点：
# - **批次先持久化再执行**：先写批次与每一项的稳定写请求（幂等键 + 载荷指纹），
#   再逐项调用 WriteCoordinator。中断后据此按**原幂等键与相同载荷**重放，取得
#   已有结果并补记清单完成状态——不生成新键、不产生新源版本。
# - **清单与业务写入同库**：清单状态是正式记录的一部分，不是旁挂文件；备份恢复
#   因此能一致地带上它。
# - **受限正文不进普通清单**：受限项只存必要元信息（原因与来源定位），正文仍在
#   受控原文存储里，由权限决定是否可读。
_V5_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE import_batch (
        batch_id        TEXT NOT NULL PRIMARY KEY,
        started_at      TEXT NOT NULL,
        selection_roots TEXT NOT NULL,
        state           TEXT NOT NULL
            CHECK (state IN ('running', 'completed', 'aborted')),
        -- 受信主体：恢复时复核，避免他人接着续跑别人的批次。
        subject_id      TEXT NOT NULL,
        -- 清点时的总条目数，用于对账（各分类之和必须等于它）。
        scanned_total   INTEGER NOT NULL CHECK (scanned_total >= 0),
        note            TEXT
    ) STRICT
    """,
    """
    CREATE TABLE import_batch_item (
        batch_id        TEXT NOT NULL,
        item_index      INTEGER NOT NULL CHECK (item_index >= 0),
        locator         TEXT NOT NULL,
        display_name    TEXT NOT NULL,
        source_format   TEXT NOT NULL,
        derivation      TEXT NOT NULL,
        -- 清点时的文件快照指纹：续跑前据此复核来源是否已变化。
        snapshot_fingerprint TEXT NOT NULL,
        byte_size       INTEGER NOT NULL CHECK (byte_size >= 0),
        outcome         TEXT NOT NULL
            CHECK (outcome IN ('imported', 'restricted', 'needs_review',
                               'unsupported', 'failed', 'pending')),
        failure         TEXT,
        review_reason   TEXT,
        -- 稳定写请求：幂等键三段与载荷指纹，用于中断后按原键重放。
        idempotency_key TEXT,
        payload_fingerprint TEXT,
        -- 完成后指向已登记来源版本；未处理时为 NULL。
        registered_source_id TEXT,
        registered_source_version INTEGER,
        detail          TEXT,
        PRIMARY KEY (batch_id, item_index),
        FOREIGN KEY (batch_id) REFERENCES import_batch(batch_id)
    ) STRICT
    """,
    # 稳定写请求必须唯一：同一批次内同一个幂等键只能对应一项，否则重放会写错对象。
    """
    CREATE UNIQUE INDEX ux_import_item_idempotency
    ON import_batch_item(batch_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL
    """,
    "CREATE INDEX idx_import_item_outcome ON import_batch_item(batch_id, outcome)",
    # 来源身份映射：把「可核对的声明标识」解析到已登记来源，供跨批次识别同源同版本。
    """
    CREATE TABLE source_identity (
        identity_kind   TEXT NOT NULL CHECK (identity_kind IN ('declared_id', 'locator')),
        identity_value  TEXT NOT NULL,
        source_id       TEXT NOT NULL,
        source_version  INTEGER NOT NULL CHECK (source_version > 0),
        recorded_at     TEXT NOT NULL,
        PRIMARY KEY (identity_kind, identity_value),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    # 必须保留项定位：关联到确切的源版本，使 S1-03/08 能回到原文位置。
    """
    CREATE TABLE must_keep_item (
        source_id       TEXT NOT NULL,
        source_version  INTEGER NOT NULL CHECK (source_version > 0),
        marker          TEXT NOT NULL,
        excerpt         TEXT NOT NULL,
        char_offset     INTEGER NOT NULL CHECK (char_offset >= 0),
        origin          TEXT NOT NULL CHECK (origin IN ('user_direct', 'ai_relayed')),
        recorded_at     TEXT NOT NULL,
        PRIMARY KEY (source_id, source_version, char_offset, marker),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
)

# 第六个版本：批次接入身份与条目规则、受限原文受控暂存、误报纠正留痕（S1-02.3 复核）。
#
# 三处缺口（均由复核发现）与对应的结构：
# 1. **批次丢弃上游引用**：清点已提取到上游线索，清单却没有列可存，于是「缺失来源
#    的总结」被当成普通材料直接导入。新增 ``upstream_references``。
# 2. **聚合条目映射无落点**：条目身份与重排需要按源版本留存映射结果。新增
#    ``aggregate_entry``（条目身份 + 位置 + 是否待裁定）。
# 3. **受限原文无受控暂存**：命中后只标清单，原输入一改就取不回当时的受限内容。
#    新增 ``restricted_source``：仍**不进入普通来源表**，独立受控保存，可回收。
# 4. **误报无法纠正**：新增 ``screening_decision``，记录人工设限/解除及其审计依据。
_V6_STATEMENTS: Final[tuple[str, ...]] = (
    # 上游引用按 JSON 数组存储：顺序无意义，且避免分隔符歧义。
    "ALTER TABLE import_batch_item ADD COLUMN upstream_references TEXT",
    # 聚合条目映射：同一来源版本内按条目身份键记录，重排后位置更新而身份不变。
    """
    CREATE TABLE aggregate_entry (
        source_id       TEXT NOT NULL,
        source_version  INTEGER NOT NULL CHECK (source_version > 0),
        entry_key       TEXT NOT NULL,
        title           TEXT NOT NULL,
        char_offset     INTEGER NOT NULL CHECK (char_offset >= 0),
        byte_size       INTEGER NOT NULL CHECK (byte_size >= 0),
        basis           TEXT NOT NULL CHECK (basis IN ('declared_id', 'content', 'unknown')),
        -- 身份无法确定（例如条目身份键重复）时非空，表示留待裁定。
        review_reason   TEXT,
        recorded_at     TEXT NOT NULL,
        PRIMARY KEY (source_id, source_version, entry_key),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    # 受限原文**受控暂存**：独立于普通来源，正文仍按内容寻址保存，可回收。
    # 单独成表而不是塞进 source，是为了让「受限内容不进入普通清单」在结构上成立：
    # 普通读取路径查 source / source_text，不会顺带看到受限正文。
    """
    CREATE TABLE restricted_source (
        restricted_id   TEXT NOT NULL PRIMARY KEY,
        batch_id        TEXT,
        locator         TEXT NOT NULL,
        display_name    TEXT NOT NULL,
        content_fingerprint TEXT NOT NULL CHECK (length(content_fingerprint) = 64),
        locator_stored  TEXT NOT NULL,
        byte_size       INTEGER NOT NULL CHECK (byte_size >= 0),
        reasons         TEXT NOT NULL,
        detected_at     TEXT NOT NULL,
        -- 人工解除后置 1；原文仍保留以便追溯当时的判定依据。
        released        INTEGER NOT NULL DEFAULT 0 CHECK (released IN (0, 1)),
        FOREIGN KEY (batch_id) REFERENCES import_batch(batch_id)
    ) STRICT
    """,
    "CREATE INDEX idx_restricted_batch ON restricted_source(batch_id, released)",
    # 人工筛查决定：设限与解除都留痕，且记录依据（命中原因或解除理由）。
    """
    CREATE TABLE screening_decision (
        decision_id     TEXT NOT NULL PRIMARY KEY,
        restricted_id   TEXT NOT NULL,
        decision        TEXT NOT NULL CHECK (decision IN ('restrict', 'release')),
        reason          TEXT NOT NULL,
        decided_at      TEXT NOT NULL,
        subject_id      TEXT NOT NULL,
        FOREIGN KEY (restricted_id) REFERENCES restricted_source(restricted_id)
    ) STRICT
    """,
    "CREATE INDEX idx_screening_restricted ON screening_decision(restricted_id, decided_at)",
)

# 第七个版本：受限跨批次关联、备份覆盖的受限正文、条目定位去重、人工设限（复核第二轮）。
#
# 四处缺口与对应结构：
# 1. **跨批次受限项丢关联**：``restricted_source.batch_id`` 只有一个列，同一份受限
#    文件在第二批再次命中时，记录已存在便不再关联第二批，于是「本批受限 1 项、列表
#    为空」。新增 ``restricted_batch`` 链接表，逐批记录，历史批次也保留。
# 2. **重复条目定位被覆盖**：``aggregate_entry`` 主键含 entry_key，两处完全相同的条目
#    被 ``INSERT OR REPLACE`` 压成一行，只留最后一处位置。改为主键含 ``char_offset``：
#    同一身份键的多处出现各自成行，位置不再丢失，歧义由 ``review_reason`` 标出。
# 3. **人工设限普通材料**：受限表增加可选的 ``source_id``/``source_version``，使
#    「把一份已导入的普通材料人工设为受限」也有落点，而不只有规则命中的暂存。
_V7_STATEMENTS: Final[tuple[str, ...]] = (
    # ① 受限项与批次的关联改为多对多：同一份受限内容可能在多个批次里被再次遇到。
    """
    CREATE TABLE restricted_batch (
        restricted_id   TEXT NOT NULL,
        batch_id        TEXT NOT NULL,
        encountered_at  TEXT NOT NULL,
        PRIMARY KEY (restricted_id, batch_id),
        FOREIGN KEY (restricted_id) REFERENCES restricted_source(restricted_id),
        FOREIGN KEY (batch_id) REFERENCES import_batch(batch_id)
    ) STRICT
    """,
    # 把既有记录的批次关联迁进链接表，历史数据不丢。
    """
    INSERT OR IGNORE INTO restricted_batch (restricted_id, batch_id, encountered_at)
    SELECT restricted_id, batch_id, detected_at FROM restricted_source
    WHERE batch_id IS NOT NULL
    """,
    "CREATE INDEX idx_restricted_batch_batch ON restricted_batch(batch_id)",
    # ③ 人工设限已导入材料：记录它指向的来源版本。
    "ALTER TABLE restricted_source ADD COLUMN source_id TEXT",
    "ALTER TABLE restricted_source ADD COLUMN source_version INTEGER",
    # ② 重建 aggregate_entry，主键含位置，使同一身份键的每处出现都保留。
    "ALTER TABLE aggregate_entry RENAME TO aggregate_entry_v6",
    """
    CREATE TABLE aggregate_entry (
        source_id       TEXT NOT NULL,
        source_version  INTEGER NOT NULL CHECK (source_version > 0),
        char_offset     INTEGER NOT NULL CHECK (char_offset >= 0),
        entry_key       TEXT NOT NULL,
        title           TEXT NOT NULL,
        byte_size       INTEGER NOT NULL CHECK (byte_size >= 0),
        basis           TEXT NOT NULL CHECK (basis IN ('declared_id', 'content', 'unknown')),
        -- 去掉标题行后的正文指纹：判定「只改标题」与「正文被纠正」的依据。
        body_fingerprint TEXT NOT NULL,
        -- 身份无法确定或正文相对上一版被改写时非空，表示留待裁定。
        review_reason   TEXT,
        -- 正文被改写时指向上一版对应条目的身份键，使新旧条目可追溯关联。
        supersedes_key  TEXT,
        recorded_at     TEXT NOT NULL,
        PRIMARY KEY (source_id, source_version, char_offset),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    """
    INSERT INTO aggregate_entry (source_id, source_version, char_offset, entry_key, title,
                                 byte_size, basis, body_fingerprint, review_reason, recorded_at)
    SELECT source_id, source_version, char_offset, entry_key, title, byte_size, basis,
           entry_key, review_reason, recorded_at
    FROM aggregate_entry_v6
    """,
    "DROP TABLE aggregate_entry_v6",
    "CREATE INDEX idx_aggregate_entry_key ON aggregate_entry(source_id, entry_key)",
)

_V8_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE schedule_input (
        input_id TEXT PRIMARY KEY NOT NULL,
        input_text TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        model TEXT,
        prompt_tokens INTEGER CHECK (prompt_tokens IS NULL OR prompt_tokens >= 0),
        completion_tokens INTEGER CHECK (completion_tokens IS NULL OR completion_tokens >= 0),
        error TEXT
    ) STRICT
    """,
    """
    CREATE TABLE schedule_entry (
        entry_id TEXT PRIMARY KEY NOT NULL,
        input_id TEXT NOT NULL REFERENCES schedule_input(input_id),
        revision INTEGER NOT NULL CHECK (revision > 0),
        created_at TEXT NOT NULL,
        payload TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE schedule_event (
        sequence INTEGER PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE,
        action TEXT NOT NULL,
        request TEXT NOT NULL,
        detail TEXT NOT NULL,
        occurred_at TEXT NOT NULL
    ) STRICT
    """,
)

_V9_STATEMENTS: Final[tuple[str, ...]] = (
    "ALTER TABLE schedule_input ADD COLUMN conversation_id TEXT NOT NULL DEFAULT 'default'",
    "ALTER TABLE schedule_input ADD COLUMN received_at_local TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE schedule_input ADD COLUMN reply TEXT NOT NULL DEFAULT ''",
    "CREATE TABLE tag (name TEXT PRIMARY KEY NOT NULL) STRICT",
    """
    CREATE TABLE schedule_input_source (
        input_id TEXT PRIMARY KEY NOT NULL REFERENCES schedule_input(input_id),
        source_id TEXT NOT NULL,
        source_version INTEGER NOT NULL,
        FOREIGN KEY (source_id, source_version) REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    """
    CREATE TABLE memo_tag (
        source_id TEXT NOT NULL,
        source_version INTEGER NOT NULL,
        tag TEXT NOT NULL REFERENCES tag(name),
        PRIMARY KEY (source_id, source_version, tag),
        FOREIGN KEY (source_id, source_version) REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    """
    CREATE TABLE skill_revision_metadata (
        asset_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        title TEXT NOT NULL,
        PRIMARY KEY (asset_id, revision),
        FOREIGN KEY (asset_id, revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    """
    CREATE TABLE skill_tag (
        asset_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        tag TEXT NOT NULL REFERENCES tag(name),
        PRIMARY KEY (asset_id, revision, tag),
        FOREIGN KEY (asset_id, revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
)

_V10_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE desktop_preference (
        preference_id TEXT PRIMARY KEY NOT NULL CHECK (preference_id = 'desktop'),
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
)

# 第十一个版本：共享知识库的分区、索引元信息与待审裁定（节点二）。
#
# 四处结构，与既有 asset/asset_revision 分层配合，不复制版本机制：
# 1. ``knowledge_entry``：条目的**显式分区**与生命周期状态。分区刻意做成独立字段
#    而不是标签——标签只辅助查找，写错标签不应让条目掉出分区（任务书 §节点二）。
#    状态是「停用」的落点：停用后简介与索引都不再引用，但修订与正文仍可回查。
# 2. ``knowledge_revision_metadata``：标题与短摘要**随修订留存**。摘要若挂在条目上，
#    更正正文后摘要会变成旧的；挂在修订上则随修订一起接受审核，不会出现错配。
# 3. ``knowledge_revision_tag``：复用既有 ``tag`` 字典，与 memo_tag/skill_tag 同形。
# 4. ``knowledge_review_decision``：人工裁定留痕。**批准不在此改状态**，而是另写一个
#    正式修订使其成为 current；本表只记录「谁在何时依据什么裁定了哪个修订」，
#    因此裁定被拒时待审修订仍在，可回查为何未通过。
_V11_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE knowledge_entry (
        asset_id   TEXT NOT NULL PRIMARY KEY,
        partition  TEXT NOT NULL CHECK (partition IN ('personal', 'general')),
        state      TEXT NOT NULL CHECK (state IN ('active', 'retired')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (asset_id) REFERENCES asset(asset_id)
    ) STRICT
    """,
    """
    CREATE TABLE knowledge_revision_metadata (
        asset_id TEXT    NOT NULL,
        revision INTEGER NOT NULL CHECK (revision > 0),
        title    TEXT    NOT NULL,
        summary  TEXT    NOT NULL,
        PRIMARY KEY (asset_id, revision),
        FOREIGN KEY (asset_id, revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    """
    CREATE TABLE knowledge_revision_tag (
        asset_id TEXT    NOT NULL,
        revision INTEGER NOT NULL CHECK (revision > 0),
        tag      TEXT    NOT NULL REFERENCES tag(name),
        PRIMARY KEY (asset_id, revision, tag),
        FOREIGN KEY (asset_id, revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    """
    CREATE TABLE knowledge_review_decision (
        decision_id TEXT    NOT NULL PRIMARY KEY,
        asset_id    TEXT    NOT NULL,
        revision    INTEGER NOT NULL CHECK (revision > 0),
        decision    TEXT    NOT NULL CHECK (decision IN ('approved', 'rejected')),
        reason      TEXT    NOT NULL,
        decided_at  TEXT    NOT NULL,
        subject_id  TEXT    NOT NULL,
        FOREIGN KEY (asset_id, revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    # 索引查询按（状态、分区）过滤后按时间倒序取页；没有这个索引，规模上升后
    # 每一次索引查询都会退化为全表扫描。
    "CREATE INDEX idx_knowledge_entry_state_partition ON knowledge_entry(state, partition)",
    # 待审列表要按资产找最新修订，并判断该修订是否已被裁定。
    "CREATE INDEX idx_knowledge_review_asset ON knowledge_review_decision(asset_id, revision)",
)

# 第十二个版本：把「同一修订只能被裁定一次」变成**数据库不变量**。
#
# 原因（Codex 复核 S3，P1）：裁定资格原先只在事务外查询，两个并发裁定可以各自读到
# 「尚未裁定」然后都提交，同一修订同时留下批准与驳回记录。应用层无法只靠「提交前
# 复核」防住这种交错——事务外读取与写入之间存在窗口。加唯一约束后，第二个提交在
# 数据库层面被拒绝，交错不再可能；应用层再把该约束错误转成可读的冲突。
#
# 复用的是既有 SQLite 表重建做法（v4 重建 audit_event）：SQLite 不能直接给已有表加
# UNIQUE 约束，只能重建。这里用唯一索引达到同样效果且不必搬移数据，代价更低。
_V12_STATEMENTS: Final[tuple[str, ...]] = (
    # 一个 (asset_id, revision) 至多一条裁定记录。部分唯一索引不需要：裁定记录从不为
    # NULL，因此直接建唯一索引即可，比重建表更小且不触碰既有行。
    "CREATE UNIQUE INDEX ux_knowledge_review_one_decision "
    "ON knowledge_review_decision(asset_id, revision)",
)

# 第十三个版本：完整候选、证据角色与来源失效（交付一「可靠的记忆更新与来源追溯」）。
#
# 四处结构，对应四项此前只存在于约定、无法核对的能力：
# 1. ``asset_revision.assertion_basis``：**谁在说这句话**（用户决定／作者声明／AI 推断／
#    修复方自测／独立验证）。原先只有 ``verification_state``（有没有验证），因此
#    「修复方自测通过」与「独立验收通过」在数据上无法区分，容易被表述成后者
#    （验收 V07、V15）。既有行一律取 ``unknown``：本字段引入之前确实没有记录过主张方，
#    补一个具体取值就是伪造当时没有的信息（docs/PYTHON_STYLE.md 第 3 节）。
# 2. ``verification_scope``：验证覆盖到什么范围／什么环境。与 ``unknown`` 的语义一致，
#    没有记录时为 NULL，不写成空串冒充「已验证但范围为空」。
# 3. ``knowledge_candidate_change``：候选相对正式全文的**逐条差异及依据**。没有它，
#    「本次改了什么、为什么改」只存在于调用方的对话里，库内无法复核；有了它，
#    删除类改动必须有依据才写得进来（验收 V27、V28）。
# 4. ``knowledge_revision_source_role``：一条来源在某次修订里的**证据角色**。区分
#    「本条正文自身存档」与直接材料／AI 派生总结／未解析派生，才能做到「不虚增独立
#    证据、不把正文存档当未取得的原始对话」（验收 V02）。外键指向既有的
#    ``asset_revision_source``，因此角色只能是**已经关联到该修订**的来源，不产生
#    第二份来源关系。
# 5. ``source_state``：来源版本的失效状态。来源被更正、撤回或定位不可解析时置
#    ``invalidated``：历史定位与原文全部保留，但依赖它的知识不再作为当前有效依据被
#    自动引用（验收 V08、V11）。没有记录即视为 active，因此只有真正失效过的来源才占行。
_V13_STATEMENTS: Final[tuple[str, ...]] = (
    "ALTER TABLE asset_revision ADD COLUMN assertion_basis TEXT NOT NULL DEFAULT 'unknown' "
    "CHECK (assertion_basis IN ('unknown', 'user_direct', 'author', 'ai_inference', "
    "'fixer_selftest', 'independent'))",
    "ALTER TABLE asset_revision ADD COLUMN verification_scope TEXT",
    """
    CREATE TABLE knowledge_candidate_change (
        asset_id    TEXT    NOT NULL,
        revision    INTEGER NOT NULL CHECK (revision > 0),
        ordinal     INTEGER NOT NULL CHECK (ordinal > 0),
        change_kind TEXT    NOT NULL CHECK (change_kind IN ('added', 'modified', 'removed', 'retained')),
        anchor      TEXT    NOT NULL,
        replacement TEXT    NOT NULL,
        basis       TEXT    NOT NULL CHECK (length(basis) > 0),
        recorded_at TEXT    NOT NULL,
        PRIMARY KEY (asset_id, revision, ordinal),
        FOREIGN KEY (asset_id, revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    """
    CREATE TABLE knowledge_revision_source_role (
        asset_id       TEXT    NOT NULL,
        revision       INTEGER NOT NULL CHECK (revision > 0),
        source_id      TEXT    NOT NULL,
        source_version INTEGER NOT NULL CHECK (source_version > 0),
        role           TEXT    NOT NULL CHECK (role IN ('self_archive', 'primary', 'summary', 'unresolved', 'supporting')),
        note           TEXT,
        recorded_at    TEXT    NOT NULL,
        PRIMARY KEY (asset_id, revision, source_id, source_version),
        FOREIGN KEY (asset_id, revision, source_id, source_version)
            REFERENCES asset_revision_source(asset_id, revision, source_id, source_version)
    ) STRICT
    """,
    """
    CREATE TABLE source_state (
        source_id      TEXT    NOT NULL,
        source_version INTEGER NOT NULL CHECK (source_version > 0),
        state          TEXT    NOT NULL CHECK (state IN ('active', 'invalidated')),
        reason         TEXT    NOT NULL CHECK (length(reason) > 0),
        changed_at     TEXT    NOT NULL,
        subject_id     TEXT    NOT NULL,
        PRIMARY KEY (source_id, source_version),
        FOREIGN KEY (source_id, source_version) REFERENCES source(source_id, source_version)
    ) STRICT
    """,
)


def _precheck_no_duplicate_review_decisions(connection: sqlite3.Connection) -> None:
    """建唯一索引前，检查是否已有同一修订的多条裁定。

    更早的版本无法阻止并发留下两条相反裁定（S3）；那些库升级时若直接建唯一索引，
    会抛裸 ``sqlite3.IntegrityError``。这里**只读**地找出全部冲突并拒绝升级：

    - 转成 ``StorageFailedError``，因此入口返回退出码 3 而不是 traceback。
    - 报告**具体是哪些** ``asset_id``／``revision`` 冲突以及各有几条，使人工能直接定位。
    - **不自动删除任何一条**：历史裁定是证据，取舍需要人判断（规范：不得静默改数据）。
    - 事务尚未开始，因此库保持原状（schema 版本不变、索引未创建、证据行完好）。

    表不存在时直接返回：从更早版本（v11 之前）升级时该表由本迁移之前的语句创建，
    此处无需检查。
    """
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'knowledge_review_decision'"
    ).fetchone()
    if exists is None:
        return
    conflicts = connection.execute(
        "SELECT asset_id, revision, COUNT(*) AS decisions "
        "FROM knowledge_review_decision GROUP BY asset_id, revision "
        "HAVING COUNT(*) > 1 ORDER BY asset_id ASC, revision ASC"
    ).fetchall()
    if not conflicts:
        return
    described = ", ".join(f"{row[0]}:r{row[1]}（{row[2]} 条）" for row in conflicts)
    raise StorageFailedError(
        "cannot enforce one review decision per knowledge revision: "
        f"existing duplicates at {described}. "
        "These rows were produced by an older version that allowed concurrent "
        "opposing decisions. No data was changed; resolve them manually "
        "(keep one decision per revision) and retry."
    )


# 第十四个版本：候选保留其正式基础，来源引用按确切字符区间定位。
# 既有候选的正式基础未知，保留 NULL，不以最近候选号补造正式基础。
_V14_STATEMENTS: Final[tuple[str, ...]] = (
    "ALTER TABLE asset_revision ADD COLUMN formal_base_revision INTEGER "
    "CHECK (formal_base_revision IS NULL OR formal_base_revision > 0)",
    """
    CREATE TABLE knowledge_revision_citation (
        asset_id       TEXT    NOT NULL,
        revision       INTEGER NOT NULL CHECK (revision > 0),
        ordinal        INTEGER NOT NULL CHECK (ordinal > 0),
        source_id      TEXT    NOT NULL,
        source_version INTEGER NOT NULL CHECK (source_version > 0),
        statement_start INTEGER NOT NULL CHECK (statement_start >= 0),
        statement_end   INTEGER NOT NULL CHECK (statement_end > statement_start),
        source_start    INTEGER NOT NULL CHECK (source_start >= 0),
        source_end      INTEGER NOT NULL CHECK (source_end > source_start),
        PRIMARY KEY (asset_id, revision, ordinal),
        FOREIGN KEY (asset_id, revision, source_id, source_version)
            REFERENCES asset_revision_source(asset_id, revision, source_id, source_version)
    ) STRICT
    """,
)


# 第十五个版本：材料提及事件的时间与事件发生、系统入库时间独立。
# 旧材料缺少提及时间时保持 NULL，不用入库时间补造。
_V15_STATEMENTS: Final[tuple[str, ...]] = ("ALTER TABLE source ADD COLUMN mentioned_at TEXT",)


# 摘要仍是知识修订；定义、处理进度和依赖与每次正式或待审正文一起留存。
_V16_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE knowledge_summary_definition (
        summary_id          TEXT NOT NULL,
        definition_revision INTEGER NOT NULL CHECK (definition_revision > 0),
        question_version    INTEGER NOT NULL CHECK (question_version > 0),
        scope_version       INTEGER NOT NULL CHECK (scope_version > 0),
        question            TEXT NOT NULL CHECK (length(trim(question)) > 0),
        scope_json          TEXT NOT NULL,
        extractor_version   TEXT NOT NULL,
        created_at          TEXT NOT NULL,
        PRIMARY KEY (summary_id, definition_revision)
    ) STRICT
    """,
    """
    CREATE TABLE knowledge_summary_revision (
        summary_id          TEXT NOT NULL,
        revision            INTEGER NOT NULL CHECK (revision > 0),
        definition_revision INTEGER NOT NULL CHECK (definition_revision > 0),
        completed_at        TEXT NOT NULL,
        processed_data_sequence INTEGER NOT NULL CHECK (processed_data_sequence >= 0),
        input_fingerprint   TEXT NOT NULL CHECK (length(input_fingerprint) = 64),
        warnings_json       TEXT NOT NULL,
        PRIMARY KEY (summary_id, revision),
        FOREIGN KEY (summary_id, revision) REFERENCES asset_revision(asset_id, revision),
        FOREIGN KEY (summary_id, definition_revision)
            REFERENCES knowledge_summary_definition(summary_id, definition_revision)
    ) STRICT
    """,
    """
    CREATE TABLE knowledge_summary_input (
        summary_id       TEXT NOT NULL,
        revision         INTEGER NOT NULL CHECK (revision > 0),
        input_asset_id   TEXT NOT NULL,
        input_revision   INTEGER NOT NULL CHECK (input_revision > 0),
        role             TEXT NOT NULL CHECK (role IN ('project_book', 'task_plan', 'verification')),
        entry_state      TEXT NOT NULL CHECK (entry_state IN ('active', 'retired')),
        evidence_valid   INTEGER NOT NULL CHECK (evidence_valid IN (0, 1)),
        data_sequence    INTEGER NOT NULL CHECK (data_sequence >= 0),
        source_signature TEXT NOT NULL CHECK (length(source_signature) = 64),
        used_in_body     INTEGER NOT NULL CHECK (used_in_body IN (0, 1)),
        PRIMARY KEY (summary_id, revision, input_asset_id),
        FOREIGN KEY (summary_id, revision)
            REFERENCES knowledge_summary_revision(summary_id, revision),
        FOREIGN KEY (input_asset_id, input_revision) REFERENCES asset_revision(asset_id, revision)
    ) STRICT
    """,
    "CREATE INDEX idx_knowledge_summary_input_asset ON knowledge_summary_input(input_asset_id, input_revision)",
)


# 第十七个版本：汇编材料等多来源派生内容需要登记**多个**支持输入。
#
# ``source.derived_from_source_id`` 只允许单上游。用它表达「汇编材料用了七条记录」会
# 被迫任选一个父项代表全部（把其余六条丢掉）或为每条关联复制一份正文（制造副本）。
# 因此追加一张纯关系表补齐表达能力：它只记录「这份材料派生自哪些上游版本」，
# 不复制任何正文，也不改变 ``derived_from`` 既有单链语义。
_V17_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE source_upstream (
        source_id        TEXT    NOT NULL,
        source_version   INTEGER NOT NULL CHECK (source_version > 0),
        parent_source_id TEXT    NOT NULL,
        parent_source_version INTEGER NOT NULL CHECK (parent_source_version > 0),
        -- 逐项核对结论或未解析原因：关系本身是「查得到」，note 说明「核到什么程度」。
        note             TEXT,
        recorded_at      TEXT    NOT NULL,
        PRIMARY KEY (source_id, source_version, parent_source_id, parent_source_version),
        FOREIGN KEY (source_id, source_version)
            REFERENCES source(source_id, source_version),
        -- 父列名必须写成 source 的**实际列名**：SQLite 按列名（而不是位置）解析
        -- REFERENCES 的父列，写成 parent_source_id 会得到「foreign key mismatch」，
        -- 且该错误只在 PRAGMA foreign_key_check 或写入时才暴露。
        FOREIGN KEY (parent_source_id, parent_source_version)
            REFERENCES source(source_id, source_version)
    ) STRICT
    """,
    "CREATE INDEX idx_source_upstream_parent "
    "ON source_upstream(parent_source_id, parent_source_version)",
)


MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(version=1, name="s1-01.2 core storage tables", statements=_V1_STATEMENTS),
    Migration(
        version=2,
        name="s1-01.2 record schema_version and knowledge semantics",
        statements=_V2_STATEMENTS,
    ),
    Migration(
        version=3,
        name="s1-01.3 monotonic audit event sequence",
        statements=_V3_STATEMENTS,
    ),
    Migration(
        version=4,
        name="s1-01.3 require audit event sequence",
        statements=_V4_STATEMENTS,
    ),
    Migration(
        version=5,
        name="s1-02.3 import batches, identities and must-keep markers",
        statements=_V5_STATEMENTS,
    ),
    Migration(
        version=6,
        name="s1-02.3 upstream references, aggregate entries and restricted staging",
        statements=_V6_STATEMENTS,
    ),
    Migration(
        version=7,
        name="s1-02.3 restricted batch links, entry offsets and manual restriction",
        statements=_V7_STATEMENTS,
    ),
    Migration(version=8, name="desktop scheduler", statements=_V8_STATEMENTS),
    Migration(version=9, name="conversation and tagged catalog", statements=_V9_STATEMENTS),
    Migration(
        version=10,
        name="desktop preferences and schedule time constraints",
        statements=_V10_STATEMENTS,
    ),
    Migration(
        version=11,
        name="shared knowledge partitions, revision metadata and review decisions",
        statements=_V11_STATEMENTS,
    ),
    Migration(
        version=12,
        name="one review decision per knowledge revision",
        statements=_V12_STATEMENTS,
        precheck=_precheck_no_duplicate_review_decisions,
    ),
    Migration(
        version=13,
        name="knowledge candidate changes, evidence roles and source invalidation",
        statements=_V13_STATEMENTS,
    ),
    Migration(
        version=14,
        name="knowledge formal bases and exact source citations",
        statements=_V14_STATEMENTS,
    ),
    Migration(
        version=15,
        name="source mention time separate from event and import times",
        statements=_V15_STATEMENTS,
    ),
    Migration(
        version=16,
        name="project summary definitions, dependencies and atomic processing progress",
        statements=_V16_STATEMENTS,
    ),
    Migration(
        version=17,
        name="multiple declared upstream sources for compiled materials",
        statements=_V17_STATEMENTS,
    ),
)

LATEST_SCHEMA_VERSION: Final = MIGRATIONS[-1].version


def enum_values_from_ddl() -> dict[str, tuple[str, ...]]:
    """从迁移语句的真实 DDL 中解析 ``CHECK (col IN (...))`` 的取值集合。

    解析 DDL 而不是复用领域枚举，测试才能发现「DDL 少写/写错枚举取值」这类漂移；
    若两边都从同一个枚举生成，断言会退化为恒真。
    """
    found: dict[str, tuple[str, ...]] = {}
    for migration in MIGRATIONS:
        for statement in migration.statements:
            table_match = _TABLE_PATTERN.search(statement)
            if table_match is None:
                continue
            table = table_match.group("table")
            for match in _ENUM_CHECK_PATTERN.finditer(statement):
                column = match.group("column")
                values = tuple(_QUOTED_VALUE_PATTERN.findall(match.group("values")))
                if values:
                    found[f"{table}.{column}"] = values
    return found


def expected_enum_columns() -> dict[str, type[StrEnum]]:
    """声明应当带有枚举 CHECK 的列及其对应领域枚举，供测试核对覆盖完整。"""
    return dict(_ENUM_CHECK_COLUMNS)


def _ensure_migrations_table(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA_MIGRATIONS_DDL)


def read_schema_version(connection: sqlite3.Connection) -> int:
    """读取当前 schema 版本（``PRAGMA user_version``）。"""
    row = connection.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def read_applied_migrations(connection: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    """读取已应用迁移：``版本 -> (名称, 校验和)``。"""
    _ensure_migrations_table(connection)
    rows = connection.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()
    return {int(row[0]): (str(row[1]), str(row[2])) for row in rows}


def verify_consistency(connection: sqlite3.Connection) -> None:
    """核对数据库自身一致性：版本吻合、迁移历史连续、迁移未被改写、必需对象齐全。

    读取/检查路径也必须调用它，否则被外部改动或结构被删减的库会被当成正常状态
    （规范 §3：schema 变化提供版本化迁移及验证）。发现不一致时明确报错，
    不做猜测性修复，也不以重建对象代替数据恢复。
    """
    applied = read_applied_migrations(connection)
    reported = read_schema_version(connection)
    _verify_consistency(connection, applied, reported)
    # 按数据库自身声明的版本校验结构，而不是按代码里的最新版本。
    _verify_required_objects(connection, version=reported)


def _verify_required_objects(connection: sqlite3.Connection, *, version: int) -> None:
    """确认 `version` 及之前所有迁移建立的表与列都还在。

    只校验到目标版本为止：迁移到 v1 的数据库本来就不该有 v2 才引入的对象，
    拿最新版本的结构去比对会把正常状态误报为「缺表」。

    校验和只保护「迁移文本未被改写」，不能发现有人直接 DROP/ALTER 过库结构；
    因此额外比对必需对象清单。
    """
    expected = required_objects(version=version)
    present_tables = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    missing_tables = sorted(name for name in expected if name not in present_tables)
    if missing_tables:
        raise StorageFailedError(f"database is missing required tables: {missing_tables}")

    for table, columns in expected.items():
        present_columns = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        missing_columns = sorted(column for column in columns if column not in present_columns)
        if missing_columns:
            raise StorageFailedError(
                f"database table {table} is missing required columns: {missing_columns}"
            )

    # 索引同样承载不变量（唯一约束、历史排序），被删掉必须能被发现，
    # 否则「每资产至多一个 current」、「序号唯一」等保证会静默失效。
    present_indexes = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    missing_indexes = sorted(
        name for name in required_indexes(version=version) if name not in present_indexes
    )
    if missing_indexes:
        raise StorageFailedError(f"database is missing required indexes: {missing_indexes}")


_CREATE_INDEX_PATTERN: Final = re.compile(
    r"CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>\w+)",
    re.IGNORECASE,
)
_DROP_INDEX_PATTERN: Final = re.compile(
    r"DROP\s+INDEX\s+(?:IF\s+EXISTS\s+)?(?P<name>\w+)",
    re.IGNORECASE,
)


def required_indexes(*, version: int = LATEST_SCHEMA_VERSION) -> tuple[str, ...]:
    """从不超过 ``version`` 的迁移定义推导应当存在的索引名。

    按迁移顺序累计并扣除被删除的索引：v4 重建审计表时移除了旧索引，若不扣除就会
    把已删除的索引误列为「必需」，使正常数据库被判为缺失。
    """
    if version < 1 or version > LATEST_SCHEMA_VERSION:
        raise StorageFailedError(f"unknown schema version for index derivation: {version}")
    names: set[str] = set()
    for migration in MIGRATIONS:
        if migration.version > version:
            continue
        for statement in migration.statements:
            match = _CREATE_INDEX_PATTERN.search(statement)
            if match is not None:
                names.add(match.group("name"))
                continue
            dropped = _DROP_INDEX_PATTERN.search(statement)
            if dropped is not None:
                names.discard(dropped.group("name"))
    return tuple(sorted(names))


_CREATE_TABLE_PATTERN: Final = re.compile(
    r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+(?P<table>\w+)\s*\((?P<body>.*)\)\s*STRICT",
    re.IGNORECASE | re.DOTALL,
)
_ADD_COLUMN_PATTERN: Final = re.compile(
    r"ALTER\s+TABLE\s+(?P<table>\w+)\s+ADD\s+COLUMN\s+(?P<column>\w+)",
    re.IGNORECASE,
)
# 建表语句中属于约束而不是列定义的关键字。
_CONSTRAINT_KEYWORDS: Final = frozenset({"primary", "unique", "check", "foreign", "constraint"})


def _columns_in_create_body(body: str) -> set[str]:
    """从 CREATE TABLE 的列定义体中提取列名。

    先去掉 SQL 行注释，再按顶层逗号切分定义项（括号内的逗号不算分隔符），
    因此多行的列定义（如 FOREIGN KEY 续行）不会被误当成列名。
    """
    without_comments = "\n".join(line.split("--", 1)[0] for line in body.splitlines())
    items: list[str] = []
    depth = 0
    current: list[str] = []
    for char in without_comments:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            items.append("".join(current))
            current = []
        else:
            current.append(char)
    items.append("".join(current))

    columns: set[str] = set()
    for item in items:
        stripped = item.strip()
        if not stripped:
            continue
        first = re.split(r"[\s(]", stripped, maxsplit=1)[0]
        if not first or first.lower() in _CONSTRAINT_KEYWORDS:
            continue
        columns.add(first)
    return columns


def _strip_strict(statement: str) -> str:
    """取出 CREATE TABLE 的列定义体（去掉 ``STRICT`` 结尾）。

    与 ``_CREATE_TABLE_PATTERN`` 共用同一套解析，避免两处正则漂移。
    """
    match = _CREATE_TABLE_PATTERN.search(statement)
    if match is None:
        raise StorageFailedError("internal schema definition is not a CREATE TABLE ... STRICT")
    return match.group("body")


def required_objects(*, version: int = LATEST_SCHEMA_VERSION) -> dict[str, tuple[str, ...]]:
    """从不超过 ``version`` 的迁移定义推导该版本必须具备的表与列。

    以迁移文本为预期、以活动数据库为实际，二者比对才能发现有人直接
    DROP/ALTER 过库结构——校验和只保护迁移文本未被改写，不保护数据库本身。
    从迁移推导而不是手工维护清单，可避免清单遗漏（曾漏掉 ``branch.reason``）。

    ``version`` 限定推导范围：迁移到 v1 的库不应被要求具备 v2 才引入的对象。
    """
    if version < 1 or version > LATEST_SCHEMA_VERSION:
        raise StorageFailedError(f"unknown schema version for structure derivation: {version}")

    expected: dict[str, set[str]] = {}
    for migration in MIGRATIONS:
        if migration.version > version:
            continue
        for statement in migration.statements:
            create = _CREATE_TABLE_PATTERN.search(statement)
            if create is not None:
                table = create.group("table")
                expected.setdefault(table, set()).update(
                    _columns_in_create_body(create.group("body"))
                )
                continue
            alter = _ADD_COLUMN_PATTERN.search(statement)
            if alter is not None:
                expected.setdefault(alter.group("table"), set()).add(alter.group("column"))
    expected.setdefault("schema_migrations", set()).update(
        _columns_in_create_body(_strip_strict(_SCHEMA_MIGRATIONS_DDL))
    )
    return {table: tuple(sorted(columns)) for table, columns in sorted(expected.items())}


def _verify_consistency(
    connection: sqlite3.Connection,
    applied: dict[int, tuple[str, str]],
    reported_version: int,
) -> None:
    """核对迁移历史连续、``user_version`` 一致，并检测已应用版本被改写。

    迁移历史必须是从 1 开始、逐版本连续的集合：只比较最高版本会让「删掉中间
    记录、保留更高版本」的库通过校验，而那种库的结构已经无法信任。

    不一致说明数据库被外部改动或迁移过程被中断过；这里明确报错，不做猜测性修复。
    """
    highest = max(applied) if applied else 0
    if reported_version != highest:
        raise StorageFailedError(
            "schema version mismatch: "
            f"PRAGMA user_version={reported_version} but schema_migrations highest={highest}"
        )
    expected_versions = set(range(1, highest + 1))
    missing = sorted(expected_versions - set(applied))
    if missing:
        raise StorageFailedError(
            f"migration history is not contiguous; missing versions: {missing}"
        )
    for version, (name, checksum) in applied.items():
        known = _migration_for(version)
        if known is None:
            raise StorageFailedError(f"database has unknown migration version {version}")
        if known.checksum() != checksum:
            raise StorageFailedError(
                f"applied migration {version} ({name}) does not match its recorded checksum"
            )


def _migration_for(version: int) -> Migration | None:
    for migration in MIGRATIONS:
        if migration.version == version:
            return migration
    return None


def migrate(
    connection: sqlite3.Connection,
    *,
    applied_at: str,
    target_version: int = LATEST_SCHEMA_VERSION,
) -> int:
    """把数据库升级到 ``target_version``，返回应用的迁移数量。

    每个版本单独一个事务：失败时该版本整体回滚，已完成的更早版本保留，
    数据库不会停在半迁移状态（实验 §2.3）。
    """
    if target_version > LATEST_SCHEMA_VERSION:
        raise StorageFailedError(
            f"target schema version {target_version} is unknown; "
            f"latest known is {LATEST_SCHEMA_VERSION}"
        )

    _ensure_migrations_table(connection)
    applied = read_applied_migrations(connection)
    _verify_consistency(connection, applied, read_schema_version(connection))

    count = 0
    for migration in MIGRATIONS:
        if migration.version in applied or migration.version > target_version:
            continue
        # 加唯一约束前先**预检历史冲突**：旧版本允许同一修订留下多条相反裁定（S3），
        # 直接建唯一索引会抛裸 sqlite3.IntegrityError——它既不是本项目的分类错误，
        # 也让调用方看到 traceback 而不是可预期的失败（Codex 复验 P2-1）。
        if migration.precheck is not None:
            migration.precheck(connection)
        checksum = migration.checksum()
        with transaction(connection):
            for statement in migration.statements:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, checksum, applied_at),
            )
            # user_version 参与同一事务，回滚时不会残留（实验 §2.3）。
            connection.execute(f"PRAGMA user_version={migration.version}")
        count += 1

    # 迁移后按**实际版本**复核结构：迁移到 v1 时不应期待 v2 才引入的对象。
    _verify_required_objects(connection, version=read_schema_version(connection))
    return count
