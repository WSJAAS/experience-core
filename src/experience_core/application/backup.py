"""备份与恢复：一致快照、恢复到新目录、恢复后核对。

核心保证（[V30](../../docs/ACCEPTANCE_v0.3.md)、[规范 §3](../../docs/CODING_STANDARDS.md)）：

- **一致性**：数据库快照用 SQLite 在线备份 API 取得。WAL 模式下已提交数据可能
  仍只在 ``-wal`` 里，**直接复制 ``.db`` 文件会丢数据**（核验记录 §4.1 用运行中的
  连接复现：25 行已提交数据只剩 0 行）。备份 API 通过读事务取一致快照，不受并发
  写影响。
- **不产生悬空引用**：备份内部顺序是**先取数据库快照，再复制原文**。原文内容寻址
  且写入后不会被删除，因此后复制的原文集合一定包含快照引用的全部文件；反过来
  （先复制原文、后取快照）会漏掉期间新写入的原文，留下悬空引用（核验记录 §4.2 用
  确定性构造复现：5 个悬空引用）。但源目录**本身**若已缺文件，则明确失败而不是
  产出一个自称成功的残缺备份；源原文内容与内容地址或快照记录的长度不符时同样在
  **创建阶段**失败——否则会先报「备份成功」，等恢复时才拒绝这个不可用的恢复点。
- **原目录不被破坏**：备份只读源数据目录；恢复只写新目录，且默认拒绝覆盖已存在的
  目标。
- **恢复后核对是值级的**：逐表计数、内容指纹与逐份原文的内容地址都要比对。只比
  行数发现不了「改值」类篡改（行数不变），因此指纹与原文重算是必要的独立证据。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from experience_core import paths
from experience_core.adapters.files.text_store import TextStore, compute_fingerprint
from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.repository import (
    AuditRepository,
    SourceRepository,
)
from experience_core.application.storage import (
    DATABASE_FILE_NAME,
    TEXT_DIR_NAME,
    StoragePaths,
    StorageService,
    utc_now,
)
from experience_core.errors import InvalidInputError, StorageFailedError

_logger = logging.getLogger(__name__)

# 备份目录内的固定布局。
BACKUP_DATABASE_NAME = "experience_core.db"
BACKUP_MANIFEST_NAME = "backup_manifest.txt"

# 受完整性核对的数据表。计数用于证明恢复没有丢表或丢行，指纹用于证明没有改值。
#
# **每新增一张表都必须加进来**：漏加的表既不计数也不参与指纹，因此对它做改值型
# 篡改不会被发现——备份会「报一致」却是错的。v5 的四张导入相关表就是这样漏掉的。
_COUNTED_TABLES = (
    "source",
    "source_text",
    "asset",
    "asset_revision",
    "asset_revision_source",
    "branch",
    "audit_event",
    "idempotency_record",
    "import_batch",
    "import_batch_item",
    "source_identity",
    "must_keep_item",
    "aggregate_entry",
    "restricted_source",
    "restricted_batch",
    "screening_decision",
    "schedule_input",
    "schedule_entry",
    "schedule_event",
    "tag",
    "schedule_input_source",
    "memo_tag",
    "skill_revision_metadata",
    "skill_tag",
    "desktop_preference",
    "knowledge_entry",
    "knowledge_revision_metadata",
    "knowledge_revision_tag",
    "knowledge_review_decision",
    "knowledge_candidate_change",
    "knowledge_revision_source_role",
    "source_state",
    "knowledge_revision_citation",
    "knowledge_summary_definition",
    "knowledge_summary_revision",
    "knowledge_summary_input",
    "source_upstream",
)


def counted_tables(*, version: int | None = None) -> tuple[str, ...]:
    """返回受核对的表清单；测试据此与真实 schema 比对，防止再次漏加新表。"""
    if version is None:
        return _COUNTED_TABLES
    required = schema.required_objects(version=version)
    return tuple(table for table in _COUNTED_TABLES if table in required)


@dataclass(frozen=True, slots=True)
class BackupManifest:
    """一份备份的可核对清单。

    ``counts`` 是各表行数，``schema_version`` 是快照自身的 schema 版本，
    ``text_files`` 是随快照复制的原文文件数。写入纯文本清单，便于人工核对，
    也便于恢复后比对。

    ``content_fingerprint`` 是**独立期望**：它由备份时的库内容算出，恢复时用
    同一算法重算并比对，因此能发现备份库被改值（计数不变的篡改）。
    """

    created_at: str
    schema_version: int
    counts: dict[str, int]
    text_files: int
    content_fingerprint: str

    def to_text(self) -> str:
        lines = [
            "# experience-core 备份清单",
            f"created_at = {self.created_at}",
            f"schema_version = {self.schema_version}",
            f"text_files = {self.text_files}",
            f"content_fingerprint = {self.content_fingerprint}",
        ]
        lines.extend(f"count.{name} = {self.counts[name]}" for name in sorted(self.counts))
        return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """恢复结果：目标位置与核对结论。"""

    target_dir: Path
    schema_version: int
    counts: dict[str, int]
    text_files: int
    # 恢复库的内容指纹，与备份清单记录的值一致；调用方据此确认恢复到的是哪一个
    # 恢复点，而不只是「行数对得上」。
    content_fingerprint: str
    unreadable_locators: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_consistent(self) -> bool:
        """核对是否全部通过（无取不到的原文引用）。"""
        return not self.unreadable_locators


class BackupService:
    """在 ``StorageService`` 之上提供备份与恢复。

    只读取源数据目录，只写入备份/恢复目标目录。
    """

    def __init__(self, service: StorageService) -> None:
        self._service = service

    def create_backup(self, target_dir: Path, *, now: str | None = None) -> BackupManifest:
        """把当前数据目录一致地备份到 ``target_dir``。

        目标必须**在源数据目录之外**：任务要求「备份到独立位置」，把备份放进源
        目录内部会让源目录损坏或整体删除时连备份一起丢失，达不到备份目的。
        目标还必须为空或不存在，避免两份备份混在一起而无法核对。

        快照引用的**每一份**原文都必须复制成功，**且内容地址与快照记录的长度相符**：
        源目录缺文件或原文已损坏都说明源库不再可信，此时宁可明确失败，也不要产出
        一个自称成功却无法恢复的备份。任何失败都会清除本次写入的内容，不留半个
        备份；目标若原本已存在（空目录），保留该目录本身。
        """
        timestamp = now or utc_now()
        target = Path(target_dir)
        self._require_disjoint(self._service.paths.data_dir, target)
        self._require_empty_target(target)
        # 源库必须存在且 schema 一致：备份一个损坏或未初始化的库没有意义。
        self._service.verify_consistency()

        created_target = self._create_target_directory(target)
        try:
            backup_db = target / BACKUP_DATABASE_NAME

            # ① 先取数据库快照（在线备份 API：WAL 下也一致）。
            with self._service.open() as source:
                self._snapshot_database(source.raw, backup_db)

            # ② 再按快照引用的定位复制原文。原文内容寻址且只增不删，因此后复制
            #    一定覆盖快照引用的全部文件；缺任何一份都说明源库已被改动。
            locators, counts, version = self._read_snapshot(backup_db)
            missing = self._copy_text_files(target, locators)
            if missing:
                raise StorageFailedError(
                    "source data directory is missing original text referenced by the "
                    f"database; backup aborted (first missing: {missing[:5]})"
                )

            # ③ 密封清单前按**一致快照**核对每份原文：存在不等于可用。源原文被同长度
            #    改写或截断时，缺文件检查发现不了；这里重算内容地址与字节数，让
            #    「创建成功」本身就意味着备份能通过恢复的内容核对。
            self._verify_copied_text(backup_db, target)

            manifest = BackupManifest(
                created_at=timestamp,
                schema_version=version,
                counts=counts,
                text_files=len(locators),
                content_fingerprint=self._fingerprint_snapshot(backup_db),
            )
            (target / BACKUP_MANIFEST_NAME).write_text(manifest.to_text(), encoding="utf-8")
        except (OSError, sqlite3.Error) as exc:
            # 原始文件系统/SQLite 异常一律转成项目自己的存储错误，保持退出码契约。
            self._discard_tree(target, created=created_target)
            raise StorageFailedError(f"failed to create backup in {target}: {exc}") from exc
        except Exception:
            # 已分类的错误（如缺原文、原文内容不符）同样要清掉半个备份目录再抛出。
            self._discard_tree(target, created=created_target)
            raise
        return manifest

    def restore_backup(self, backup_dir: Path, target_dir: Path) -> RestoreReport:
        """把 ``backup_dir`` 的备份恢复到**新目录** ``target_dir``。

        默认不覆盖已存在的目标：恢复写错位置会破坏既有数据，因此宁可报错。
        恢复后立即做**值级**核对与原文内容核对，任一不通过即报存储错误，并清除
        本次写入的内容（不留下一个「看起来成功但缺数据」的目录）。

        目标必须与**备份目录**和**当前数据目录**都互不包含：写进备份目录会破坏
        恢复点本身，写进当前数据目录则等于就地覆盖正在使用的库。
        """
        source_dir = Path(backup_dir)
        target = Path(target_dir)
        source_db = source_dir / BACKUP_DATABASE_NAME
        if not source_db.is_file():
            raise InvalidInputError(f"backup database does not exist: {source_db}")
        self._require_empty_target(target)
        self._require_disjoint(source_dir, target)
        self._require_disjoint(self._service.paths.data_dir, target)

        # 清单是备份的组成部分，不是可选装饰：它承载与备份库**不同源**的独立期望
        # （计数与内容指纹）。缺失时无法做真核对，因此明确失败而不是降级为同义反复。
        manifest = read_manifest(source_dir)

        # 先校验备份自身可用，再动目标目录：避免建了半个目标才发现备份坏了。
        # 这一步也要包装异常：垃圾字节的备份库会让 sqlite3 直接抛 DatabaseError，
        # 不包装就会以未分类异常逃出入口、破坏退出码契约。
        try:
            locators, counts, version = self._read_snapshot(source_db)
        except (OSError, sqlite3.Error) as exc:
            raise StorageFailedError(
                f"backup database is not a usable database: {source_db}"
            ) from exc
        # 期望计数以**清单**为准，而不是以备份库自身为准。若从备份库读取期望值，
        # 备份被删行时两侧会同时变小而核对通过——那是同义反复，不是核对。
        expected = self._expected_counts_from_manifest(manifest)

        created_target = self._create_target_directory(target)
        try:
            restored = self._restore_into(target, source_dir, source_db, locators)
            restored_counts = self._verify_restored(restored, expected=expected)
            fingerprint = self._verify_content(
                restored=restored,
                manifest=manifest,
                expected_counts=expected,
            )
            unreadable = restored.unreadable_text_locators()
            if unreadable:
                raise StorageFailedError(
                    f"restored database references missing original text: {list(unreadable[:5])}"
                )
        except (OSError, sqlite3.Error) as exc:
            # 原始文件系统/SQLite 异常一律转成项目自己的存储错误，保持退出码契约
            # （垃圾字节的备份库会让 sqlite3 直接抛 DatabaseError）。
            self._discard_tree(target, created=created_target)
            raise StorageFailedError(f"failed to restore backup into {target}: {exc}") from exc
        except Exception:
            # 已分类的错误同样要清掉半个恢复目录再抛出。
            self._discard_tree(target, created=created_target)
            raise

        return RestoreReport(
            target_dir=target,
            schema_version=version,
            counts=restored_counts,
            text_files=len(locators),
            content_fingerprint=fingerprint,
            unreadable_locators=(),
        )

    # ---- 内部实现 ----

    @staticmethod
    def _create_target_directory(target: Path) -> bool:
        """创建目标目录，并标记失败后能否删除目录本身。"""
        try:
            target.mkdir(parents=True)
            return True
        except FileExistsError as exc:
            if target.is_dir():
                BackupService._require_empty_target(target)
                return False
            raise InvalidInputError(f"target or a parent is not a directory: {target}") from exc
        except NotADirectoryError as exc:
            raise InvalidInputError(f"target or a parent is not a directory: {target}") from exc
        except OSError as exc:
            raise StorageFailedError(f"failed to create target directory {target}: {exc}") from exc

    def _restore_into(
        self,
        target: Path,
        source_dir: Path,
        source_db: Path,
        locators: list[str],
    ) -> StorageService:
        """把数据库与原文写入目标目录，并返回可用的存储服务。

        先落库再复制原文；缺任何一份原文都报存储错误（调用方负责清理目标）。
        """
        restored_db = target / DATABASE_FILE_NAME
        try:
            self._snapshot_database_path(source_db, restored_db)
        except sqlite3.Error as exc:
            raise StorageFailedError(f"failed to restore database: {exc}") from exc

        missing = self._copy_text_files_checked(target, source_dir, locators)
        if missing:
            raise StorageFailedError(
                f"backup is incomplete; missing original text for locators: {missing[:5]}"
            )
        restored = StorageService(StoragePaths(data_dir=target))
        restored.verify_consistency()
        return restored

    @staticmethod
    def _expected_counts_from_manifest(manifest: dict[str, str]) -> dict[str, int]:
        """从**已严格校验**的清单读取期望计数。

        ``read_manifest`` 已保证每张受核对表的计数都存在且为非负整数，因此这里不再
        有「回退到备份库自身」的分支：那种回退会让两侧同源变化，把核对退化成
        同义反复（删行 + 清空清单即可绕过）。
        """
        return {
            table: int(manifest[f"count.{table}"])
            for table in counted_tables(version=int(manifest["schema_version"]))
        }

    @staticmethod
    def _discard_tree(target: Path, *, created: bool) -> None:
        """清理失败时留下的目标内容；清理失败不掩盖原始异常。

        只删除**本次新建**的目录。目标此前已存在（合法的空目录）时属于用户现场，
        这里只清除本次写入的内容并保留目录本身，避免失败路径悄悄删掉既有目录。
        """
        failures: list[tuple[str, BaseException]] = []

        def record_failure(_operation: object, path: str, exc: BaseException) -> None:
            failures.append((path, exc))

        try:
            if created:
                shutil.rmtree(target, onexc=record_failure)
            else:
                for child in target.iterdir():
                    try:
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child, onexc=record_failure)
                        else:
                            child.unlink(missing_ok=True)
                    except OSError as exc:
                        failures.append((str(child), exc))
        except OSError as exc:
            failures.append((str(target), exc))
        if failures:
            path, first_error = failures[0]
            _logger.warning(
                "清理目标 %s 时遇到 %d 项错误，首项 %s（%s）",
                target,
                len(failures),
                path,
                first_error,
            )

    @staticmethod
    def _require_empty_target(target: Path) -> None:
        """目标必须不存在，或存在但为空目录。"""
        try:
            if target.exists():
                if not target.is_dir():
                    raise InvalidInputError(f"target exists and is not a directory: {target}")
                if any(target.iterdir()):
                    raise InvalidInputError(f"target directory is not empty: {target}")
        except NotADirectoryError as exc:
            raise InvalidInputError(f"target or a parent is not a directory: {target}") from exc
        except OSError as exc:
            raise StorageFailedError(f"failed to inspect target directory {target}: {exc}") from exc

    def _require_disjoint(self, protected: Path, target: Path) -> None:
        """确认 ``target`` 与 ``protected`` 互不包含（路径规范化后比前缀）。

        路径比较统一走 ``experience_core.paths``，避免 Windows 上 ``resolve()``
        间歇返回扩展长度形式而误判。互相包含的任何情况都拒绝：

        - 备份：目标落在源数据目录内，则源目录整体损坏或删除时备份一并丢失；
        - 恢复：目标落在备份目录内，则会把恢复结果混进备份、破坏恢复点本身。
        """
        if paths.paths_overlap(protected, target):
            raise InvalidInputError(f"target must be outside {protected}: {target}")

    @staticmethod
    def _snapshot_database(source: sqlite3.Connection, destination: Path) -> None:
        """用 SQLite 在线备份 API 取一致快照。

        不使用 ``shutil.copyfile``：WAL 模式下已提交数据可能仍在 ``-wal`` 中，
        直接复制 ``.db`` 会丢已提交的写入。
        """
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            destination.unlink()
        target = sqlite3.connect(str(destination))
        try:
            source.backup(target)
            target.commit()
        finally:
            target.close()

    @staticmethod
    def _snapshot_database_path(source_db: Path, destination: Path) -> None:
        """同上，但源是一份已存在的数据库文件。"""
        source = sqlite3.connect(str(source_db))
        try:
            BackupService._snapshot_database(source, destination)
        finally:
            source.close()

    @staticmethod
    def _fingerprint_snapshot(database: Path) -> str:
        """快照内容的指纹：按各表全部字段计算，用于核对内容是否同一状态。

        逐字段计算（而不只是行数）是刻意的：行数不变的改值类篡改只有这样才能
        被发现。

        **编码必须无歧义**：直接用 ``"|"`` 拼接字段值会让 ``("A|B", "C")`` 与
        ``("A", "B|C")`` 得到同一串，从而漏掉真实的改值。因此这里用 JSON 数组
        编码整行——JSON 会转义字符串内部的引号与分隔符，不同字段划分必然产生
        不同字节串。表名与行数也各自作为独立片段参与，避免跨表拼接歧义。
        """
        digest = hashlib.sha256()
        connection = sqlite3.connect(str(database))
        try:
            connection.row_factory = sqlite3.Row
            version = schema.read_schema_version(connection)
            # 原始表集的指纹测试没有版本登记；正式快照在此前另做结构核验。
            for table in counted_tables(version=version if version else None):
                rows = connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                digest.update(json.dumps([table, len(rows)], separators=(",", ":")).encode())
                for row in rows:
                    cells = [None if row[key] is None else str(row[key]) for key in row.keys()]
                    digest.update(json.dumps(cells, ensure_ascii=False).encode("utf-8"))
        finally:
            connection.close()
        return digest.hexdigest()

    @staticmethod
    def _read_snapshot(database: Path) -> tuple[list[str], dict[str, int], int]:
        """读取快照引用的**全部**原文定位、各表计数与 schema 版本。

        必须同时收两类原文引用：

        - ``source_text.locator``：普通来源的原文；
        - ``restricted_source.locator_stored``：受限原文的受控暂存。

        只收前者会产出一个「数据库记录说受限项存在、但正文文件没复制」的备份，
        恢复时值级核对照样通过（它比的是库内容），直到真去读受限正文才失败——那时
        备份已经是唯一的副本了。因此文件引用覆盖必须与表覆盖同步扩展。
        """
        connection = sqlite3.connect(str(database))
        try:
            connection.row_factory = sqlite3.Row
            schema.verify_consistency(connection)
            version = schema.read_schema_version(connection)
            locators = {
                str(row["locator"]) for row in connection.execute("SELECT locator FROM source_text")
            }
            if "restricted_source" in counted_tables(version=version):
                locators.update(
                    str(row["locator_stored"])
                    for row in connection.execute("SELECT locator_stored FROM restricted_source")
                )
            counts = {
                table: int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                for table in counted_tables(version=version)
            }
        finally:
            connection.close()
        return sorted(locators), counts, version

    @staticmethod
    def _text_references(database: Path) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
        """读取数据库引用的普通与受限原文（定位、应有字节数），顺序稳定。

        两类都必须收：只核普通原文时，受限正文的损坏在备份创建阶段不会被发现。
        旧版本快照可能还没有 ``restricted_source`` 表，此时按“无受限引用”处理，
        而不是把缺表误报成内容损坏。

        这是**只读**核对连接：显式 ``isolation_level=None``（不做隐式事务）并显式
        启用外键。不复用通用 ``connect_database``——它会设置 ``journal_mode=WAL``，
        可能改动快照库的日志模式；本函数只执行查询，不写快照。
        """
        connection = sqlite3.connect(str(database), isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            rows = [
                (str(row["locator"]), int(row["byte_size"]))
                for row in connection.execute(
                    "SELECT locator, byte_size FROM source_text ORDER BY locator"
                )
            ]
            has_restricted = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'restricted_source'"
            ).fetchone()
            restricted_rows: list[tuple[str, int]] = []
            if has_restricted is not None:
                restricted_rows = [
                    (str(row["locator_stored"]), int(row["byte_size"]))
                    for row in connection.execute(
                        "SELECT locator_stored, byte_size FROM restricted_source "
                        "ORDER BY locator_stored"
                    )
                ]
        finally:
            connection.close()
        return rows, restricted_rows

    def _copy_text_files(self, target: Path, locators: list[str]) -> list[str]:
        """把快照引用到的原文复制到备份目录；返回**缺失**的定位列表。

        缺文件不是「跳过即可」：那会产出带悬空引用的备份。调用方必须据此失败。
        每个定位都经 ``join_within`` 安全拼接：定位按不可信输入处理，越界即报错，
        绝不让复制落到备份目录之外。
        """
        source_root = self._service.paths.text_root
        missing: list[str] = []
        for locator in locators:
            source = paths.join_within(source_root, locator)
            if not source.is_file():
                missing.append(locator)
                continue
            destination = paths.join_within(target / TEXT_DIR_NAME, locator)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        return missing

    def _verify_copied_text(self, backup_db: Path, target: Path) -> None:
        """核对刚复制进备份的原文：内容地址与快照记录的应有长度都要相符。

        核对对象是**备份目录里实际落下的字节**，期望值来自一致快照，因此「创建
        成功」就意味着这些原文能通过恢复时同样的内容核对。源原文被同长度改写或
        截断时，仅检查存在性发现不了，必须先在这里拒绝（回归 S03）。
        """
        rows, restricted_rows = self._text_references(backup_db)
        store = TextStore(target / TEXT_DIR_NAME)
        self._verify_text_payloads(rows, restricted_rows, store.read_bytes, stage="backup")

    @staticmethod
    def _copy_text_files_checked(target: Path, source_dir: Path, locators: list[str]) -> list[str]:
        """从备份目录复制原文到恢复目录；返回缺失的定位列表。

        **安全关键**：定位来自备份（不可信输入）。先做词法校验拒绝绝对路径与
        ``..``，再确认拼出的目标仍在恢复目录内，否则一个 ``../../victim`` 定位就
        会覆盖恢复目录之外的文件——而且覆盖无法撤销。
        """
        missing: list[str] = []
        text_target = target / TEXT_DIR_NAME
        for locator in locators:
            source = paths.join_within(source_dir / TEXT_DIR_NAME, locator)
            if not source.is_file():
                missing.append(locator)
                continue
            destination = paths.join_within(text_target, locator)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        return missing

    @staticmethod
    def _verify_restored(service: StorageService, *, expected: dict[str, int]) -> dict[str, int]:
        """核对恢复后的库：逐表计数、关键读取路径与外键完整性。

        不只比总数：逐表比较才能发现「某张表整体丢失」而总数恰好由别的表补上。
        计数**发现不了改值**（行数不变），因此值级核对在 ``_verify_content``。
        """
        with service.open() as connection:
            actual: dict[str, int] = {}
            for table in counted_tables(version=schema.read_schema_version(connection.raw)):
                actual[table] = int(
                    connection.raw.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                )
            if actual != expected:
                differences = {
                    table: (expected.get(table), actual.get(table))
                    for table in set(expected) | set(actual)
                    if expected.get(table) != actual.get(table)
                }
                raise StorageFailedError(
                    f"restored database does not match the backup; differences: {differences}"
                )
            # 关键读取路径确实可用，而不是只有行数对得上。
            SourceRepository(connection.raw).count_sources()
            AuditRepository(connection.raw).count_events()
            AuditRepository(connection.raw).count_idempotency_records()
            if connection.raw.execute("PRAGMA foreign_key_check").fetchall():
                raise StorageFailedError("restored database has foreign key violations")
        return actual

    def _verify_content(
        self,
        *,
        restored: StorageService,
        manifest: dict[str, str],
        expected_counts: dict[str, int],
    ) -> str:
        """值级核对：内容指纹比对 + 逐份原文按内容地址重算。

        计数核对发现不了「改值」类篡改（``published_state`` 由正式改成待审、来源链
        被改写等行数不变）。这里补两重独立核对：

        1. **内容指纹**：对恢复库按各表全部字段重算指纹，与备份清单记录的值比对。
           清单里的指纹与备份库不同源，因此能发现备份库被改值。
        2. **原文内容**：原文按内容寻址，locator 即该字节的 sha256。逐份重算并
           比对，能发现原文文件被替换或损坏（这是「原文按不可信数据处理」的落点）。
        """
        fingerprint = self._fingerprint_snapshot(restored.paths.database_path)
        recorded = manifest.get("content_fingerprint")
        if recorded is not None and recorded != fingerprint:
            raise StorageFailedError(
                "restored database content does not match the backup manifest fingerprint; "
                "the backup was modified after it was created"
            )

        # 逐份原文按内容地址与应有长度重算：locator 的 basename 就是内容的 sha256。
        # **两类原文都要核**：普通来源的与受限暂存的。只核前者时，受限正文缺失
        # 或损坏不会被发现，恢复会报成功却读不出受限内容。
        # 与备份创建共用同一处核对（``_verify_text_payloads``），两边不会各写一套。
        rows, restricted_rows = self._text_references(restored.paths.database_path)
        self._verify_text_payloads(
            rows,
            restricted_rows,
            restored.text_store().read_bytes,
            stage="restored",
        )
        if len(rows) != expected_counts.get("source_text", len(rows)):
            raise StorageFailedError("restored original text count does not match the backup")
        if len(restricted_rows) != expected_counts.get("restricted_source", len(restricted_rows)):
            raise StorageFailedError("restored restricted text count does not match the backup")
        return fingerprint

    @staticmethod
    def _verify_text_payloads(
        rows: Sequence[tuple[str, int]],
        restricted_rows: Sequence[tuple[str, int]],
        read_bytes: Callable[[str], bytes],
        *,
        stage: str,
    ) -> None:
        """逐份核对原文：内容地址必须相符，且长度等于登记的应有字节数。

        备份创建与恢复共用这一处判断，避免两边各写一套而日后漂移。``stage`` 只
        用于诊断文案（备份创建为 ``backup``，恢复为 ``restored``），不参与分支。
        """
        for locator, expected_size in [*rows, *restricted_rows]:
            try:
                payload = read_bytes(locator)
            except Exception as exc:
                raise StorageFailedError(
                    f"{stage} original text is unreadable at locator {locator}: {exc}"
                ) from exc
            address = locator.replace("\\", "/").rsplit("/", 1)[-1]
            if compute_fingerprint(payload) != address:
                raise StorageFailedError(
                    f"{stage} original text does not match its content address: {locator}"
                )
            if len(payload) != expected_size:
                raise StorageFailedError(
                    f"{stage} original text size mismatch at {locator}: "
                    f"recorded {expected_size}, found {len(payload)}"
                )


def read_manifest(backup_dir: Path) -> dict[str, str]:
    """读取备份清单，并**严格**校验它是完整的。

    清单是备份的组成部分：它记录与备份库不同源的独立期望（各表计数与内容指纹），
    缺它就无法做真核对。因此这里不只检查文件存在，还要求：

    - 必要字段齐备（schema 版本、原文文件数、内容指纹）；
    - **每一张受核对表**的计数都在，且是非负整数。

    否则「清空清单 + 删掉备份库里的行」会让期望值退化成无独立依据，从而绕过完整性
    核对。任一缺失即报输入错误，绝不降级为「自己和自己比」。
    """
    path = Path(backup_dir) / BACKUP_MANIFEST_NAME
    if not path.is_file():
        raise InvalidInputError(f"backup manifest does not exist: {path}")
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or " = " not in line:
            continue
        key, _, value = line.partition(" = ")
        entries[key.strip()] = value.strip()

    required = ("created_at", "schema_version", "text_files", "content_fingerprint")
    missing_keys = [key for key in required if not entries.get(key)]
    if missing_keys:
        raise InvalidInputError(
            f"backup manifest is incomplete; missing entries: {sorted(missing_keys)}"
        )
    for key in ("created_at", "content_fingerprint"):
        if not entries.get(key, "").strip():
            raise InvalidInputError(f"backup manifest entry is blank: {key}")
    try:
        parse_timestamp(entries["created_at"])
    except InvalidInputError as exc:
        raise InvalidInputError(f"backup manifest has an invalid created_at: {exc}") from exc
    for key in ("schema_version", "text_files"):
        try:
            if int(entries[key]) < 0:
                raise ValueError
        except ValueError as exc:
            raise InvalidInputError(f"backup manifest entry is not a count: {key}") from exc

    tables = counted_tables(version=int(entries["schema_version"]))
    missing_counts = [table for table in tables if f"count.{table}" not in entries]
    if missing_counts:
        raise InvalidInputError(
            f"backup manifest is incomplete; missing table counts: {sorted(missing_counts)}"
        )
    for table in tables:
        try:
            if int(entries[f"count.{table}"]) < 0:
                raise ValueError
        except ValueError as exc:
            raise InvalidInputError(
                f"backup manifest count is not a non-negative integer: count.{table}"
            ) from exc
    return entries


def parse_timestamp(value: str) -> datetime:
    """解析清单中的 ISO-8601 时间戳；无时区或无法解析都报输入错误。"""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidInputError(f"timestamp is not ISO-8601: {value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidInputError(f"timestamp must include a timezone offset: {value}")
    return parsed
