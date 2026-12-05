"""Data contracts for persistent slot allocation receipts and pipeline orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from promo_slot_allocator.slot_constraint_solver.contracts import AllocatedSlotItem


@dataclass(frozen=True)
class GuardBlockRecord:
    """Persisted record of a candidate blocked by margin/commission guardrails."""

    sku_id: str
    brand_id: str
    rule_id: str
    verdict: str
    net_margin_rate: str
    reason: str
    category: str = ""
    matched_rule_ids: tuple[str, ...] = ()
    rule_snapshot: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "brand_id": self.brand_id,
            "category": self.category,
            "rule_id": self.rule_id,
            "matched_rule_ids": list(self.matched_rule_ids),
            "verdict": self.verdict,
            "net_margin_rate": self.net_margin_rate,
            "reason": self.reason,
            "rule_snapshot": dict(self.rule_snapshot) if self.rule_snapshot else None,
        }


@dataclass(frozen=True)
class AllocationReceipt:
    """Immutable receipt persisted to SQLite WAL after each allocation run."""

    receipt_id: str
    request_id: str
    venue_id: str
    campaign_id: str
    policy_version: int
    policy_hash: str
    total_slots: int
    allocated_slots: int
    blocked_count: int
    degraded_reason: str | None
    payload_digest: str
    metrics: dict[str, Any]
    slots: tuple[AllocatedSlotItem, ...]
    guard_blocks: tuple[GuardBlockRecord, ...]
    created_at: str
    idempotent_replay: bool = False
    margin_rule_set_version: int | None = None
    margin_rule_fingerprint: str | None = None
    margin_rule_snapshot: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "venue_id": self.venue_id,
            "campaign_id": self.campaign_id,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "margin_rule_set_version": self.margin_rule_set_version,
            "margin_rule_fingerprint": self.margin_rule_fingerprint,
            "margin_rule_snapshot": [dict(r) for r in self.margin_rule_snapshot],
            "total_slots": self.total_slots,
            "allocated_slots": self.allocated_slots,
            "blocked_count": self.blocked_count,
            "degraded_reason": self.degraded_reason,
            "payload_digest": self.payload_digest,
            "metrics": dict(self.metrics),
            "slots": [item.to_dict() for item in self.slots],
            "guard_blocks": [blk.to_dict() for blk in self.guard_blocks],
            "created_at": self.created_at,
            "idempotent_replay": self.idempotent_replay,
        }


@dataclass(frozen=True)
class ReceiptQueryFilter:
    """Query criteria for listing allocation receipts from SQLite WAL."""

    venue_id: str | None = None
    campaign_id: str | None = None
    policy_version: int | None = None
    margin_rule_set_version: int | None = None
    limit: int = 20


@dataclass(frozen=True)
class VenueRunBundle:
    """Full end-to-end execution result spanning all 7 modules."""

    receipt: AllocationReceipt
    intent_profile: dict[str, Any]
    channel_quotas: dict[str, int]
    rejected_reasons: dict[str, str]
    suppressed_expired_skus: tuple[str, ...]
    urgency_cache_stats: dict[str, Any]
    brand_usage_after: dict[str, int] = field(default_factory=dict)
    margin_rule_cache_stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": self.receipt.to_dict(),
            "intent_profile": dict(self.intent_profile),
            "channel_quotas": dict(self.channel_quotas),
            "rejected_reasons": dict(self.rejected_reasons),
            "suppressed_expired_skus": list(self.suppressed_expired_skus),
            "urgency_cache_stats": dict(self.urgency_cache_stats),
            "brand_usage_after": dict(self.brand_usage_after),
            "margin_rule_cache_stats": dict(self.margin_rule_cache_stats),
        }


@dataclass(frozen=True)
class LedgerSummary:
    """Aggregate summary across persisted allocation receipts."""

    total_receipts: int
    total_allocated_slots: int
    total_blocked_candidates: int
    policy_versions_seen: tuple[int, ...]
    degraded_runs: int
    margin_rule_versions_seen: tuple[int, ...] = ()
