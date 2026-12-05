"""End-to-end 7-module pipeline orchestrator and SQLite WAL receipt service."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from promo_slot_allocator.brand_freq_capper.contracts import (
    CampaignPolicySpec,
    PolicyPublishResult,
)
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.campaign_intent_scorer.contracts import PromoIntentFeature
from promo_slot_allocator.campaign_intent_scorer.service import CampaignIntentService
from promo_slot_allocator.core.promo_store import PromoSQLiteStore, load_promo_config
from promo_slot_allocator.countdown_urgency_decay.service import CountdownUrgencyService
from promo_slot_allocator.margin_floor_guard.contracts import MarginRule
from promo_slot_allocator.margin_floor_guard.rule_set_cache import MarginRuleSetCache
from promo_slot_allocator.margin_floor_guard.rule_version_contracts import (
    MarginBindingSwitchResult,
    MarginRulePublishResult,
    MarginRuleRollbackResult,
    MarginRuleSetVersion,
)
from promo_slot_allocator.margin_floor_guard.rule_version_registry import (
    GLOBAL_BINDING_VENUE,
    MarginRuleRegistry,
)
from promo_slot_allocator.margin_floor_guard.service import MarginFloorGuardService
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing
from promo_slot_allocator.multitask_bid_ranker.service import MultitaskBidRankerService
from promo_slot_allocator.promo_receipt_store.contracts import (
    AllocationReceipt,
    LedgerSummary,
    ReceiptQueryFilter,
    VenueRunBundle,
)
from promo_slot_allocator.promo_receipt_store.receipt_ledger import SQLiteReceiptLedger
from promo_slot_allocator.slot_constraint_solver.contracts import SlotAllocationRequest
from promo_slot_allocator.slot_constraint_solver.service import SlotConstraintSolverService


class PromoReceiptService:
    """Orchestrates M1..M7 and persists receipts, policy versions, and brand cap usage."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        config_path: str | Path | None = None,
    ) -> None:
        self.config = load_promo_config(config_path)
        self.store = PromoSQLiteStore(db_path)

        self.intent_service = CampaignIntentService(
            base_temperature=float(self.config.get("intent_temperature", 1.15))
        )
        self.ranker_service = MultitaskBidRankerService(
            ips_propensity_floor=float(self.config.get("ips_propensity_floor", 0.08)),
            ips_max_weight=float(self.config.get("ips_max_weight", 8.0)),
        )
        # M3 margin guard starts from the config bootstrap rules; the version chain
        # becomes authoritative once seeded below.
        bootstrap_rules = [
            MarginRule.from_dict(item) for item in self.config.get("margin_rules", [])
        ]
        self.margin_rule_cache = MarginRuleSetCache()
        self.margin_registry = MarginRuleRegistry(self.store)
        self.margin_service = MarginFloorGuardService(
            bootstrap_rules,
            gateway_fee_rate=Decimal(
                self.config.get("default_policy", {}).get("gateway_fee_rate", "0.006")
            ),
            rule_set_cache=self.margin_rule_cache,
        )
        self._seed_bootstrap_rule_set(bootstrap_rules)

        self.capper_service = BrandFreqCapperService(self.store)
        self.urgency_service = CountdownUrgencyService(self.capper_service)
        self.solver_service = SlotConstraintSolverService(self.capper_service)
        self.ledger = SQLiteReceiptLedger(self.store)

        default_policy_raw = self.config.get("default_policy")
        if isinstance(default_policy_raw, dict):
            self.capper_service.ensure_default_policy(
                CampaignPolicySpec.from_dict(default_policy_raw)
            )

    def _seed_bootstrap_rule_set(self, bootstrap_rules: list[MarginRule]) -> None:
        """Seed chain v1 from config and bind the global default if no binding exists."""
        if not bootstrap_rules:
            return
        existing = self.margin_registry.list_rule_set_versions()
        if not existing:
            rule_set = self.margin_registry.publish_rule_set(
                bootstrap_rules,
                change_note="bootstrap from promo_slots.json",
            )
            if self.margin_registry.resolve_binding(GLOBAL_BINDING_VENUE) is None:
                self.margin_registry.bind_venue(
                    GLOBAL_BINDING_VENUE,
                    rule_set.rule_set_version,
                    binding_scope="global",
                )
            self.margin_service = MarginFloorGuardService.from_rule_set(
                rule_set,
                gateway_fee_rate=Decimal(
                    self.config.get("default_policy", {}).get("gateway_fee_rate", "0.006")
                ),
                rule_set_cache=self.margin_rule_cache,
            )

    # ------------------------------------------------- margin rule version-chain API
    def publish_margin_rule_set(
        self,
        rule_dicts: list[dict[str, Any]],
        *,
        change_note: str = "",
        bind_venues: list[str] | tuple[str, ...] | None = None,
        bind_global: bool = False,
    ) -> MarginRulePublishResult:
        """Append a new margin-rule chain node and atomically (re)bind venues/global.

        Publishing the chain node and moving binding pointers run as separate
        transactions; a failed binding leaves the previous binding intact, so the
        venue keeps its prior effective floor (no half-switched state).
        """
        rules = [MarginRule.from_dict(item) for item in rule_dicts]
        rule_set = self.margin_registry.publish_rule_set(rules, change_note=change_note)
        bound: list[str] = []
        if bind_global:
            self.margin_registry.bind_venue(
                GLOBAL_BINDING_VENUE,
                rule_set.rule_set_version,
                binding_scope="global",
            )
            self.margin_rule_cache.invalidate_venue(GLOBAL_BINDING_VENUE)
            bound.append(GLOBAL_BINDING_VENUE)
        for venue_id in bind_venues or ():
            self.margin_registry.bind_venue(
                str(venue_id), rule_set.rule_set_version, binding_scope="venue"
            )
            self.margin_rule_cache.invalidate_venue(str(venue_id))
            bound.append(str(venue_id))
        return MarginRulePublishResult(
            rule_set=rule_set,
            published_at=rule_set.created_at,
            bound_venues=tuple(bound),
        )

    def switch_venue_margin_binding(
        self,
        venue_id: str,
        rule_set_version: int,
    ) -> MarginBindingSwitchResult:
        """Atomically switch one venue to an existing rule-set version."""
        result = self.margin_registry.bind_venue(
            venue_id, rule_set_version, binding_scope="venue"
        )
        if result.switched:
            self.margin_rule_cache.invalidate_venue(venue_id)
        return result

    def rollback_venue_margin_rules(
        self,
        venue_id: str,
        target_rule_set_version: int,
    ) -> MarginRuleRollbackResult:
        """Roll a venue binding back to a prior chain node and invalidate stale cache."""
        result = self.margin_registry.rollback_binding(venue_id, target_rule_set_version)
        self.margin_rule_cache.invalidate_venue(venue_id)
        return result

    def get_active_margin_rule_set(self, venue_id: str) -> MarginRuleSetVersion | None:
        return self.margin_registry.load_active_rule_set(venue_id)

    def list_margin_rule_versions(self) -> tuple[MarginRuleSetVersion, ...]:
        return self.margin_registry.list_rule_set_versions()

    def list_margin_bindings(self):
        return self.margin_registry.list_bindings()

    def _resolve_guard_service(
        self,
        venue_id: str,
        gateway_fee_rate: Decimal,
    ) -> tuple[MarginFloorGuardService, MarginRuleSetVersion | None]:
        """Build the guard service from the venue's bound rule-set version."""
        rule_set = self.margin_registry.load_active_rule_set(venue_id)
        if rule_set is None:
            return self.margin_service, None
        service = MarginFloorGuardService.from_rule_set(
            rule_set,
            gateway_fee_rate=gateway_fee_rate,
            rule_set_cache=self.margin_rule_cache,
        )
        return service, rule_set


    def publish_campaign_policy(
        self,
        payload: dict[str, Any],
        *,
        supersede_same_campaign: bool = False,
    ) -> PolicyPublishResult:
        """Publish a new campaign policy version into SQLite WAL (propagates to M5/M6/M7)."""
        spec = CampaignPolicySpec.from_dict(payload)
        return self.capper_service.publish_policy(
            spec,
            supersede_same_campaign=supersede_same_campaign,
        )

    def allocate_venue_slots(self, payload: dict[str, Any]) -> VenueRunBundle:
        """Execute M1->M2->M3->M4->M5->M6->M4(reserve)->M7(receipt) pipeline."""
        request_id = str(payload["request_id"])
        venue_id = str(payload.get("venue_id", self.config.get("default_venue", "double11_main_hall")))
        now_iso = str(payload["now_iso"])
        total_slots = int(payload.get("total_slots", self.config.get("default_total_slots", 12)))
        campaign_stage = str(payload.get("campaign_stage", "peak"))
        ratios = dict(payload.get("channel_ratios") or self.config.get("default_channel_ratios") or {})

        # Idempotent replay check before mutating brand exposure counters
        existing = self.ledger.find_by_request_id(request_id)
        if existing is not None:
            active_policy = self.capper_service.get_active_policy(venue_id, now_iso)
            snapshot = self.capper_service.get_cap_snapshot(active_policy, now_iso)
            return VenueRunBundle(
                receipt=existing,
                intent_profile={"replayed": True},
                channel_quotas={},
                rejected_reasons={},
                suppressed_expired_skus=(),
                urgency_cache_stats=self.urgency_service.cache_stats(venue_id).to_dict(),
                brand_usage_after=dict(snapshot.brand_counts),
                margin_rule_cache_stats=self.margin_rule_cache.snapshot_stats(venue_id),
            )

        # M1: Stabilized intent scoring
        intent_feature = PromoIntentFeature.from_dict(
            dict(payload["user_intent"]),
            campaign_stage=campaign_stage,
        )
        intent_profile = self.intent_service.score_intent(intent_feature)

        # M2: Multitask GMV + eCPM rank fusion with clipped IPS debiasing
        raw_candidates = list(payload.get("candidates") or [])
        candidates = [CandidateListing.from_dict(item) for item in raw_candidates]
        rank_summary = self.ranker_service.rank_candidates(candidates, intent_profile)

        # M4: Resolve active policy version & live brand/shop counters from SQLite WAL
        active_policy = self.capper_service.get_active_policy(venue_id, now_iso)
        cap_snapshot = self.capper_service.get_cap_snapshot(active_policy, now_iso)

        # M3: Exact Decimal margin & commission floor guardrails, resolved from the
        # venue-bound rule-set version on the independent margin-rule version chain.
        guard_service, active_rule_set = self._resolve_guard_service(
            venue_id,
            Decimal(active_policy.gateway_fee_rate),
        )
        guard_report = guard_service.evaluate_batch(
            rank_summary.ranked_listings,
            gateway_fee_rate=Decimal(active_policy.gateway_fee_rate),
            venue_id=venue_id,
        )

        # M5: Countdown urgency boost & expired suppression (auto-invalidates on policy_hash change)
        non_blocked = guard_report.approved_listings + guard_report.demoted_listings
        urgency_report = self.urgency_service.adjust_listings(
            non_blocked,
            venue_id=venue_id,
            now_iso=now_iso,
            policy=active_policy,
        )

        # M6: Integer-conserving constrained slot solver & zero-eligible safe metrics
        slot_req = SlotAllocationRequest(
            request_id=request_id,
            venue_id=venue_id,
            now_iso=now_iso,
            total_slots=total_slots,
            channel_ratios=ratios,
        )
        plan = self.solver_service.solve(
            slot_req,
            urgency_report.eligible_listings,
            policy=active_policy,
            cap_snapshot=cap_snapshot,
        )

        # M4: Persist brand/shop exposure increments into SQLite WAL
        updated_snapshot = self.capper_service.reserve_exposures(
            active_policy,
            now_iso,
            plan.brand_increments,
            plan.shop_increments,
        )

        # M7: Persist immutable allocation receipt to SQLite WAL (with rule-set snapshot)
        receipt = self.ledger.write_receipt(
            plan,
            guard_report.blocked_listings,
            active_rule_set=active_rule_set,
        )

        return VenueRunBundle(
            receipt=receipt,
            intent_profile=intent_profile.to_dict(),
            channel_quotas=plan.channel_quotas,
            rejected_reasons=plan.rejected_reasons,
            suppressed_expired_skus=tuple(
                item.verdict.listing.candidate.sku_id
                for item in urgency_report.suppressed_listings
            ),
            urgency_cache_stats=urgency_report.cache_stats.to_dict(),
            brand_usage_after=dict(updated_snapshot.brand_counts),
            margin_rule_cache_stats=self.margin_rule_cache.snapshot_stats(venue_id),
        )

    def list_receipts(self, query: ReceiptQueryFilter | None = None) -> tuple[AllocationReceipt, ...]:
        return self.ledger.query_receipts(query or ReceiptQueryFilter())

    def get_receipt(self, receipt_id: str) -> AllocationReceipt:
        return self.ledger.get_by_receipt_id(receipt_id)

    def ledger_summary(self, venue_id: str | None = None) -> LedgerSummary:
        return self.ledger.summarize(venue_id=venue_id)

    def export_receipts_manifest(
        self,
        target_path: str | Path,
        query: ReceiptQueryFilter | None = None,
    ) -> Path:
        return self.ledger.export_manifest(target_path, query=query)
