"""来源身份判定：把清点结果归入经历，不靠正文哈希替代身份。

依据 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3 与
[S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §4：

- 路径用于定位，内容指纹用于变化检测，**两者都不单独证明同一经历**。
- 身份不确定时显式留待裁定；**不静默合并**，也不静默新建。
- 不同经历同文必须保留为不同经历（验收 V01）。

判定顺序（先强后弱）：

1. **可核对的声明标识**（材料自带 ``source:`` 之类）——最强依据。
2. **可信上游引用**：AI 派生材料指向的上游若已登记，则挂到该经历。
3. **同路径同内容**：同一文件位置、内容指纹一致 → 复用（同源同版本重试）。
4. **同路径不同内容**：同一文件位置、内容变了 → 该经历的新版本。
5. 其余（含「同文不同路径」）→ 留待裁定或作为新经历，**绝不因正文相同而合并**。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from experience_core.domain.identity import (
    DeclaredIdentity,
    ExperienceRole,
    IdentityDecision,
    SnapshotVersion,
)
from experience_core.errors import InvalidInputError


@dataclass(frozen=True, slots=True)
class KnownExperience:
    """已登记经历的最小视图；供判定使用，不含正文。"""

    experience_id: str
    content_fingerprint: str
    locator: str
    source_version: int


class ExperienceLookup(Protocol):
    """判定所需的只读查询；由应用层用真实存储实现。"""

    def by_declared_identifier(self, identifier: str) -> str | None: ...

    def by_locator(self, locator: str) -> KnownExperience | None: ...

    def by_fingerprint(self, content_fingerprint: str) -> tuple[KnownExperience, ...]: ...


@dataclass(frozen=True, slots=True)
class IdentityVerdict:
    """一次身份判定的完整结论。

    ``review_reason`` 非空时 ``decision`` 必为 ``NEEDS_REVIEW``，且**不给出**
    experience_id：不确定时既不合并也不新建，交由人工裁定。
    """

    decision: IdentityDecision
    role: ExperienceRole
    experience_id: str | None
    basis: str
    review_reason: str | None = None

    def __post_init__(self) -> None:
        if self.decision is IdentityDecision.NEEDS_REVIEW:
            if not self.review_reason:
                raise InvalidInputError("a needs-review verdict must state a reason")
            if self.experience_id is not None:
                raise InvalidInputError("a needs-review verdict must not pick an experience")
        elif self.review_reason is not None:
            raise InvalidInputError("only needs-review verdicts carry a review reason")
        if self.decision is IdentityDecision.NEW_EXPERIENCE and self.experience_id is not None:
            raise InvalidInputError("a new experience must not carry an existing identifier")


def _role_for(*, is_ai_derived: bool, upstream_resolved: bool) -> ExperienceRole:
    """按材料性质与**上游是否真的解析到**决定角色。

    只有确实解析到上游的派生材料才算 ``SUMMARY``；写了引用但解析不到的仍属未解析。
    直接材料永远是 ``PRIMARY``。
    """
    if not is_ai_derived:
        return ExperienceRole.PRIMARY
    return ExperienceRole.SUMMARY if upstream_resolved else ExperienceRole.UNRESOLVED


def decide_identity(
    *,
    declared: DeclaredIdentity,
    snapshot: SnapshotVersion,
    lookup: ExperienceLookup,
    is_ai_derived: bool,
) -> IdentityVerdict:
    """判定一份材料的身份。

    ``is_ai_derived`` 决定材料性质；角色取决于**上游是否真的解析得到**——写了引用
    却对不上任何已登记来源时，它仍是未解析的派生材料，不能算作已关联的总结
    （验收 V02：不虚增独立证据）。
    """
    # ① 可核对的声明标识：材料自己说明了它属于哪次经历。
    if declared.identifier:
        declared_match = lookup.by_declared_identifier(declared.identifier)
        role = _role_for(is_ai_derived=is_ai_derived, upstream_resolved=declared_match is not None)
        if declared_match is not None:
            return IdentityVerdict(
                decision=IdentityDecision.LINK_EXISTING,
                role=role,
                experience_id=declared_match,
                basis=f"declared identifier {declared.identifier}",
            )
        return IdentityVerdict(
            decision=IdentityDecision.NEW_EXPERIENCE,
            role=role,
            experience_id=None,
            basis=f"declared identifier {declared.identifier}",
        )

    # ② 上游引用：逐个解析，**不允许任选一个**。
    #
    # 派生材料可以引用多个上游；它们若分属不同经历，说明材料本身归属不明（例如
    # 汇总了多次对话）。按下标取第一个会让归属随引用书写顺序变化——同一份材料换个
    # 顺序就换一个经历，这比报「不确定」更糟。因此：
    #   - 全部解析到同一经历 → 关联；
    #   - 解析到多个不同经历 → 待裁定并列出冲突；
    #   - 写了引用却一个也解析不出 → 待裁定，且角色保持未解析。
    resolved: list[str] = []
    unresolved: list[str] = []
    for upstream in declared.upstream_locators:
        upstream_match = lookup.by_locator(upstream)
        if upstream_match is None:
            unresolved.append(upstream)
        elif upstream_match.experience_id not in resolved:
            resolved.append(upstream_match.experience_id)

    role = _role_for(is_ai_derived=is_ai_derived, upstream_resolved=bool(resolved))
    if len(resolved) > 1:
        return IdentityVerdict(
            decision=IdentityDecision.NEEDS_REVIEW,
            role=role,
            experience_id=None,
            basis="upstream references point at different experiences",
            review_reason=(
                "upstream references belong to different experiences "
                f"({', '.join(sorted(resolved))}); the material cannot be attributed to "
                "one of them automatically"
            ),
        )
    if resolved and unresolved:
        # 部分可解析：可能是同一经历的多层引用，也可能漏了上游。不擅自合并。
        return IdentityVerdict(
            decision=IdentityDecision.NEEDS_REVIEW,
            role=role,
            experience_id=None,
            basis="some upstream references could not be resolved",
            review_reason=(
                f"unresolved upstream references: {', '.join(sorted(unresolved))}; cannot "
                "confirm the material belongs to the resolved experience"
            ),
        )
    if resolved:
        return IdentityVerdict(
            decision=IdentityDecision.LINK_EXISTING,
            role=role,
            experience_id=resolved[0],
            basis=f"upstream reference {declared.upstream_locators[0]}",
        )
    if unresolved:
        # 写了上游但一个也解析不出：明确报未解析，**不得**当成已关联总结。
        return IdentityVerdict(
            decision=IdentityDecision.NEEDS_REVIEW,
            role=role,
            experience_id=None,
            basis="all upstream references are unresolved",
            review_reason=(
                f"upstream references not found: {', '.join(sorted(unresolved))}; "
                "the derivation cannot be traced"
            ),
        )

    # ③④ 同路径：位置相同才谈得上「同源同版本」或「同源新版本」。
    same_path = lookup.by_locator(snapshot.locator)
    if same_path is not None:
        if same_path.content_fingerprint == snapshot.content_fingerprint:
            return IdentityVerdict(
                decision=IdentityDecision.LINK_EXISTING,
                role=role,
                experience_id=same_path.experience_id,
                basis="same locator and identical content",
            )
        return IdentityVerdict(
            decision=IdentityDecision.LINK_EXISTING,
            role=role,
            experience_id=same_path.experience_id,
            basis="same locator with changed content (new version)",
        )

    # ⑤ 正文相同但位置不同：可能是同一经历的副本，也可能是不同经历恰巧同文。
    # 单凭内容指纹无法区分，因此留待裁定——这正是「不同经历同文必须保留」的落点。
    same_content = lookup.by_fingerprint(snapshot.content_fingerprint)
    if same_content:
        others = ", ".join(sorted(item.experience_id for item in same_content))
        return IdentityVerdict(
            decision=IdentityDecision.NEEDS_REVIEW,
            role=role,
            experience_id=None,
            basis="content matches an existing source at a different locator",
            review_reason=(
                "identical content at a different locator; cannot tell whether this is the "
                f"same experience copied elsewhere or a different experience with identical "
                f"text (matches: {others})"
            ),
        )

    return IdentityVerdict(
        decision=IdentityDecision.NEW_EXPERIENCE,
        role=role,
        experience_id=None,
        basis="no declared identifier, upstream reference or existing locator",
    )
