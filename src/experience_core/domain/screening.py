"""敏感分流：疑似凭据的受限判定。

依据 [S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §4「敏感分流」与验收
[V04](../../docs/ACCEPTANCE_v0.3.md)：

> 疑似内容分流到受限暂存，不发送模型或进入普通检索；误报可人工处理。
> 报告检测限制，**不宣称零漏检**。

因此本模块刻意只做**少量可解释的规则**，并且：

- 每条命中都记录**匹配原因**，便于人工判断与解除误报。
- 报告检测限制：这是启发式筛查，不是保证。调用方不得把它当作「绝无秘密」的证明
  （[来源契约](../../docs/EXTENSION_CONTRACTS.md) §3）。
- 受限内容的**正文不进入普通清单**，只保留必要元信息。
- 本模块不建设凭据管理器：命中只做分流，不解析、不存储、不回显凭据本身。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.errors import InvalidInputError


class ScreeningReason(StrEnum):
    """命中受限规则的具体原因；供人工判断与解除误报。"""

    PRIVATE_KEY_BLOCK = "private_key_block"
    API_KEY_ASSIGNMENT = "api_key_assignment"
    PASSWORD_ASSIGNMENT = "password_assignment"
    CONNECTION_STRING = "connection_string"
    BEARER_TOKEN = "bearer_token"


# 每条规则：原因 + 可解释的模式。模式只用于**判定是否受限**，不回显命中内容。
_RULES: Final[tuple[tuple[ScreeningReason, re.Pattern[str]], ...]] = (
    (
        ScreeningReason.PRIVATE_KEY_BLOCK,
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ),
    (
        ScreeningReason.API_KEY_ASSIGNMENT,
        re.compile(r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token)\b\s*[:=]\s*\S{8,}"),
    ),
    (
        ScreeningReason.PASSWORD_ASSIGNMENT,
        re.compile(r"(?i)\b(password|passwd|pwd)\b\s*[:=]\s*\S{4,}"),
    ),
    (
        ScreeningReason.CONNECTION_STRING,
        re.compile(r"(?i)\b\w+://[^\s:]+:[^\s@]+@"),
    ),
    (
        ScreeningReason.BEARER_TOKEN,
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
    ),
)

# 检测限制的如实陈述；随判定结果一并交给调用方记录。
DETECTION_LIMITS: Final = (
    "启发式规则筛查，只覆盖少量可解释模式；不构成零漏检保证，未命中不等于内容安全。"
)


@dataclass(frozen=True, slots=True)
class ScreeningResult:
    """一次筛查的结果。

    ``reasons`` 为空表示**未命中**规则，不表示内容已确认无害。
    ``detail`` 只描述命中了哪类模式，**不含**命中的具体文本——避免把疑似凭据
    复制到日志或清单里。
    """

    restricted: bool
    reasons: tuple[ScreeningReason, ...] = ()
    detail: str = ""

    def __post_init__(self) -> None:
        if self.restricted and not self.reasons:
            raise InvalidInputError("a restricted result must record at least one reason")
        if not self.restricted and self.reasons:
            raise InvalidInputError("a non-restricted result must not carry reasons")


def screen_text(text: str) -> ScreeningResult:
    """判定文本是否疑似包含凭据。

    只报告命中的**规则类别**，不返回命中文本本身：受限正文不得进入普通清单、
    检索或模型输入，也不应被复制进日志。
    """
    if not isinstance(text, str):
        raise InvalidInputError("screening input must be text")
    reasons: list[ScreeningReason] = []
    for reason, pattern in _RULES:
        if pattern.search(text) and reason not in reasons:
            reasons.append(reason)
    if not reasons:
        return ScreeningResult(restricted=False)
    labels = "、".join(reason.value for reason in reasons)
    return ScreeningResult(
        restricted=True,
        reasons=tuple(reasons),
        detail=f"命中受限规则：{labels}",
    )
