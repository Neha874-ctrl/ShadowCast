"""Per-session circuit-breaker state management and scoped Prometheus queries.

Fixes Problem #1: guarantees complete isolation between independent ShadowCast
sessions so failures, thresholds, cooldowns, recovery, or deletion of one session
never affect any other session.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse


def resolve_session_cluster_names(session: dict[str, Any]) -> tuple[str, str]:
    """Return exact (primary_cluster, shadow_cluster) Envoy cluster names for a session.

    Matches the Go operator's naming convention (short service name unless qualified)
    without collapsing unrelated shadow services onto a shared wildcard regex.
    """
    pri_host = (urlparse(str(session.get("primary_url", ""))).hostname or "").lower()
    shad_host = (urlparse(str(session.get("shadow_url", ""))).hostname or "").lower()

    pri_cluster = pri_host.split(".")[0] if pri_host else ""
    shad_cluster = shad_host.split(".")[0] if shad_host else ""
    return pri_cluster, shad_cluster


def _prom_label_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def build_shadow_error_rate_query(session: dict[str, Any], window: str = "10s") -> str:
    """Build a PromQL 5xx error-rate query strictly scoped to THIS session's shadow cluster."""
    _, shad_cluster = resolve_session_cluster_names(session)
    if not shad_cluster:
        return ""
    esc_cluster = _prom_label_escape(shad_cluster)
    return (
        f'sum(rate(envoy_cluster_upstream_rq_xx{{envoy_cluster_name="{esc_cluster}",envoy_response_code_class="5"}}[{window}]))'
        f' / clamp_min(sum(rate(envoy_cluster_upstream_rq_total{{envoy_cluster_name="{esc_cluster}"}}[{window}])), 0.001)'
    )


@dataclass
class CircuitBreakerEntry:
    session_id: str
    state: str = "CLOSED"  # CLOSED | OPEN
    failure_count: int = 0
    success_count: int = 0
    consecutive_failures: int = 0
    last_error_rate: float = 0.0
    threshold: float = 0.20
    cooldown_seconds: float = 30.0
    opened_at: float | None = None
    last_evaluated_at: str | None = None
    last_recovered_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "failure_count": self.failure_count,
            "success_count": self.success_count,
            "consecutive_failures": self.consecutive_failures,
            "last_error_rate": round(self.last_error_rate, 4),
            "threshold": self.threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "opened_at": self.opened_at,
            "last_evaluated_at": self.last_evaluated_at,
            "last_recovered_at": self.last_recovered_at,
        }

    @classmethod
    def from_session(cls, session: dict[str, Any]) -> "CircuitBreakerEntry":
        raw = session.get("circuit_breaker")
        raw = raw if isinstance(raw, dict) else {}
        tripped = bool(session.get("circuit_breaker_active")) or str(session.get("status", "")).upper() == "CIRCUIT_BREAKER_TRIPPED"
        state = "OPEN" if tripped else str(raw.get("state", "CLOSED")).upper()
        if state not in {"CLOSED", "OPEN"}:
            state = "OPEN" if tripped else "CLOSED"
        return cls(
            session_id=str(session["id"]),
            state=state,
            failure_count=max(0, int(raw.get("failure_count", 0) or 0)),
            success_count=max(0, int(raw.get("success_count", 0) or 0)),
            consecutive_failures=max(0, int(raw.get("consecutive_failures", 0) or 0)),
            last_error_rate=float(raw.get("last_error_rate", 0.0) or 0.0),
            threshold=float(session.get("circuit_breaker_threshold", raw.get("threshold", 0.20))),
            cooldown_seconds=max(0.0, float(session.get("circuit_breaker_cooldown_seconds", raw.get("cooldown_seconds", 30.0)))),
            opened_at=raw.get("opened_at"),
            last_evaluated_at=raw.get("last_evaluated_at"),
            last_recovered_at=raw.get("last_recovered_at"),
        )


class CircuitBreakerRegistry:
    """Thread-safe registry holding independent CircuitBreakerEntry state per session ID.

    Unknown or deleted session IDs never borrow or alias another session's entry.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, CircuitBreakerEntry] = {}

    def sync_from_session(self, session: dict[str, Any]) -> CircuitBreakerEntry:
        sid = str(session["id"])
        with self._lock:
            entry = CircuitBreakerEntry.from_session(session)
            self._entries[sid] = entry
            return entry

    def get(self, session_id: str) -> CircuitBreakerEntry | None:
        with self._lock:
            entry = self._entries.get(session_id)
            if entry is None:
                return None
            return CircuitBreakerEntry(**entry.to_dict(), session_id=entry.session_id)

    def remove(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)

    def evaluate(
        self,
        session: dict[str, Any],
        error_rate: float,
        *,
        now: float | None = None,
        auto_recover: bool | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Evaluate a single session's error rate independently.

        Returns (transition, entry_dict) where transition is one of:
          - "TRIPPED": transitioned CLOSED -> OPEN
          - "RECOVERED": transitioned OPEN -> CLOSED after cooldown elapsed
          - "UNCHANGED": remained in current state
        """
        sid = str(session["id"])
        now_ts = time.time() if now is None else now
        now_iso = datetime.now(timezone.utc).isoformat()
        should_auto_recover = bool(session.get("circuit_breaker_auto_recover", False)) if auto_recover is None else auto_recover

        with self._lock:
            entry = self._entries.get(sid)
            if entry is None:
                entry = CircuitBreakerEntry.from_session(session)
                self._entries[sid] = entry

            entry.threshold = float(session.get("circuit_breaker_threshold", entry.threshold))
            entry.cooldown_seconds = max(0.0, float(session.get("circuit_breaker_cooldown_seconds", entry.cooldown_seconds)))
            entry.last_error_rate = float(error_rate)
            entry.last_evaluated_at = now_iso

            if entry.state == "CLOSED":
                if error_rate > entry.threshold:
                    entry.failure_count += 1
                    entry.consecutive_failures += 1
                    entry.state = "OPEN"
                    entry.opened_at = now_ts
                    return "TRIPPED", entry.to_dict()
                entry.success_count += 1
                entry.consecutive_failures = 0
                return "UNCHANGED", entry.to_dict()

            # Currently OPEN: remain isolated; only recover this session after its own cooldown.
            if error_rate > entry.threshold:
                entry.failure_count += 1
                entry.consecutive_failures += 1
                return "UNCHANGED", entry.to_dict()

            if should_auto_recover and entry.opened_at is not None and (now_ts - entry.opened_at) >= entry.cooldown_seconds:
                entry.state = "CLOSED"
                entry.consecutive_failures = 0
                entry.opened_at = None
                entry.last_recovered_at = now_iso
                entry.success_count += 1
                return "RECOVERED", entry.to_dict()

            return "UNCHANGED", entry.to_dict()

    def reset(self, session: dict[str, Any]) -> dict[str, Any]:
        sid = str(session["id"])
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            entry = self._entries.get(sid) or CircuitBreakerEntry.from_session(session)
            entry.state = "CLOSED"
            entry.consecutive_failures = 0
            entry.opened_at = None
            entry.last_recovered_at = now_iso
            entry.threshold = float(session.get("circuit_breaker_threshold", entry.threshold))
            entry.cooldown_seconds = max(0.0, float(session.get("circuit_breaker_cooldown_seconds", entry.cooldown_seconds)))
            self._entries[sid] = entry
            return entry.to_dict()

    def prune_missing(self, active_session_ids: set[str]) -> None:
        with self._lock:
            stale = [sid for sid in self._entries if sid not in active_session_ids]
            for sid in stale:
                del self._entries[sid]
