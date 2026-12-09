"""稳定错误码与基础异常。

错误码由 application 维护：调用方按错误码或异常类型分支，不解析异常文本
（docs/EXTENSION_CONTRACTS.md 第 6 节、docs/PYTHON_STYLE.md 第 5 节）。

契约表中尚未出现抛出方的错误码（PROVIDER_TIMEOUT、INVALID_RESULT 等）随各自
模块一起加入：先有真实失败路径，再登记错误码，避免留下没有消费者的枚举成员和
空异常类。
"""

from __future__ import annotations

from enum import Enum


class ErrorCode(Enum):
    """跨层稳定错误码；成员值即日志与序列化使用的英文标识。"""

    INVALID_INPUT = "INVALID_INPUT"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    SOURCE_CHANGED = "SOURCE_CHANGED"
    SOURCE_RESTRICTED = "SOURCE_RESTRICTED"
    SOURCE_UNREADABLE = "SOURCE_UNREADABLE"
    REVISION_CONFLICT = "REVISION_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    STORAGE_FAILED = "STORAGE_FAILED"
    AUDIT_FAILED = "AUDIT_FAILED"
    PROVIDER_FAILED = "PROVIDER_FAILED"
    INVALID_RESULT = "INVALID_RESULT"


class ExperienceCoreError(Exception):
    """本项目异常基类，携带稳定错误码。

    ``message`` 只用于诊断，不保证稳定，也不应作为业务分支依据；
    面向用户的文案由展示层按错误码生成。
    """

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class InvalidInputError(ExperienceCoreError):
    """输入、配置或载荷不符合契约。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.INVALID_INPUT, message)


class ProviderFailedError(ExperienceCoreError):
    """模型请求失败；消息不包含凭据、输入或服务端响应正文。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.PROVIDER_FAILED, message)


class InvalidResultError(ExperienceCoreError):
    """模型结果不满足日程输入契约。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.INVALID_RESULT, message)


class PermissionDeniedError(ExperienceCoreError):
    """调用方缺少所需权限。

    权限来自可信调用上下文，不接受载荷自报的角色
    （docs/EXTENSION_CONTRACTS.md 第 2 节）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.PERMISSION_DENIED, message)


class SourceChangedError(ExperienceCoreError):
    """清点之后来源内容发生变化。

    读取必须**拒绝把旧定位与新正文搭配**：调用方应重新清点该来源，而不是用
    旧定位接受新内容（docs/EXTENSION_CONTRACTS.md 第 3 节、第 6 节）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.SOURCE_CHANGED, message)


class SourceRestrictedError(ExperienceCoreError):
    """来源内容被判定为受限，不得进入普通处理。

    受限正文不返回给普通清单，也不发送模型；调用方只应处理元信息
    （docs/EXTENSION_CONTRACTS.md 第 6 节、验收标准 V04）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.SOURCE_RESTRICTED, message)


class SourceUnreadableError(ExperienceCoreError):
    """来源无法读取，并**携带具体原因**。

    ``reason`` 是领域层的失败分类（``ReadFailure``）。契约要求坏编码、超限、非文件
    等原因**分别**报告；若调用方只能拿到一个笼统的「读不了」，就无法据原因决定
    下一步（重新清点、转人工、还是放弃）。
    """

    def __init__(self, message: str, *, reason: object) -> None:
        super().__init__(ErrorCode.SOURCE_UNREADABLE, message)
        self.reason = reason


class RevisionConflictError(ExperienceCoreError):
    """基础修订与当前状态不符。

    并发失配保留既有资产与提案并报告冲突，不采用静默最后写入覆盖
    （docs/CODING_STANDARDS.md 第 3 节）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.REVISION_CONFLICT, message)


class IdempotencyConflictError(ExperienceCoreError):
    """同键不同载荷：幂等键已被另一次请求占用。

    重试必须重新读取当前状态后明确重提，不能覆盖既有结果
    （docs/EXTENSION_CONTRACTS.md 第 2 节）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.IDEMPOTENCY_CONFLICT, message)


class StorageFailedError(ExperienceCoreError):
    """无法可靠持久化或读取存储。

    调用方必须显式报告；不得把存储故障返回成「成功但没有数据」
    （docs/EXTENSION_CONTRACTS.md 第 6 节、docs/CODING_STANDARDS.md 第 5 节）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.STORAGE_FAILED, message)


class AuditFailedError(ExperienceCoreError):
    """正式变更的审计事件无法写入。

    审计事件与业务写入同事务；事件写不进去就整体回滚，不声称工作已完整留痕
    （docs/CODING_STANDARDS.md 第 5 节）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.AUDIT_FAILED, message)
