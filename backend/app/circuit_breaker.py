"""Per-session circuit-breaker state machine and scoped Prometheus queries.

Guarantees complete isolation between independent ShadowCast sessions so failures,
thresholds, cooldowns, recovery probes, or deletion of one session never affect any
other session.

State machine:
  CLOSED    -> OPEN       when fresh, sufficient samples exceed `threshold`
  OPEN      -> HALF_OPEN  when `auto_recover` is enabled and `cooldown_seconds` elapsed
  HALF_OPEN -> CLOSED     after `recovery_successes_required` consecutive fresh,
                          sufficient samples at or below `recovery_threshold`
  HALF_OPEN -> OPEN       immediately if a fresh, sufficient sample exceeds
                          `recovery_threshold` (resets cooldown timer)
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

VALID_STATES = {"CLOSED", "HALF_OPEN", "OPEN"}
VALID_ATTRIBUTION_STATUSES = {
    "ISOLATED",
    "SESSION_SCOPED_DIFERENCIA",
    "SHARED_CLUSTER_AMBIGUOUS",
    "PENDING_CLUSTER_IDENTITY",
}

DEFAULT_MIN_SAMPLES = 5
DEFAULT_RECOVERY_SUCCESSES_REQUIRED = 2
DEFAULT_MAX_METRIC_AGE_SECONDS = 30.0
DEFAULT_COOLDOWN_SECONDS = 30.0
DEFAULT_THRESHOLD = 0.20


def resolve_session_cluster_names(session: dict[str, Any]) -> tuple[str, str]:
    """Return canonical (primary_cluster, shadow_cluster) Envoy cluster names for a session.

    Prefers operator-owned ShadowPolicy.status fields synced into session["k8s_sync"]
    (`resolvedSourceCluster` / `resolvedShadowCluster`) so Go and Python never diverge.
    Only falls back to short hostname when no Kubernetes sync record exists yet (e.g. unit
    tests or non-K8s sessions). Use `get_canonical_shadow_cluster()` inside the watchdog
    when missing operator status must fail safely as PENDING_CLUSTER_IDENTITY.
    """
    k8s_sync = session.get("k8s_sync") if isinstance(session.get("k8s_sync"), dict) else {}
    pri_host = (urlparse(str(session.get("primary_url", ""))).hostname or "").lower()
    shad_host = (urlparse(str(session.get("shadow_url", ""))).hostname or "").lower()

    pri_cluster = str(k8s_sync.get("resolvedSourceCluster") or "").strip() or (pri_host.split(".")[0] if pri_host else "")
    shad_cluster = str(k8s_sync.get("resolvedShadowCluster") or "").strip() or (shad_host.split(".")[0] if shad_host else "")
    return pri_cluster, shad_cluster


def get_canonical_shadow_cluster(session: dict[str, Any]) -> tuple[str, bool]:
    """Return (resolved_shadow_cluster, is_canonical).

    When a session is linked to Kubernetes (`k8s_sync.synced` is True), strictly requires
    the Go-operator-published `status.resolvedShadowCluster`. Missing status returns
    ("", False) so the watchdog NEVER guesses an arbitrary or shared cluster name.
    """
    k8s_sync = session.get("k8s_sync") if isinstance(session.get("k8s_sync"), dict) else {}
    canonical = str(k8s_sync.get("resolvedShadowCluster") or "").strip()
    if canonical:
        return canonical, True
    if k8s_sync.get("synced") is True:
        return "", False
    _, fallback = resolve_session_cluster_names(session)
    return fallback, bool(fallback)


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


def build_shadow_sample_count_query(session: dict[str, Any], window: str = "10s") -> str:
    """Build a PromQL request-count query strictly scoped to THIS session's shadow cluster."""
    _, shad_cluster = resolve_session_cluster_names(session)
    if not shad_cluster:
        return ""
    esc_cluster = _prom_label_escape(shad_cluster)
    return f'sum(increase(envoy_cluster_upstream_rq_total{{envoy_cluster_name="{esc_cluster}"}}[{window}]))'


