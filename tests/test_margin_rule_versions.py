"""Tests for the independent margin-rule version chain, bindings, rollback and receipts.

Covers the platform emergency margin-tightening scenario:
- append-only rule version chain + single-effective-floor venue binding,
- failed switch retains the previous version (no half-switched state),
- rule update/rollback immediately invalidates stale rule cache,
- historical receipts fully reconstruct categories and the exact hit rule snapshot.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.api import dispatch_promo_api
from promo_slot_allocator.core.promo_store import MarginViolationError
from promo_slot_allocator.margin_floor_guard.contracts import MarginRule
from promo_slot_allocator.margin_floor_guard.rule_version_contracts import (
    MarginRuleSetVersion,
    compute_rule_set_fingerprint,
)
from promo_slot_allocator.margin_floor_guard.rule_version_registry import (
    GLOBAL_BINDING_VENUE,
)
from promo_slot_allocator.margin_floor_guard.rule_set_cache import MarginRuleSetCache
from promo_slot_allocator.promo_receipt_store.contracts import ReceiptQueryFilter
from promo_slot_allocator.promo_receipt_store.service import PromoReceiptService

_VENUE = "double11_main_hall"


def _load_sample(name: str) -> dict:
    sample_path = Path(__file__).resolve().parents[1] / "sample_data" / name
    with sample_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _rule(
    rule_id: str,
    *,
    scope_type: str = "global",
    scope_value: str = "*",
    priority: int = 10,
    min_margin: str = "0.0800",
    min_commission: str = "0.0300",
    action: str = "BLOCKED",
) -> MarginRule:
    return MarginRule(
        rule_id=rule_id,
        scope_type=scope_type,
        scope_value=scope_value,
        priority=priority,
        min_margin_rate=Decimal(min_margin),
        min_commission_rate=Decimal(min_commission),
        allow_ad_offset=True,
        max_subsidy_ratio=Decimal("0.2500"),
        action_on_breach=action,
    )


class TestMarginRuleVersionChain(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_margin_chain_")
        self.db_path = Path(self._tmp.name) / "margin.sqlite3"
        self.service = PromoReceiptService(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------- chain & fingerprint
    def test_bootstrap_seeds_chain_v1_and_global_binding(self) -> None:
        versions = self.service.list_margin_rule_versions()
        self.assertEqual([v.rule_set_version for v in versions], [1])
        bindings = self.service.list_margin_bindings()
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0].venue_id, GLOBAL_BINDING_VENUE)
        self.assertEqual(bindings[0].rule_set_version, 1)

    def test_publishing_identical_rule_set_is_content_deduped(self) -> None:
        v1 = self.service.list_margin_rule_versions()[0]
        # Re-publish the exact v1 rules -> same fingerprint, no new chain node.
        same_rules = [
            {
                "rule_id": r.rule_id,
                "scope_type": r.scope_type,
                "scope_value": r.scope_value,
                "priority": r.priority,
                "min_margin_rate": str(r.min_margin_rate),
                "min_commission_rate": str(r.min_commission_rate),
                "allow_ad_offset": r.allow_ad_offset,
                "max_subsidy_ratio": str(r.max_subsidy_ratio),
                "action_on_breach": r.action_on_breach,
            }
            for r in v1.rules
        ]
        deduped = self.service.publish_margin_rule_set(same_rules)
        self.assertEqual(deduped.rule_set.rule_set_version, 1)
        self.assertEqual(len(self.service.list_margin_rule_versions()), 1)

    def test_append_only_chain_monotonic_and_immutable(self) -> None:
        tightened = _load_sample("margin_floor_emergency_tightening.json")
        result = self.service.publish_margin_rule_set(
            tightened["rules"], change_note=tightened["change_note"]
        )
        self.assertEqual(result.rule_set.rule_set_version, 2)
        # v1 node remains untouched on the chain (rollback target still valid).
        versions = self.service.list_margin_rule_versions()
        self.assertEqual([v.rule_set_version for v in versions], [1, 2])
        v1 = versions[0]
        self.assertEqual(v1.fingerprint, compute_rule_set_fingerprint(v1.rules))
        self.assertNotEqual(v1.fingerprint, result.rule_set.fingerprint)

    # ------------------------------------------------- single effective floor
    def test_venue_has_single_effective_floor_never_two_concurrent_bindings(self) -> None:
        tightened = _load_sample("margin_floor_emergency_tightening.json")
        self.service.publish_margin_rule_set(tightened["rules"])
        # First explicit venue binding shadows the global-default (v1) fallback.
        switch = self.service.switch_venue_margin_binding(_VENUE, 2)
        self.assertTrue(switch.switched)
        self.assertIsNone(switch.previous_rule_set_version)
        self.assertEqual(switch.active_rule_set_version, 2)
        # Binding table enforces one row per venue.
        bindings = [b for b in self.service.list_margin_bindings() if b.venue_id == _VENUE]
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0].rule_set_version, 2)

        # A second switch updates the single row in place; prior version is retained.
        switch_back = self.service.switch_venue_margin_binding(_VENUE, 1)
        self.assertTrue(switch_back.switched)
        self.assertEqual(switch_back.previous_rule_set_version, 2)
        bindings = [b for b in self.service.list_margin_bindings() if b.venue_id == _VENUE]
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0].rule_set_version, 1)

    def test_failed_switch_to_missing_version_retains_previous_binding(self) -> None:
        before = self.service.get_active_margin_rule_set(_VENUE)
        self.assertEqual(before.rule_set_version, 1)
        with self.assertRaises(MarginViolationError):
            self.service.switch_venue_margin_binding(_VENUE, 99)
        after = self.service.get_active_margin_rule_set(_VENUE)
        self.assertEqual(after.rule_set_version, 1)
        self.assertEqual(after.fingerprint, before.fingerprint)

    # ------------------------------------------------- cache invalidation
    def test_rule_update_immediately_invalidates_stale_cache(self) -> None:
        cache = self.service.margin_rule_cache
        active = self.service.get_active_margin_rule_set(_VENUE)
        cache.sync_rule_epoch(_VENUE, active.fingerprint)
        cache.put(_VENUE, active.fingerprint, "k", "stale")
        self.assertEqual(cache.get(_VENUE, active.fingerprint, "k"), "stale")

        tightened = _load_sample("margin_floor_emergency_tightening.json")
        pub = self.service.publish_margin_rule_set(tightened["rules"])
        self.service.switch_venue_margin_binding(_VENUE, pub.rule_set.rule_set_version)
        # Old fingerprint entry must be gone after the epoch change.
        self.assertIsNone(cache.get(_VENUE, active.fingerprint, "k"))
        stats = cache.snapshot_stats(_VENUE)
        self.assertGreaterEqual(stats["invalidations"], 1)

    def test_rollback_invalidates_cache_and_restores_prior_fingerprint(self) -> None:
        cache = self.service.margin_rule_cache
        tightened = _load_sample("margin_floor_emergency_tightening.json")
        pub = self.service.publish_margin_rule_set(tightened["rules"])
        self.service.switch_venue_margin_binding(_VENUE, pub.rule_set.rule_set_version)
        v2 = self.service.get_active_margin_rule_set(_VENUE)
        v2_fp = v2.fingerprint
        # Seed a v2 cache entry that must be evicted on rollback.
        cache.sync_rule_epoch(_VENUE, v2_fp)
        cache.put(_VENUE, v2_fp, "guard", "v2-result")

        rollback = self.service.rollback_venue_margin_rules(_VENUE, 1)
        self.assertEqual(rollback.rolled_back_from_version, 2)
        self.assertEqual(rollback.restored_rule_set_version, 1)
        restored = self.service.get_active_margin_rule_set(_VENUE)
        self.assertEqual(restored.rule_set_version, 1)
        self.assertNotEqual(restored.fingerprint, v2_fp)
        self.assertIsNone(cache.get(_VENUE, v2_fp, "guard"))
        stats = cache.snapshot_stats(_VENUE)
        self.assertGreaterEqual(stats["invalidations"], 1)

    def test_rollback_to_missing_version_keeps_current_binding(self) -> None:
        with self.assertRaises(MarginViolationError):
            self.service.rollback_venue_margin_rules(_VENUE, 77)
        self.assertEqual(
            self.service.get_active_margin_rule_set(_VENUE).rule_set_version, 1
        )

    # ------------------------------------------------- end-to-end receipts
    def test_allocation_receipt_carries_rule_version_and_full_snapshot(self) -> None:
        req = _load_sample("double11_venue_candidates.json")
        bundle = self.service.allocate_venue_slots(req)
        receipt = bundle.receipt
        self.assertEqual(receipt.margin_rule_set_version, 1)
        self.assertIsNotNone(receipt.margin_rule_fingerprint)
        self.assertEqual(len(receipt.margin_rule_snapshot), 4)
        # Slot items persist category and applied rule id for full reconstruction.
        for slot in receipt.slots:
            self.assertTrue(slot.category)
            self.assertTrue(slot.applied_rule_id)

    def test_tightening_changes_guard_outcome_and_is_anchored_in_new_receipt(self) -> None:
        req = _load_sample("double11_venue_candidates.json")
        before = self.service.allocate_venue_slots(req).receipt
        before_blocked = before.blocked_count

        tightened = _load_sample("margin_floor_emergency_tightening.json")
        pub = self.service.publish_margin_rule_set(
            tightened["rules"], change_note=tightened["change_note"]
        )
        self.service.switch_venue_margin_binding(_VENUE, pub.rule_set.rule_set_version)

        req2 = {**req, "request_id": "req_margin_tight_002"}
        after = self.service.allocate_venue_slots(req2).receipt
        self.assertEqual(after.margin_rule_set_version, 2)
        self.assertNotEqual(
            after.margin_rule_fingerprint, before.margin_rule_fingerprint
        )
        # Tighter floors must block at least as many candidates as the looser baseline.
        self.assertGreaterEqual(after.blocked_count, before_blocked)

    def test_historical_receipt_reconstructs_hit_rule_after_chain_rollback(self) -> None:
        req = _load_sample("double11_venue_candidates.json")
        tightened = _load_sample("margin_floor_emergency_tightening.json")
        pub = self.service.publish_margin_rule_set(tightened["rules"])
        self.service.switch_venue_margin_binding(_VENUE, pub.rule_set.rule_set_version)
        tightened_receipt = self.service.allocate_venue_slots(
            {**req, "request_id": "req_hist_002"}
        ).receipt
        self.assertEqual(tightened_receipt.margin_rule_set_version, 2)

        # Roll the live binding back; the old receipt must still reconstruct v2 rules.
        self.service.rollback_venue_margin_rules(_VENUE, 1)
        reloaded = self.service.get_receipt(tightened_receipt.receipt_id)
        self.assertEqual(reloaded.margin_rule_set_version, 2)
        self.assertEqual(
            reloaded.margin_rule_fingerprint, tightened_receipt.margin_rule_fingerprint
        )
        snapshot_ids = {r["rule_id"] for r in reloaded.margin_rule_snapshot}
        self.assertEqual(
            snapshot_ids,
            {r.rule_id for r in pub.rule_set.rules},
        )
        # Guard blocks embed the exact firing rule snapshot and category at hit time.
        for block in reloaded.guard_blocks:
            self.assertTrue(block.category)
            self.assertIn(block.rule_id, snapshot_ids)
            self.assertIsNotNone(block.rule_snapshot)
            self.assertEqual(block.rule_snapshot["rule_id"], block.rule_id)
            self.assertTrue(block.matched_rule_ids)

    def test_query_receipts_filters_by_margin_rule_set_version(self) -> None:
        req = _load_sample("double11_venue_candidates.json")
        self.service.allocate_venue_slots(req)
        tightened = _load_sample("margin_floor_emergency_tightening.json")
        pub = self.service.publish_margin_rule_set(tightened["rules"])
        self.service.switch_venue_margin_binding(_VENUE, pub.rule_set.rule_set_version)
        self.service.allocate_venue_slots({**req, "request_id": "req_filter_002"})

        v2 = self.service.list_receipts(
            ReceiptQueryFilter(margin_rule_set_version=2)
        )
        self.assertEqual(len(v2), 1)
        self.assertEqual(v2[0].request_id, "req_filter_002")
        summary = self.service.ledger_summary(_VENUE)
        self.assertEqual(summary.margin_rule_versions_seen, (1, 2))

    # ------------------------------------------------- HTTP API
    def test_http_api_margin_rule_publish_bind_rollback_flow(self) -> None:
        tightened = _load_sample("margin_floor_emergency_tightening.json")
        code, body = dispatch_promo_api(
            self.service,
            "POST",
            "/api/margin-rules/publish",
            body={
                "rules": tightened["rules"],
                "change_note": tightened["change_note"],
                "bind_venues": [_VENUE],
            },
        )
        self.assertEqual(code, 201)
        self.assertEqual(body["rule_set"]["rule_set_version"], 2)
        self.assertIn(_VENUE, body["bound_venues"])

        code_b, body_b = dispatch_promo_api(
            self.service,
            "POST",
            "/api/margin-rules/bind",
            body={"venue_id": _VENUE, "rule_set_version": 1},
        )
        self.assertEqual(code_b, 200)
        self.assertEqual(body_b["active_rule_set_version"], 1)

        code_r, body_r = dispatch_promo_api(
            self.service,
            "POST",
            "/api/margin-rules/rollback",
            body={"venue_id": _VENUE, "rule_set_version": 2},
        )
        self.assertEqual(code_r, 200)
        self.assertEqual(body_r["restored_rule_set_version"], 2)

        code_g, body_g = dispatch_promo_api(
            self.service, "GET", f"/api/margin-rules/current?venue_id={_VENUE}"
        )
        self.assertEqual(code_g, 200)
        self.assertEqual(body_g["active_rule_set"]["rule_set_version"], 2)

        # Invalid target version -> 400 and previous binding retained.
        code_x, body_x = dispatch_promo_api(
            self.service,
            "POST",
            "/api/margin-rules/bind",
            body={"venue_id": _VENUE, "rule_set_version": 404},
        )
        self.assertEqual(code_x, 400)
        self.assertEqual(body_x["error"], "MARGIN_VIOLATION")


class TestRuleSetCacheAndContracts(unittest.TestCase):
    def test_fingerprint_detects_any_threshold_change(self) -> None:
        rules_a = [_rule("R1", min_margin="0.0800")]
        rules_b = [_rule("R1", min_margin="0.1200")]
        self.assertNotEqual(
            compute_rule_set_fingerprint(rules_a),
            compute_rule_set_fingerprint(rules_b),
        )

    def test_fingerprint_order_independent(self) -> None:
        r1 = _rule("R1", priority=10)
        r2 = _rule("R2", priority=20)
        self.assertEqual(
            compute_rule_set_fingerprint([r1, r2]),
            compute_rule_set_fingerprint([r2, r1]),
        )

    def test_corrupted_fingerprint_rejected(self) -> None:
        rules = (_rule("R1"),)
        with self.assertRaises(MarginViolationError):
            MarginRuleSetVersion(
                rule_set_version=1,
                fingerprint="deadbeefdeadbeefdeadbeef",
                rules=rules,
                change_note="",
                created_at="2026-11-11T00:00:00+00:00",
            ).validate()

    def test_cache_evicts_only_stale_venue_entries(self) -> None:
        cache = MarginRuleSetCache()
        cache.sync_rule_epoch("vA", "fp1")
        cache.put("vA", "fp1", "k", "old")
        cache.sync_rule_epoch("vB", "fpX")
        cache.put("vB", "fpX", "k", "keep")
        changed = cache.sync_rule_epoch("vA", "fp2")
        self.assertTrue(changed)
        self.assertIsNone(cache.get("vA", "fp1", "k"))
        self.assertEqual(cache.get("vB", "fpX", "k"), "keep")


if __name__ == "__main__":
    unittest.main()
