"""Request guards for the HTTP endpoint: ask quota + answer cache, per-key rate limit, bearer-token check."""
from __future__ import annotations

import hmac
import threading
import time
from collections import deque


class AskGuard:
    """Protect free-tier quotas on a public URL: per-IP rate limit, global daily budget, answer cache."""

    def __init__(self, per_ip_per_hour: int, daily_budget: int, cache_seconds: int = 900):
        self.per_ip, self.budget, self.cache_s = per_ip_per_hour, daily_budget, cache_seconds
        self.hits: dict[str, deque] = {}
        self.day, self.used = time.strftime("%Y-%m-%d"), 0
        self.cache: dict[str, tuple[float, dict]] = {}
        self.lock = threading.Lock()

    def cached(self, key: str) -> dict | None:
        with self.lock:
            hit = self.cache.get(key)
            return hit[1] if hit and time.time() - hit[0] < self.cache_s else None

    def store(self, key: str, res: dict) -> None:
        """Cache only clean answers, so a transient upstream failure doesn't stick for 15 minutes."""
        if res.get("llm_fallback") or res.get("retrieval_fallback"):
            return
        with self.lock:
            if len(self.cache) > 500:
                self.cache.clear()
            self.cache[key] = (time.time(), res)

    def admit(self, ip: str) -> str | None:
        """Return None if allowed, else a human-readable reason."""
        now = time.time()
        with self.lock:
            today = time.strftime("%Y-%m-%d")
            if today != self.day:
                self.day, self.used = today, 0
            if len(self.hits) > 5000:  # drop visitors idle for an hour
                self.hits = {k: q for k, q in self.hits.items() if q and now - q[-1] < 3600}
            q = self.hits.setdefault(ip, deque())
            while q and now - q[0] > 3600:
                q.popleft()
            if len(q) >= self.per_ip:
                return f"rate limit: {self.per_ip} questions per hour per visitor"
            if self.used >= self.budget:
                return "daily demo budget used up, please try again tomorrow"
            q.append(now)
            self.used += 1
            return None


class MinuteLimiter:
    """Per-key sliding one-minute window (used for the authenticated ingest route)."""

    def __init__(self, per_minute: int):
        self.per_minute, self.hits, self.lock = per_minute, {}, threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            q = self.hits.setdefault(key, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            return True


def bearer_ok(header: str | None, token: str) -> bool:
    """Constant-time check of 'Authorization: Bearer <token>'. An empty configured token never matches."""
    if not token or not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode(), token.encode())
