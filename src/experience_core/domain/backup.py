"""备份与保留期的领域概念。

对应 [验收标准](../../docs/ACCEPTANCE_v0.3.md) V30、V31 与
[方案 §7](../../Human_AI_Shared_Core_Codex_Handoff_v0.3.md)（保存、同步与扩展）：

- **备份**是正式状态的一份一致快照，恢复到**新目录**；原目录不被破坏。
- **保留期**只约束本地原文副本的**驱逐**。云端未接通时没有任何合规的驱逐依据，
  因此「已满 30 天」本身不足以删除任何原文（V31）。

这里刻意**不提供删除接口**：删除语义（本地原文、派生知识、日志及备份）在
[任务计划](../TASK_PLAN.md) §4 明确「未确定前不提供破坏性清理」。因此本模块
只能**判定**「哪些原文已到可驱逐条件」，不能执行驱逐——当前没有任何条件成立。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from experience_core.errors import InvalidInputError

# 本地原文副本的保留期（天）。首版定义来自方案 §7：本地从导入或最近一次
# 查看起保留 30 天，重要原文可手动固定。
DEFAULT_RETENTION_DAYS = 30


class CloudCopyState(StrEnum):
    """云端副本的状态。

    只有 ``CONFIRMED`` 才可能构成驱逐依据；``UNKNOWN``（尚未接通）不是「没有」，
    也不是「有」——按未知处理，不得据此驱逐。
    """

    # 已确认云端存在完整副本。
    CONFIRMED = "confirmed"
    # 尚未接通或无法确认；一律按未知处理。
    UNKNOWN = "unknown"


class RetentionVerdict(StrEnum):
    """对一份原文的保留期判定结果。"""

    # 保留期内，不涉及驱逐。
    WITHIN_RETENTION = "within_retention"
    # 已满保留期，但云端副本未确认：必须继续保留。
    RETAIN_NO_CLOUD_COPY = "retain_no_cloud_copy"
    # 已满保留期且云端副本已确认。
    ELIGIBLE = "eligible"
    # 被用户手动固定，不驱逐。
    PINNED = "pinned"


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """保留期策略：保留天数与云端副本状态。

    ``cloud_copy`` 默认为 ``UNKNOWN``，与「云端尚未接通」的当前现实一致。
    """

    retention_days: int = DEFAULT_RETENTION_DAYS
    cloud_copy: CloudCopyState = CloudCopyState.UNKNOWN

    def __post_init__(self) -> None:
        if isinstance(self.retention_days, bool) or not isinstance(self.retention_days, int):
            raise InvalidInputError("retention_days must be an integer")
        if self.retention_days <= 0:
            raise InvalidInputError("retention_days must be positive")


def evaluate_retention(
    *,
    policy: RetentionPolicy,
    stored_at: datetime,
    now: datetime,
    pinned: bool = False,
) -> RetentionVerdict:
    """判定一份原文在保留期上的状态；**不执行任何删除**。

    判定顺序：手动固定 → 保留期内 → 云端副本未确认（继续保留）→ 可驱逐。
    云端未接通时永远得不出 ``ELIGIBLE``，这是 V31 要求的正面保证。
    """
    if stored_at.tzinfo is None or now.tzinfo is None:
        raise InvalidInputError("retention timestamps must be timezone-aware")
    if pinned:
        return RetentionVerdict.PINNED
    if now < stored_at + timedelta(days=policy.retention_days):
        return RetentionVerdict.WITHIN_RETENTION
    if policy.cloud_copy is not CloudCopyState.CONFIRMED:
        return RetentionVerdict.RETAIN_NO_CLOUD_COPY
    return RetentionVerdict.ELIGIBLE