def build_diferencia_session_error_rate_query(session: dict[str, Any], window: str = "10s") -> str:
    """Build a session-scoped PromQL error-rate query against Diferencia candidate telemetry.

    Counts both HTTP 5xx candidate responses and upstream transport failures ('error')
    tagged with this session's X-Shadow-Session-ID label.
    """
    session_id = str(session.get("id", "")).strip()
    if not session_id:
        return ""
    esc_sid = _prom_label_escape(session_id)
    return (
        f'sum(rate(diferencia_candidate_responses_total{{session_id="{esc_sid}",status_class=~"5xx|error"}}[{window}]))'
        f' / clamp_min(sum(rate(diferencia_candidate_responses_total{{session_id="{esc_sid}"}}[{window}])), 0.001)'
    )


def build_diferencia_session_sample_count_query(session: dict[str, Any], window: str = "10s") -> str:
    """Build a session-scoped PromQL request-count query against Diferencia candidate telemetry."""
    session_id = str(session.get("id", "")).strip()
    if not session_id:
        return ""
    esc_sid = _prom_label_escape(session_id)
    return f'sum(increase(diferencia_candidate_responses_total{{session_id="{esc_sid}"}}[{window}]))'


def detect_shared_shadow_clusters(sessions: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Return mapping of shadow_cluster -> sorted session IDs when >=2 sessions share a cluster."""
    groups: dict[str, list[str]] = {}
    for session in sessions:
        _, shad_cluster = resolve_session_cluster_names(session)
        sid = str(session.get("id", ""))
        if shad_cluster and sid:
            groups.setdefault(shad_cluster, []).append(sid)
    return {cluster: sorted(sids) for cluster, sids in groups.items() if len(sids) >= 2}


def half_open_probe_percentage(session: dict[str, Any]) -> int:
    """Compute a low-risk mirror percentage for HALF_OPEN recovery probing."""
    configured = max(0, min(100, int(session.get("mirror_percentage", 0) or 0)))
    if configured == 0:
        return 0
    return max(1, min(10, configured))


def _default_recovery_threshold(trip_threshold: float) -> float:
    return round(max(0.0, min(trip_threshold, trip_threshold * 0.5)), 4)


def _clamp_threshold(value: Any, fallback: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return fallback
    if v != v:  # NaN
        return fallback
    return max(0.0, min(1.0, v))


@dataclass
class CircuitBreakerEntry:
    session_id: str
    state: str = "CLOSED"  # CLOSED | HALF_OPEN | OPEN
    failure_count: int = 0
    success_count: int = 0
    consecutive_failures: int = 0
    half_open_successes: int = 0
    last_error_rate: float = 0.0
    last_sample_count: float | None = None
    last_sample_timestamp: float | None = None
    last_skip_reason: str | None = None
    threshold: float = DEFAULT_THRESHOLD
    recovery_threshold: float = 0.10
    min_samples: int = DEFAULT_MIN_SAMPLES
    recovery_successes_required: int = DEFAULT_RECOVERY_SUCCESSES_REQUIRED
    max_metric_age_seconds: float = DEFAULT_MAX_METRIC_AGE_SECONDS
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    opened_at: float | None = None
    last_evaluated_at: str | None = None
    last_recovered_at: str | None = None
    shadow_cluster: str = ""
    attribution_status: str = "ISOLATED"
    shared_with: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "failure_count": self.failure_count,
            "success_count": self.success_count,
            "consecutive_failures": self.consecutive_failures,
            "half_open_successes": self.half_open_successes,
            "last_error_rate": round(self.last_error_rate, 4),
            "last_sample_count": round(self.last_sample_count, 2) if self.last_sample_count is not None else None,
            "last_sample_timestamp": self.last_sample_timestamp,
            "last_skip_reason": self.last_skip_reason,
            "threshold": self.threshold,
            "recovery_threshold": self.recovery_threshold,
            "min_samples": self.min_samples,
            "recovery_successes_required": self.recovery_successes_required,
            "max_metric_age_seconds": self.max_metric_age_seconds,
            "cooldown_seconds": self.cooldown_seconds,
            "opened_at": self.opened_at,
            "last_evaluated_at": self.last_evaluated_at,
            "last_recovered_at": self.last_recovered_at,
            "shadow_cluster": self.shadow_cluster,
            "attribution_status": self.attribution_status,
            "shared_with": list(self.shared_with),
        }

    @classmethod
    def from_session(cls, session: dict[str, Any]) -> "CircuitBreakerEntry":
        raw = session.get("circuit_breaker")
        raw = raw if isinstance(raw, dict) else {}
        status = str(session.get("status", "")).upper()
        tripped = bool(session.get("circuit_breaker_active")) or status == "CIRCUIT_BREAKER_TRIPPED"
        if tripped:
            state = "OPEN"
        elif status == "CIRCUIT_BREAKER_HALF_OPEN":
            state = "HALF_OPEN"
        else:
            state = str(raw.get("state", "CLOSED")).upper()
            if state not in VALID_STATES:
                state = "CLOSED"

        threshold = _clamp_threshold(
            session.get("circuit_breaker_threshold", raw.get("threshold", DEFAULT_THRESHOLD)),
            DEFAULT_THRESHOLD,
        )
        raw_rec = session.get("circuit_breaker_recovery_threshold", raw.get("recovery_threshold"))
        recovery_threshold = (
            _clamp_threshold(raw_rec, _default_recovery_threshold(threshold))
            if raw_rec is not None
            else _default_recovery_threshold(threshold)
        )
        recovery_threshold = min(recovery_threshold, threshold)

        min_samples = max(1, int(session.get("circuit_breaker_min_samples", raw.get("min_samples", DEFAULT_MIN_SAMPLES)) or DEFAULT_MIN_SAMPLES))
        rec_required = max(
            1,
            int(
                session.get(
                    "circuit_breaker_recovery_successes_required",
                    raw.get("recovery_successes_required", DEFAULT_RECOVERY_SUCCESSES_REQUIRED),
                )
                or DEFAULT_RECOVERY_SUCCESSES_REQUIRED
            ),
        )
        max_age = max(
            1.0,
            float(
                session.get(
                    "circuit_breaker_max_metric_age_seconds",
                    raw.get("max_metric_age_seconds", DEFAULT_MAX_METRIC_AGE_SECONDS),
                )
                or DEFAULT_MAX_METRIC_AGE_SECONDS
            ),
        )
        cooldown = max(
            0.0,
            float(session.get("circuit_breaker_cooldown_seconds", raw.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))),
        )

        _, current_cluster = resolve_session_cluster_names(session)
        stored_cluster = str(raw.get("shadow_cluster") or current_cluster)
        attr_status = str(raw.get("attribution_status", "ISOLATED")).upper()
        if attr_status not in VALID_ATTRIBUTION_STATUSES:
            attr_status = "ISOLATED"
        raw_shared = raw.get("shared_with")
        shared_with = (
            sorted({str(x) for x in raw_shared if str(x) and str(x) != str(session["id"])})
            if isinstance(raw_shared, list)
            else []
        )
        raw_sc = raw.get("last_sample_count")
        last_sc = float(raw_sc) if raw_sc is not None else None
        raw_st = raw.get("last_sample_timestamp")
        last_st = float(raw_st) if raw_st is not None else None
        return cls(
            session_id=str(session["id"]),
            state=state,
            failure_count=max(0, int(raw.get("failure_count", 0) or 0)),
            success_count=max(0, int(raw.get("success_count", 0) or 0)),
            consecutive_failures=max(0, int(raw.get("consecutive_failures", 0) or 0)),
            half_open_successes=max(0, int(raw.get("half_open_successes", 0) or 0)),
            last_error_rate=float(raw.get("last_error_rate", 0.0) or 0.0),
            last_sample_count=last_sc,
            last_sample_timestamp=last_st,
            last_skip_reason=raw.get("last_skip_reason"),
            threshold=threshold,
            recovery_threshold=recovery_threshold,
            min_samples=min_samples,
            recovery_successes_required=rec_required,
            max_metric_age_seconds=max_age,
            cooldown_seconds=cooldown,
            opened_at=raw.get("opened_at"),
            last_evaluated_at=raw.get("last_evaluated_at"),
            last_recovered_at=raw.get("last_recovered_at"),
            shadow_cluster=stored_cluster,
            attribution_status=attr_status,
            shared_with=shared_with,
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
        _, current_cluster = resolve_session_cluster_names(session)
        with self._lock:
            entry = CircuitBreakerEntry.from_session(session)
            if current_cluster and entry.shadow_cluster and entry.shadow_cluster != current_cluster:
                self._reset_for_cluster_change(entry, current_cluster)
            elif current_cluster and not entry.shadow_cluster:
                entry.shadow_cluster = current_cluster
            self._entries[sid] = entry
            return CircuitBreakerEntry(**entry.to_dict(), session_id=entry.session_id)

    @staticmethod
    def _reset_for_cluster_change(entry: CircuitBreakerEntry, new_cluster: str) -> bool:
        was_non_closed = entry.state in {"OPEN", "HALF_OPEN"}
        entry.state = "CLOSED"
        entry.failure_count = 0
        entry.success_count = 0
        entry.consecutive_failures = 0
        entry.half_open_successes = 0
        entry.last_error_rate = 0.0
        entry.last_sample_count = None
        entry.last_sample_timestamp = None
        entry.last_skip_reason = None
        entry.opened_at = None
        entry.shadow_cluster = new_cluster
        entry.attribution_status = "ISOLATED"
        entry.shared_with = []
        return was_non_closed

    @staticmethod
    def _refresh_config(entry: CircuitBreakerEntry, session: dict[str, Any]) -> None:
        entry.threshold = _clamp_threshold(session.get("circuit_breaker_threshold", entry.threshold), entry.threshold)
        raw_rec = session.get("circuit_breaker_recovery_threshold")
        if raw_rec is not None:
            entry.recovery_threshold = min(_clamp_threshold(raw_rec, entry.recovery_threshold), entry.threshold)
        else:
            entry.recovery_threshold = min(entry.recovery_threshold, entry.threshold)
        if "circuit_breaker_min_samples" in session:
            entry.min_samples = max(1, int(session["circuit_breaker_min_samples"]))
        if "circuit_breaker_recovery_successes_required" in session:
            entry.recovery_successes_required = max(1, int(session["circuit_breaker_recovery_successes_required"]))
        if "circuit_breaker_max_metric_age_seconds" in session:
            entry.max_metric_age_seconds = max(1.0, float(session["circuit_breaker_max_metric_age_seconds"]))
        entry.cooldown_seconds = max(0.0, float(session.get("circuit_breaker_cooldown_seconds", entry.cooldown_seconds)))

    def get(self, session_id: str) -> CircuitBreakerEntry | None:
        with self._lock:
            entry = self._entries.get(session_id)
            if entry is None:
                return None
            return CircuitBreakerEntry(**entry.to_dict(), session_id=entry.session_id)

    def remove(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)

    def mark_pending_identity(
        self,
        session: dict[str, Any],
        *,
        now_iso: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Record that canonical status.resolvedShadowCluster is not yet published by the Go operator."""
        sid = str(session["id"])
        ts_iso = now_iso or datetime.now(timezone.utc).isoformat()
        with self._lock:
            entry = self._entries.get(sid)
            if entry is None:
                entry = CircuitBreakerEntry.from_session(session)
                self._entries[sid] = entry
            changed = entry.attribution_status != "PENDING_CLUSTER_IDENTITY"
            entry.attribution_status = "PENDING_CLUSTER_IDENTITY"
            entry.shared_with = []
            entry.last_skip_reason = "pending_cluster_identity"
            entry.last_evaluated_at = ts_iso
            return changed, entry.to_dict()

    def mark_ambiguous(
        self,
        session: dict[str, Any],
        shared_with: list[str],
        *,
        now_iso: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Record that telemetry for this session's shared cluster lacks session-level attribution.

        Does not alter failure/success counts or trip/recover state, preventing false cross-session trips.
        Returns (changed_attribution, entry_dict).
        """
        sid = str(session["id"])
        _, current_cluster = resolve_session_cluster_names(session)
        others = sorted({s for s in shared_with if s and s != sid})
        ts_iso = now_iso or datetime.now(timezone.utc).isoformat()
        with self._lock:
            entry = self._entries.get(sid)
            if entry is None:
                entry = CircuitBreakerEntry.from_session(session)
                self._entries[sid] = entry
            if current_cluster and entry.shadow_cluster and entry.shadow_cluster != current_cluster:
                self._reset_for_cluster_change(entry, current_cluster)
            elif current_cluster:
                entry.shadow_cluster = current_cluster
            changed_attr = (
                entry.attribution_status != "SHARED_CLUSTER_AMBIGUOUS"
                or entry.shared_with != others
            )
            entry.attribution_status = "SHARED_CLUSTER_AMBIGUOUS"
            entry.shared_with = others
            entry.last_skip_reason = "shared_cluster_ambiguous"
            entry.last_evaluated_at = ts_iso
            return changed_attr, entry.to_dict()

    def evaluate(
        self,
        session: dict[str, Any],
        error_rate: float | None,
        *,
        now: float | None = None,
        auto_recover: bool | None = None,
        attribution_status: str = "ISOLATED",
        shared_with: list[str] | None = None,
        sample_count: float | None = None,
        sample_timestamp: float | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Evaluate a single session's circuit breaker independently.

        Returns (transition, entry_dict) where transition is one of:
          - "TRIPPED":   CLOSED -> OPEN or HALF_OPEN -> OPEN
          - "HALF_OPEN": OPEN -> HALF_OPEN after cooldown elapsed
          - "RECOVERED": HALF_OPEN -> CLOSED after recovery_successes_required healthy probes
                         (or reset to CLOSED when shadow_cluster changed)
          - "UNCHANGED": remained in current state
        """
        sid = str(session["id"])
        _, current_cluster = resolve_session_cluster_names(session)
        now_ts = time.time() if now is None else now
        now_iso = datetime.now(timezone.utc).isoformat()
        should_auto_recover = (
            bool(session.get("circuit_breaker_auto_recover", False))
            if auto_recover is None
            else auto_recover
        )
        norm_attr = attribution_status if attribution_status in VALID_ATTRIBUTION_STATUSES else "ISOLATED"
        others = sorted({s for s in (shared_with or []) if s and s != sid})

        with self._lock:
            entry = self._entries.get(sid)
            if entry is None:
                entry = CircuitBreakerEntry.from_session(session)
                self._entries[sid] = entry

            was_non_closed_before_cluster_change = False
            if current_cluster and entry.shadow_cluster and entry.shadow_cluster != current_cluster:
                was_non_closed_before_cluster_change = self._reset_for_cluster_change(entry, current_cluster)
            elif current_cluster and not entry.shadow_cluster:
                entry.shadow_cluster = current_cluster

            self._refresh_config(entry, session)
            entry.last_evaluated_at = now_iso
            entry.attribution_status = norm_attr
            entry.shared_with = others

            # Check OPEN -> HALF_OPEN cooldown transition even when telemetry is temporarily missing
            # so recovery probing can resume once the cooldown elapses.
            if (
                entry.state == "OPEN"
                and should_auto_recover
                and entry.opened_at is not None
                and (now_ts - entry.opened_at) >= entry.cooldown_seconds
            ):
                entry.state = "HALF_OPEN"
                entry.half_open_successes = 0
                entry.last_skip_reason = None
                if error_rate is None:
                    return "HALF_OPEN", entry.to_dict()
                # If caller supplied telemetry on the same tick, validate it before promoting/reopening.
                skip = self._check_sample_quality(entry, error_rate, sample_count, sample_timestamp, now_ts)
                if skip is not None:
                    entry.last_skip_reason = skip
                    return "HALF_OPEN", entry.to_dict()
                return self._apply_half_open_sample(entry, error_rate, sample_count, sample_timestamp, now_ts, now_iso, transitioned_from_open=True)

            skip = self._check_sample_quality(entry, error_rate, sample_count, sample_timestamp, now_ts)
            if skip is not None:
                entry.last_skip_reason = skip
                if sample_count is not None:
                    entry.last_sample_count = float(sample_count)
                if sample_timestamp is not None:
                    entry.last_sample_timestamp = float(sample_timestamp)
                if was_non_closed_before_cluster_change:
                    entry.last_recovered_at = now_iso
                    return "RECOVERED", entry.to_dict()
                return "UNCHANGED", entry.to_dict()

            assert error_rate is not None
            entry.last_skip_reason = None
            entry.last_error_rate = float(error_rate)
            entry.last_sample_count = float(sample_count) if sample_count is not None else entry.last_sample_count
            entry.last_sample_timestamp = float(sample_timestamp) if sample_timestamp is not None else entry.last_sample_timestamp

            if entry.state == "CLOSED":
                if error_rate > entry.threshold:
                    entry.failure_count += 1
                    entry.consecutive_failures += 1
                    entry.half_open_successes = 0
                    entry.state = "OPEN"
                    entry.opened_at = now_ts
                    return "TRIPPED", entry.to_dict()
                entry.success_count += 1
                entry.consecutive_failures = 0
                if was_non_closed_before_cluster_change:
                    entry.last_recovered_at = now_iso
                    return "RECOVERED", entry.to_dict()
                return "UNCHANGED", entry.to_dict()

            if entry.state == "HALF_OPEN":
                return self._apply_half_open_sample(entry, error_rate, sample_count, sample_timestamp, now_ts, now_iso, transitioned_from_open=False)

            # Currently OPEN and cooldown has NOT elapsed (or auto_recover is False).
            if error_rate > entry.threshold:
                entry.failure_count += 1
                entry.consecutive_failures += 1
            return "UNCHANGED", entry.to_dict()

    @staticmethod
    def _check_sample_quality(
        entry: CircuitBreakerEntry,
        error_rate: float | None,
        sample_count: float | None,
        sample_timestamp: float | None,
        now_ts: float,
    ) -> str | None:
        if error_rate is None or error_rate != error_rate:  # None or NaN
            return "missing_telemetry"
        if sample_timestamp is not None and (now_ts - sample_timestamp) > entry.max_metric_age_seconds:
            return "stale_metric"
        if sample_count is not None and sample_count < entry.min_samples:
            return "insufficient_samples"
        return None

    @staticmethod
    def _apply_half_open_sample(
        entry: CircuitBreakerEntry,
        error_rate: float,
        sample_count: float | None,
        sample_timestamp: float | None,
        now_ts: float,
        now_iso: str,
        *,
        transitioned_from_open: bool,
    ) -> tuple[str, dict[str, Any]]:
        entry.last_skip_reason = None
        entry.last_error_rate = float(error_rate)
        if sample_count is not None:
            entry.last_sample_count = float(sample_count)
        if sample_timestamp is not None:
            entry.last_sample_timestamp = float(sample_timestamp)

        # Any sample exceeding recovery_threshold immediately reopens the breaker and restarts cooldown.
        if error_rate > entry.recovery_threshold:
            entry.state = "OPEN"
            entry.half_open_successes = 0
            entry.failure_count += 1
            entry.consecutive_failures += 1
            entry.opened_at = now_ts
            return "TRIPPED", entry.to_dict()

        entry.half_open_successes += 1
        entry.success_count += 1
        if entry.half_open_successes >= entry.recovery_successes_required:
            entry.state = "CLOSED"
            entry.consecutive_failures = 0
            entry.half_open_successes = 0
            entry.opened_at = None
            entry.last_recovered_at = now_iso
            return "RECOVERED", entry.to_dict()

        return ("HALF_OPEN" if transitioned_from_open else "UNCHANGED"), entry.to_dict()

    def reset(self, session: dict[str, Any]) -> dict[str, Any]:
        sid = str(session["id"])
        _, current_cluster = resolve_session_cluster_names(session)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            entry = self._entries.get(sid) or CircuitBreakerEntry.from_session(session)
            entry.state = "CLOSED"
            entry.consecutive_failures = 0
            entry.half_open_successes = 0
            entry.opened_at = None
            entry.last_skip_reason = None
            entry.last_recovered_at = now_iso
            self._refresh_config(entry, session)
            if current_cluster:
                entry.shadow_cluster = current_cluster
            entry.attribution_status = "ISOLATED"
            entry.shared_with = []
            self._entries[sid] = entry
            return entry.to_dict()

    def prune_missing(self, active_session_ids: set[str]) -> None:
        with self._lock:
            stale = [sid for sid in self._entries if sid not in active_session_ids]
            for sid in stale:
                del self._entries[sid]
