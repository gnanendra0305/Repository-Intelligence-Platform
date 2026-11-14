"""
Cache Service for GitHub REST and GraphQL Collectors
Module: M2.1 – Collector Improvements (Caching Engine)

Provides in-memory caching with configurable TTL, collision-resistant cache key generation,
safe error-resilient fallback, and cache hit/miss/eviction metrics.
"""

import time
import hashlib
import json
import logging
import threading
from typing import Any, Dict, Optional, Tuple

from ..config import settings

logger = logging.getLogger("rip-cache")


class CacheEntry:
    """Internal container for a cached item with TTL metadata."""

    def __init__(self, value: Any, ttl_seconds: int, metadata: Optional[Dict[str, Any]] = None):
        self.value = value
        self.created_at = time.time()
        self.expires_at = self.created_at + ttl_seconds
        self.metadata = metadata or {}

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


class GitHubAPICacheService:
    """
    Thread-safe in-memory cache service for GitHub REST and GraphQL responses.
    
    Guarantees:
    - Never raises unhandled exceptions to callers (graceful fallback to live network).
    - Prevents cross-repository and cross-parameter response pollution.
    - Supports configurable TTL (default: 3600 seconds) and cache eviction.
    """

    def __init__(
        self,
        enabled: Optional[bool] = None,
        default_ttl: Optional[int] = None,
        max_entries: Optional[int] = None,
    ):
        self._enabled = enabled if enabled is not None else settings.CACHE_ENABLED
        self._default_ttl = default_ttl if default_ttl is not None else settings.CACHE_TTL_SECONDS
        self._max_entries = max_entries if max_entries is not None else settings.CACHE_MAX_ENTRIES
        self._cache: Dict[str, CacheEntry] = {}
        self._lock = threading.Lock()

        # Telemetry metrics
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = value

    @property
    def default_ttl(self) -> int:
        return self._default_ttl

    @default_ttl.setter
    def default_ttl(self, value: int) -> None:
        self._default_ttl = max(1, int(value))

    def generate_key(
        self,
        prefix: str,
        repository: str,
        operation: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Generates a deterministic, collision-resistant cache key.
        
        Example output: "github:rest:fastapi/fastapi:commits:a1b2c3d4"
        """
        clean_repo = repository.strip().lower()
        clean_op = operation.strip().lower()
        param_hash = ""
        if params:
            try:
                # Sort keys for deterministic JSON serialization
                serialized = json.dumps(params, sort_keys=True, default=str)
                param_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
            except Exception as e:
                logger.warning("Failed to serialize cache params: %s", str(e))
                param_hash = "err_hash"

        parts = [prefix, clean_repo, clean_op]
        if param_hash:
            parts.append(param_hash)
        return ":".join(parts)

    def get(self, key: str) -> Optional[Any]:
        """
        Retrieves an item from cache if present and not expired.
        Returns None on miss, expiry, or cache error.
        """
        if not self._enabled:
            return None

        try:
            with self._lock:
                entry = self._cache.get(key)
                if entry is None:
                    self._misses += 1
                    return None

                if entry.is_expired:
                    del self._cache[key]
                    self._misses += 1
                    return None

                self._hits += 1
                return entry.value
        except Exception as e:
            logger.warning("Cache retrieval error for key '%s': %s", key, str(e))
            return None

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Stores an item in the cache with the specified TTL.
        Safely evicts oldest entries if capacity is reached.
        """
        if not self._enabled:
            return False

        effective_ttl = ttl_seconds if ttl_seconds is not None else self._default_ttl
        try:
            with self._lock:
                # Evict oldest entry if at capacity
                if len(self._cache) >= self._max_entries and key not in self._cache:
                    self._evict_oldest()

                self._cache[key] = CacheEntry(
                    value=value,
                    ttl_seconds=max(1, effective_ttl),
                    metadata=metadata,
                )
                return True
        except Exception as e:
            logger.warning("Cache write error for key '%s': %s", key, str(e))
            return False

    def delete(self, key: str) -> bool:
        """Removes a specific key from the cache."""
        try:
            with self._lock:
                if key in self._cache:
                    del self._cache[key]
                    return True
                return False
        except Exception as e:
            logger.warning("Cache delete error for key '%s': %s", key, str(e))
            return False

    def clear(self) -> None:
        """Flushes all cached entries and resets metrics."""
        with self._lock:
            self._cache.clear()
            self._hits = 0
            self._misses = 0
            self._evictions = 0

    def invalidate_repository(self, repository: str) -> int:
        """Invalidates all cached entries belonging to a specific repository."""
        clean_repo = repository.strip().lower()
        count = 0
        with self._lock:
            keys_to_delete = [
                k for k in self._cache.keys()
                if f":{clean_repo}:" in k
            ]
            for k in keys_to_delete:
                del self._cache[k]
                count += 1
        return count

    def get_stats(self) -> Dict[str, Any]:
        """Returns diagnostic telemetry on cache operations."""
        with self._lock:
            total_requests = self._hits + self._misses
            hit_ratio = round(self._hits / total_requests, 4) if total_requests > 0 else 0.0
            # Clean expired on stats read
            expired_keys = [k for k, v in self._cache.items() if v.is_expired]
            for k in expired_keys:
                del self._cache[k]

            return {
                "enabled": self._enabled,
                "total_entries": len(self._cache),
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "hit_ratio": hit_ratio,
                "default_ttl_seconds": self._default_ttl,
                "max_entries": self._max_entries,
            }

    def _evict_oldest(self) -> None:
        """Evicts expired items or the oldest created item."""
        now = time.time()
        expired = [k for k, v in self._cache.items() if v.expires_at <= now]
        if expired:
            for k in expired:
                del self._cache[k]
                self._evictions += 1
            return

        if self._cache:
            oldest_key = min(self._cache.keys(), key=lambda k: self._cache[k].created_at)
            del self._cache[oldest_key]
            self._evictions += 1


# Global cache service instance
cache_service = GitHubAPICacheService()

