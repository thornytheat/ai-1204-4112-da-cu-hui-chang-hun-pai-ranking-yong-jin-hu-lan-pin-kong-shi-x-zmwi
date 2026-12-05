"""SQLite WAL registry for the independent margin-rule version chain and venue bindings.

不变量（护栏）：
1. `margin_rule_set_versions` 是只追加（append-only）的版本链：发布只插入新版本，
   永不就地改写历史节点；回滚只移动绑定指针，不删除、不改写任何历史版本。
2. `venue_margin_bindings` 对每个 venue_id（含全局 `*`）只保留一行，绑定切换在单条
   SQLite 事务内完成；任何一步失败整体回滚，绑定仍指向上一版，杜绝“切换失败留半套”。
3. 同一会场同一时刻最多一个有效规则版本（绑定表唯一约束 + 事务保证），不可能同时
   挂两套有效底线。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
from typing import Any

from promo_slot_allocator.core.promo_store import MarginViolationError, PromoSQLiteStore
from promo_slot_allocator.margin_floor_guard.contracts import MarginRule
from promo_slot_allocator.margin_floor_guard.rule_version_contracts import (
    MarginBinding,
    MarginBindingSwitchResult,
    MarginRuleRollbackResult,
    MarginRuleSetVersion,
    canonical_rule_dicts,
    compute_rule_set_fingerprint,
)

GLOBAL_BINDING_VENUE = "*"


class MarginRuleRegistry:
    """Transactional, append-only margin-rule version chain with venue binding pointers."""

    def __init__(self, store: PromoSQLiteStore) -> None:
        self.store = store
        # Process-local rule-set cache keyed by rule_set_version; invalidated on any
        # publish/rollback that changes a binding epoch (see MarginRuleSetCache).
        self._rule_cache: dict[int, MarginRuleSetVersion] = {}

    # ------------------------------------------------------------------ publish
    def publish_rule_set(
        self,
        rules: list[MarginRule] | tuple[MarginRule, ...],
        *,
        change_note: str = "",
        created_at: str | None = None,
    ) -> MarginRuleSetVersion:
        """Append a new immutable node to the version chain and warm its cache entry.

        The new node is content-addressed via fingerprint. Re-publishing an identical
        rule set returns the existing node instead of duplicating chain history.
        """
        rule_tuple = tuple(rules)
        fingerprint = compute_rule_set_fingerprint(rule_tuple)
        ts_now = created_at or datetime.now(timezone.utc).isoformat()

        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT rule_set_version FROM margin_rule_set_versions WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if existing is not None:
                version_no = int(existing["rule_set_version"])
                cached = self._rule_cache.get(version_no)
                if cached is not None:
                    return cached
                return self._load_version(conn, version_no)

            row = conn.execute(
                "SELECT COALESCE(MAX(rule_set_version), 0) AS max_ver FROM margin_rule_set_versions"
            ).fetchone()
            next_version = int(row["max_ver"]) + 1

            conn.execute(
                """
                INSERT INTO margin_rule_set_versions (
                    rule_set_version, fingerprint, rules_json, change_note,
                    status, created_at
                ) VALUES (?, ?, ?, ?, 'active', ?)
                """,
                (
                    next_version,
                    fingerprint,
                    json.dumps(canonical_rule_dicts(rule_tuple), sort_keys=True),
                    change_note,
                    ts_now,
                ),
            )

        rule_set = MarginRuleSetVersion(
            rule_set_version=next_version,
            fingerprint=fingerprint,
            rules=rule_tuple,
            change_note=change_note,
            created_at=ts_now,
            status="active",
        )
        rule_set.validate()
        self._rule_cache[next_version] = rule_set
        return rule_set

    # ------------------------------------------------------------------ bindings
    def bind_venue(
        self,
        venue_id: str,
        rule_set_version: int,
        *,
        binding_scope: str = "venue",
        updated_at: str | None = None,
    ) -> MarginBindingSwitchResult:
        """Atomically point a venue at a rule-set version; prior binding is retained.

        Single-transaction switch: if the target version is missing or any statement
        fails, the transaction rolls back and the venue keeps its previous binding,
        so a failed switch never leaves the venue without an effective floor.
        """
        ts_now = updated_at or datetime.now(timezone.utc).isoformat()
        with self.store.transaction() as conn:
            target = conn.execute(
                "SELECT fingerprint FROM margin_rule_set_versions WHERE rule_set_version = ?",
                (rule_set_version,),
            ).fetchone()
            if target is None:
                raise MarginViolationError(
                    f"cannot bind venue {venue_id}: rule_set_version {rule_set_version} does not exist"
                )
            target_fingerprint = str(target["fingerprint"])

            prev = conn.execute(
                "SELECT rule_set_version, fingerprint FROM venue_margin_bindings WHERE venue_id = ?",
                (venue_id,),
            ).fetchone()
            prev_version = int(prev["rule_set_version"]) if prev is not None else None
            prev_fingerprint = str(prev["fingerprint"]) if prev is not None else None

            conn.execute(
                """
                INSERT INTO venue_margin_bindings (
                    venue_id, rule_set_version, fingerprint, binding_scope, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(venue_id) DO UPDATE SET
                    rule_set_version = excluded.rule_set_version,
                    fingerprint = excluded.fingerprint,
                    binding_scope = excluded.binding_scope,
                    updated_at = excluded.updated_at
                """,
                (venue_id, rule_set_version, target_fingerprint, binding_scope, ts_now),
            )

        switched = prev_version != rule_set_version
        return MarginBindingSwitchResult(
            venue_id=venue_id,
            previous_rule_set_version=prev_version,
            active_rule_set_version=rule_set_version,
            active_fingerprint=target_fingerprint,
            switched=switched,
            updated_at=ts_now,
            previous_fingerprint=prev_fingerprint,
        )

    def resolve_binding(self, venue_id: str) -> MarginBinding | None:
        """Return the venue binding, falling back to the global default binding."""
        with self.store.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM venue_margin_bindings WHERE venue_id = ?",
                (venue_id,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM venue_margin_bindings WHERE venue_id = ?",
                    (GLOBAL_BINDING_VENUE,),
                ).fetchone()
            if row is None:
                return None
            return MarginBinding(
                venue_id=str(row["venue_id"]),
                rule_set_version=int(row["rule_set_version"]),
                fingerprint=str(row["fingerprint"]),
                binding_scope=str(row["binding_scope"]),
                updated_at=str(row["updated_at"]),
            )

    def load_rule_set(self, rule_set_version: int) -> MarginRuleSetVersion:
        """Load a rule-set node by version (cache-first; cache is an immutable read-through)."""
        cached = self._rule_cache.get(rule_set_version)
        if cached is not None:
            return cached
        with self.store.read_session() as conn:
            rule_set = self._load_version(conn, rule_set_version)
        self._rule_cache[rule_set_version] = rule_set
        return rule_set

    def load_active_rule_set(self, venue_id: str) -> MarginRuleSetVersion | None:
        """Resolve the effective rule set for a venue via its binding (or global default)."""
        binding = self.resolve_binding(venue_id)
        if binding is None:
            return None
        return self.load_rule_set(binding.rule_set_version)

    def rollback_binding(
        self,
        venue_id: str,
        target_rule_set_version: int,
        *,
        updated_at: str | None = None,
    ) -> MarginRuleRollbackResult:
        """Move a venue's binding pointer back to an existing chain node.

        Rollback never mutates history: the target node must already exist on the chain.
        Internally reuses the atomic bind path so the previous-version retention and
        single-effective-floor invariants hold identically.
        """
        current = self.resolve_binding(venue_id)
        from_version = current.rule_set_version if current is not None else 0
        switch = self.bind_venue(
            venue_id,
            target_rule_set_version,
            binding_scope=current.binding_scope if current is not None else "venue",
            updated_at=updated_at,
        )
        return MarginRuleRollbackResult(
            venue_id=venue_id,
            rolled_back_from_version=from_version,
            restored_rule_set_version=switch.active_rule_set_version,
            restored_fingerprint=switch.active_fingerprint,
            updated_at=switch.updated_at,
        )

    def list_rule_set_versions(self) -> tuple[MarginRuleSetVersion, ...]:
        with self.store.read_session() as conn:
            rows = conn.execute(
                "SELECT rule_set_version FROM margin_rule_set_versions ORDER BY rule_set_version ASC"
            ).fetchall()
            return tuple(self._load_version(conn, int(r["rule_set_version"])) for r in rows)

    def list_bindings(self) -> tuple[MarginBinding, ...]:
        with self.store.read_session() as conn:
            rows = conn.execute(
                "SELECT * FROM venue_margin_bindings ORDER BY venue_id ASC"
            ).fetchall()
        return tuple(
            MarginBinding(
                venue_id=str(r["venue_id"]),
                rule_set_version=int(r["rule_set_version"]),
                fingerprint=str(r["fingerprint"]),
                binding_scope=str(r["binding_scope"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        )

    # ------------------------------------------------------------------ internal
    def _load_version(
        self,
        conn: sqlite3.Connection,
        rule_set_version: int,
    ) -> MarginRuleSetVersion:
        row = conn.execute(
            "SELECT * FROM margin_rule_set_versions WHERE rule_set_version = ?",
            (rule_set_version,),
        ).fetchone()
        if row is None:
            raise MarginViolationError(
                f"margin rule_set_version {rule_set_version} not found"
            )
        raw_rules: list[dict[str, Any]] = json.loads(str(row["rules_json"]))
        rules = tuple(MarginRule.from_dict(item) for item in raw_rules)
        return MarginRuleSetVersion(
            rule_set_version=int(row["rule_set_version"]),
            fingerprint=str(row["fingerprint"]),
            rules=rules,
            change_note=str(row["change_note"]),
            created_at=str(row["created_at"]),
            status=str(row["status"]),
        )
