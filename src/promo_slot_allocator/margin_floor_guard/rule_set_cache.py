"""Rule-set epoch cache: immediate stale-curve invalidation on rule update/rollback.

镜像 TRAP-54 的策略哈希缓存思路，但作用于毛利规则版本链：
- 护栏评估结果按 `(venue_id, margin_rule_fingerprint)` 缓存；
- `sync_rule_epoch` 在每次分配前用当前绑定指纹对齐会场的规则纪元，一旦检测到指纹变化
  （规则更新或回滚都会换指纹），立即驱逐该会场所有旧指纹缓存条目，保证旧规则曲线/结论
  不可能在切换后继续被读到。
"""

from __future__ import annotations

from typing import Any


class MarginRuleSetCache:
    """Per-venue epoch cache that evicts all stale fingerprints on rule-set change."""

    def __init__(self, max_entries: int = 1024) -> None:
        self.max_entries = max(16, int(max_entries))
        self._entries: dict[tuple[str, str], Any] = {}
        self._venue_active_fingerprint: dict[str, str] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._evicted_entries = 0

    def sync_rule_epoch(self, venue_id: str, fingerprint: str) -> bool:
        """Align venue to a rule fingerprint; evict every stale-fingerprint entry on change."""
        previous = self._venue_active_fingerprint.get(venue_id)
        if previous is not None and previous != fingerprint:
            stale_keys = [
                key for key in self._entries if key[0] == venue_id and key[1] != fingerprint
            ]
            for key in stale_keys:
                del self._entries[key]
            self._evicted_entries += len(stale_keys)
            self._invalidations += 1
            self._venue_active_fingerprint[venue_id] = fingerprint
            return True
        self._venue_active_fingerprint[venue_id] = fingerprint
        return False

    def get(self, venue_id: str, fingerprint: str, cache_key: str) -> Any | None:
        self.sync_rule_epoch(venue_id, fingerprint)
        value = self._entries.get((venue_id, fingerprint, cache_key))
        if value is not None:
            self._hits += 1
        return value

    def put(self, venue_id: str, fingerprint: str, cache_key: str, value: Any) -> None:
        self.sync_rule_epoch(venue_id, fingerprint)
        if len(self._entries) >= self.max_entries:
            oldest = next(iter(self._entries))
            del self._entries[oldest]
        self._entries[(venue_id, fingerprint, cache_key)] = value
        self._misses += 1

    def invalidate_venue(self, venue_id: str) -> int:
        """Force-invalidate all cached entries for a venue (used by rollback)."""
        keys = [key for key in self._entries if key[0] == venue_id]
        for key in keys:
            del self._entries[key]
        if keys:
            self._evicted_entries += len(keys)
            self._invalidations += 1
        self._venue_active_fingerprint.pop(venue_id, None)
        return len(keys)

    def snapshot_stats(self, venue_id: str) -> dict[str, int | str]:
        return {
            "active_margin_fingerprint": self._venue_active_fingerprint.get(venue_id, ""),
            "cache_entries": len(self._entries),
            "cache_hits": self._hits,
            "cache_misses": self._misses,
            "invalidations": self._invalidations,
            "evicted_entries": self._evicted_entries,
        }
