"""Gross-margin and commission floor guardrail using Decimal arithmetic."""

from __future__ import annotations

from promo_slot_allocator.margin_floor_guard.contracts import (
    VALID_GUARD_VERDICTS,
    CommissionBreakdown,
    GuardAuditReport,
    GuardVerdict,
    MarginRule,
)
from promo_slot_allocator.margin_floor_guard.rule_set_cache import MarginRuleSetCache
from promo_slot_allocator.margin_floor_guard.rule_version_contracts import (
    MarginBinding,
    MarginBindingSwitchResult,
    MarginRulePublishResult,
    MarginRuleRollbackResult,
    MarginRuleSetVersion,
    compute_rule_set_fingerprint,
)
from promo_slot_allocator.margin_floor_guard.rule_version_registry import (
    GLOBAL_BINDING_VENUE,
    MarginRuleRegistry,
)
from promo_slot_allocator.margin_floor_guard.service import MarginFloorGuardService

__all__ = [
    "VALID_GUARD_VERDICTS",
    "CommissionBreakdown",
    "GuardAuditReport",
    "GuardVerdict",
    "MarginRule",
    "MarginFloorGuardService",
    "MarginRuleRegistry",
    "MarginRuleSetCache",
    "MarginRuleSetVersion",
    "MarginBinding",
    "MarginBindingSwitchResult",
    "MarginRulePublishResult",
    "MarginRuleRollbackResult",
    "GLOBAL_BINDING_VENUE",
    "compute_rule_set_fingerprint",
]
