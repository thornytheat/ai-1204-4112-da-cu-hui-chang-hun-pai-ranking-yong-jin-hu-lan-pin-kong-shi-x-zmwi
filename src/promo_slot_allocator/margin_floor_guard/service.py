"""Service facade for gross-margin and commission guardrail evaluation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from promo_slot_allocator.margin_floor_guard.commission_arbitrator import (
    evaluate_listing_guard,
)
from promo_slot_allocator.margin_floor_guard.contracts import (
    GuardAuditReport,
    GuardVerdict,
    MarginRule,
)
from promo_slot_allocator.margin_floor_guard.rule_set_cache import MarginRuleSetCache
from promo_slot_allocator.margin_floor_guard.rule_version_contracts import (
    MarginRuleSetVersion,
    compute_rule_set_fingerprint,
)
from promo_slot_allocator.multitask_bid_ranker.contracts import ScoredListing


class MarginFloorGuardService:
    """Evaluates ranked listings against hierarchical Decimal margin & commission rules."""

    def __init__(
        self,
        rules: list[MarginRule],
        *,
        gateway_fee_rate: Decimal = Decimal("0.006"),
        rule_set_version: int | None = None,
        rule_set_cache: MarginRuleSetCache | None = None,
    ) -> None:
        for rule in rules:
            rule.validate()
        self._rules: list[MarginRule] = list(rules)
        self.gateway_fee_rate = Decimal(str(gateway_fee_rate))
        # Version-chain metadata; None preserves the legacy in-memory-only behavior.
        self.rule_set_version = rule_set_version
        self._fingerprint = (
            compute_rule_set_fingerprint(self._rules) if self._rules else ""
        )
        self._cache = rule_set_cache

    @classmethod
    def from_config_dicts(
        cls,
        rule_dicts: list[dict[str, Any]],
        *,
        gateway_fee_rate: str = "0.006",
        rule_set_version: int | None = None,
        rule_set_cache: MarginRuleSetCache | None = None,
    ) -> "MarginFloorGuardService":
        parsed = [MarginRule.from_dict(item) for item in rule_dicts]
        return cls(
            parsed,
            gateway_fee_rate=Decimal(gateway_fee_rate),
            rule_set_version=rule_set_version,
            rule_set_cache=rule_set_cache,
        )

    @classmethod
    def from_rule_set(
        cls,
        rule_set: MarginRuleSetVersion,
        *,
        gateway_fee_rate: Decimal = Decimal("0.006"),
        rule_set_cache: MarginRuleSetCache | None = None,
    ) -> "MarginFloorGuardService":
        return cls(
            list(rule_set.rules),
            gateway_fee_rate=gateway_fee_rate,
            rule_set_version=rule_set.rule_set_version,
            rule_set_cache=rule_set_cache,
        )

    @property
    def rules(self) -> tuple[MarginRule, ...]:
        return tuple(self._rules)

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def register_rule(self, rule: MarginRule) -> None:
        """Add or replace a margin guardrail rule by rule_id."""
        rule.validate()
        self._rules = [r for r in self._rules if r.rule_id != rule.rule_id]
        self._rules.append(rule)
        self._fingerprint = compute_rule_set_fingerprint(self._rules)

    def evaluate_single(
        self,
        listing: ScoredListing,
        *,
        gateway_fee_rate: Decimal | None = None,
        venue_id: str | None = None,
    ) -> GuardVerdict:
        """Evaluate a single scored listing (cache-backed when a venue epoch is supplied)."""
        fee_rate = self.gateway_fee_rate if gateway_fee_rate is None else gateway_fee_rate
        if self._cache is None or venue_id is None:
            return evaluate_listing_guard(listing, self._rules, gateway_fee_rate=fee_rate)

        cache_key = f"{listing.candidate.sku_id}|{fee_rate}"
        cached = self._cache.get(venue_id, self._fingerprint, cache_key)
        if isinstance(cached, GuardVerdict):
            return cached
        verdict = evaluate_listing_guard(listing, self._rules, gateway_fee_rate=fee_rate)
        self._cache.put(venue_id, self._fingerprint, cache_key, verdict)
        return verdict

    def evaluate_batch(
        self,
        listings: list[ScoredListing] | tuple[ScoredListing, ...],
        *,
        gateway_fee_rate: Decimal | None = None,
        venue_id: str | None = None,
    ) -> GuardAuditReport:
        """Evaluate all ranked candidates and partition into approved, demoted, blocked."""
        fee_rate = self.gateway_fee_rate if gateway_fee_rate is None else gateway_fee_rate
        verdicts: list[GuardVerdict] = []
        approved: list[GuardVerdict] = []
        demoted: list[GuardVerdict] = []
        blocked: list[GuardVerdict] = []

        for item in listings:
            outcome = self.evaluate_single(
                item,
                gateway_fee_rate=fee_rate,
                venue_id=venue_id,
            )
            verdicts.append(outcome)
            if outcome.verdict == "APPROVED":
                approved.append(outcome)
            elif outcome.verdict == "DEMOTED":
                demoted.append(outcome)
            else:
                blocked.append(outcome)

        approved.sort(key=lambda v: (-v.adjusted_score, v.listing.candidate.sku_id))
        demoted.sort(key=lambda v: (-v.adjusted_score, v.listing.candidate.sku_id))
        blocked.sort(key=lambda v: v.listing.candidate.sku_id)

        return GuardAuditReport(
            verdicts=tuple(verdicts),
            approved_listings=tuple(approved),
            demoted_listings=tuple(demoted),
            blocked_listings=tuple(blocked),
            total_evaluated=len(verdicts),
        )
