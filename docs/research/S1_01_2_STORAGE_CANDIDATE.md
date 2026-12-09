# S1-01.2 存储候选方案实验记录

日期：2026-09-15。用途：为 [任务计划](../TASK_PLAN.md) §4「S1-01.1/01.2 安装/锁定方案、SQLite 候选、数据目录与保留/删除边界」提供决定依据。全部实验为合成数据，在临时磁盘数据库上运行，未接触私人材料，未调用模型。

环境：Windows、Python 3.12.14、SQLite 3.53.1（`sqlite3` 标准库）。

**可复现**：下列观察由 [tools/storage_candidate_experiments.py](../../tools/storage_candidate_experiments.py) 生成，可用
`& .\.venv\Scripts\python.exe tools/storage_candidate_experiments.py` 重跑核对（退出码 0 表示全部完成）。

## 1. 结论摘要

| 决定 | 取值 | 依据 |
| --- | --- | --- |
| 数据库 | SQLite 单文件，标准库 `sqlite3` | 无新增运行依赖；已验证事务、外键、迁移原子性与重启持久性 |
| 事务模型 | `isolation_level=None` + 显式 `BEGIN IMMEDIATE` | 默认隐式事务模式使 DDL 落在事务外，迁移无法原子回滚（实验 2、A） |
| 外键 | 每连接显式 `PRAGMA foreign_keys=ON`，且必须在事务外设置 | 外键是连接级设置；事务内设置静默无效（实验 1、E） |
| schema 版本 | `PRAGMA user_version` + `schema_migrations` 表双记录 | `user_version` 参与事务，可随迁移回滚（实验 B） |
| 表约束 | `STRICT` 表 | 运行期拒绝类型错误，而非依赖应用层假设（实验 I） |
| 日志模式 | WAL | 读不阻塞写；跨重开保持（实验 6、D） |
| 原文存储 | 内容寻址文件 + `os.replace` 原子落盘；只增不删 | 原子替换、跨目录可用（实验 3、6）；删除语义未定，不提供清理 |
| 幂等 | 以（主体、操作、范围）为键，另存请求指纹 | 规范 §3 要求同键同载荷复用、同键异载荷冲突 |

## 2. 关键实验与结果

### 2.1 外键是连接级设置，且事务内设置无效

```text
1. FK enforcement is PER-CONNECTION
  conn with pragma: 1
  conn WITHOUT pragma: 0
E. PRAGMA foreign_keys inside an explicit txn
  inside txn -> 0 (0 = silently NOT applied)
  outside txn -> 1
```

影响：连接工厂必须在**每次**建立连接后、进入事务前设置外键；否则外键形同不存在，且失败是静默的。这条直接决定了 `connection.py` 的结构。

### 2.2 默认隐式事务模式不适合迁移

```text
2. default isolation_level: ''
  in_transaction initially: False
  after DDL in_transaction: False
  after INSERT in_transaction: True
```

影响：默认模式下 DDL 不在事务内，迁移中途失败会留下半套表。改用 `isolation_level=None` 并显式 `BEGIN IMMEDIATE`。

### 2.3 迁移可以原子回滚，`user_version` 同样参与事务

```text
A. DDL 状态 after failure INSIDE explicit txn
  error: table ok already exists
  tables: []
  user_version: 0
B. user_version 回滚验证
  inside txn, user_version: 5
  after rollback, user_version: 0
  tables after rollback: []
```

影响：每个迁移版本在一个事务内执行「DDL + 版本记录 + `user_version`」，失败整体回滚，不会留下半迁移状态。这是本模块「版本化迁移」的核心机制。

### 2.4 外键违规可干净回滚

```text
C. FK violation inside txn
  IntegrityError: FOREIGN KEY constraint failed
  child rows: 0
  FK check: []
```

### 2.5 锁与并发

```text
F. busy_timeout + concurrent writers
  second writer blocked -> database is locked after 0.28s
D. WAL + concurrent reader/writer
  reader sees rows mid-write-txn: 0
  reader sees rows after commit: 1
```

影响：`BEGIN IMMEDIATE` 让写锁在事务开始时获取，配合 busy timeout 把「双写竞争」变成可预期的等待或明确失败，而不是提交时才报错。

### 2.6 STRICT 表与复合外键

```text
STRICT + composite PK + FK DDL accepted?  ok
composite FK enforced?  orphan rejected
nullable composite FK allowed?  null-FK row accepted
STRICT rejects wrong type: cannot store TEXT value in INTEGER column
NOT NULL enforced: IntegrityError
```

影响：`STRICT` 提供真实类型约束；`base_revision` 可为空（首次修订无基础版本）在复合外键下依然合法。SQLite 需 3.37+ 才支持 `STRICT`，运行期校验版本。

### 2.7 原文落盘

```text
1. os.replace 原子替换: replaced: b'hello', tmp gone: True
3. 跨目录 replace: cross-dir ok
4. 越界检查: '../escape.txt' inside_root=False; 'ab/../../escape.txt' inside_root=False
6. replace 覆盖已打开文件: blocked WinError 5
```

影响：内容寻址 + 同卷 `os.replace` 可保证读者不会看到半写文件；写入前用 `Path.resolve()` + `is_relative_to()` 做目录包含校验。Windows 上目标文件被其他进程打开时替换会失败，适配器如实抛出存储错误，不静默重试。

## 3. 保留与删除边界

本次**不实现**任何删除或保留期驱逐，也不提供清理命令：删除语义（本地原文、派生知识、日志及备份）尚未确定，[任务计划](../TASK_PLAN.md) §4 明确要求未确定前不提供破坏性清理。原文存储因此只有写入与读取，没有删除。

## 4. 未决事项（不在本子项）

- 保留期与驱逐策略：等云端副本条件明确后另定（V31）。
- 备份与恢复：S1-01.4。
- 幂等冲突、版本失配与事务中断的完整写入闭环：S1-01.3。
