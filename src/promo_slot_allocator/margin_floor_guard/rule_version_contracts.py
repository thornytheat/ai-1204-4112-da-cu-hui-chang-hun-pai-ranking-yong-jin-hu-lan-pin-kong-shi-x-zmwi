"""Data contracts for the independent, versioned margin-rule chain.

设计裁定（独立规则版本链 + 会场绑定松耦合）：
- 毛利规则是平台级运营资产，大促中途的“全站毛利红线急调”要求一次发布覆盖全部会场；
  若把规则整体编入各会场策略指纹（policy_hash），则每次急调都要逐会场换版，且切换中途
  失败会让不同会场停留在不同规则代际，无法保证“全站同一时刻只有一套有效底线”。
- 因此规则集独立成一条单调递增的版本链（margin_rule_set_versions），会场策略与规则版本
  之间通过 `venue_margin_bindings` 松耦合：策略指纹保持只描述坑位/紧迫度行为，规则版本
  以独立锚点绑定到会场，回执同时记录两套版本号并内嵌规则全量快照，历史回执无需回溯两套
  在线版本即可完整还原当时类目与命中规则。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

from promo_slot_allocator.core.promo_store import MarginViolationError, PromoAllocatorError
from promo_slot_allocator.margin_floor_guard.contracts import MarginRule

VALID_BINDING_SCOPES: tuple[str, ...] = ("venue", "global")


def canonical_rule_dicts(rules: list[MarginRule] | tuple[MarginRule, ...]) -> list[dict[str, Any]]:
    """Serialize rules into a deterministic, content-addressed canonical form."""
    ordered = sorted(rules, key=lambda r: r.rule_id)
    return [
        {
            "rule_id": r.rule_id,
            "scope_type": r.scope_type,
            "scope_value": r.scope_value,
            "priority": int(r.priority),
            "min_margin_rate": str(r.min_margin_rate),
            "min_commission_rate": str(r.min_commission_rate),
            "allow_ad_offset": bool(r.allow_ad_offset),
            "max_subsidy_ratio": str(r.max_subsidy_ratio),
            "action_on_breach": r.action_on_breach,
        }
        for r in ordered
    ]


def compute_rule_set_fingerprint(rules: list[MarginRule] | tuple[MarginRule, ...]) -> str:
    """SHA-256 (24-char) content fingerprint over the full canonical rule set."""
    raw = json.dumps(
        canonical_rule_dicts(rules),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


@dataclass(frozen=True)
class MarginRuleSetVersion:
    """One immutable node on the site-wide margin-rule version chain."""

    rule_set_version: int
    fingerprint: str
    rules: tuple[MarginRule, ...]
    change_note: str
    created_at: str
    status: str = "active"

    def validate(self) -> None:
        if self.rule_set_version < 1:
            raise MarginViolationError(
                f"rule_set_version must be >= 1, got {self.rule_set_version}"
            )
        if not self.rules:
            raise MarginViolationError("margin rule set must contain at least one rule")
        seen: set[str] = set()
        for rule in self.rules:
            rule.validate()
            if rule.rule_id in seen:
                raise MarginViolationError(f"duplicate rule_id in rule set: {rule.rule_id}")
            seen.add(rule.rule_id)
        recomputed = compute_rule_set_fingerprint(self.rules)
        if self.fingerprint and recomputed != self.fingerprint:
            raise MarginViolationError(
                "rule set fingerprint mismatch: "
                f"stored={self.fingerprint} computed={recomputed}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_set_version": self.rule_set_version,
            "fingerprint": self.fingerprint,
            "change_note": self.change_note,
            "created_at": self.created_at,
            "status": self.status,
            "rules": canonical_rule_dicts(self.rules),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MarginRuleSetVersion":
        raw_rules = payload.get("rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raise MarginViolationError("rule set payload requires a non-empty rules list")
        rules = tuple(MarginRule.from_dict(item) for item in raw_rules)
        fingerprint = str(
            payload.get("fingerprint") or compute_rule_set_fingerprint(rules)
        )
        version = cls(
            rule_set_version=int(payload["rule_set_version"]),
            fingerprint=fingerprint,
            rules=rules,
            change_note=str(payload.get("change_note", "")),
            created_at=str(payload.get("created_at", "")),
            status=str(payload.get("status", "active")),
        )
        version.validate()
        return version


@dataclass(frozen=True)
class MarginBinding:
    """Anchors a venue (or the global default) to exactly one active rule-set version."""

    venue_id: str
    rule_set_version: int
    fingerprint: str
    binding_scope: str
    updated_at: str

    def validate(self) -> None:
        if not self.venue_id.strip():
            raise PromoAllocatorError("binding venue_id cannot be empty", code="INVALID_MARGIN_BINDING")
        if self.binding_scope not in VALID_BINDING_SCOPES:
            raise PromoAllocatorError(
                f"invalid binding_scope: {self.binding_scope}", code="INVALID_MARGIN_BINDING"
            )
        if self.rule_set_version < 1:
            raise PromoAllocatorError(
                "bound rule_set_version must be >= 1", code="INVALID_MARGIN_BINDING"
            )


@dataclass(frozen=True)
class MarginRulePublishResult:
    """Result of appending a new node to the margin-rule version chain."""

    rule_set: MarginRuleSetVersion
    published_at: str
    bound_venues: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class MarginBindingSwitchResult:
    """Result of an atomic venue binding switch (with previous-version retention)."""

    venue_id: str
    previous_rule_set_version: int | None
    active_rule_set_version: int
    active_fingerprint: str
    switched: bool
    updated_at: str
    previous_fingerprint: str | None = None


@dataclass(frozen=True)
class MarginRuleRollbackResult:
    """Result of rolling a venue (or global default) back to a prior chain node."""

    venue_id: str
    rolled_back_from_version: int
    restored_rule_set_version: int
    restored_fingerprint: str
    updated_at: str
