"""Crash-safe, concurrency-safe JSON session persistence and restart reconciliation.

Fixes:
  - Problem #8: Prevents torn/corrupt JSON writes and race conditions by combining
    an in-process RLock, a cross-process flock on a sibling lock file, temp-file +
    fsync + atomic os.replace(), owner-only permissions (0o600), and corrupt-file backup.
  - Problem #9: Normalizes session state invariants on load (eliminating split-brain
    between /metrics and HTTP SD targets) and reconciles persisted sessions against
    live Kubernetes ShadowPolicy CRs on startup.
"""

from __future__ import annotations

import copy
import fcntl
import json
import logging
import os
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .audit import emit_audit_event
from .circuit_breaker import CircuitBreakerEntry
from .telemetry import build_grafana_url

logger = logging.getLogger("shadowcast.state_store")

SCHEMA_VERSION = 2
MAX_ANOMALIES = 500
VALID_STATUSES = {
    "INITIALIZED",
    "ACTIVE",
    "PAUSED",
    "CIRCUIT_BREAKER_TRIPPED",
    "CIRCUIT_BREAKER_HALF_OPEN",
}


def session_state_code(session: dict[str, Any]) -> int:
    """Canonical session state code shared by /metrics, HTTP SD, and /healthz.

    Returns:
      0 = INITIALIZED
      1 = ACTIVE (actively mirroring)
      2 = PAUSED
      3 = CIRCUIT_BREAKER_TRIPPED (OPEN)
      4 = CIRCUIT_BREAKER_HALF_OPEN (probing recovery)
    """
    status = str(session.get("status", "")).upper()
    if session.get("circuit_breaker_active") or status == "CIRCUIT_BREAKER_TRIPPED":
        return 3
    if status == "CIRCUIT_BREAKER_HALF_OPEN":
        return 4
    if status == "ACTIVE":
        return 1
    if status == "PAUSED":
        return 2
    return 0


def is_session_actively_mirroring(session: dict[str, Any]) -> bool:
    """Single source of truth for whether a session is fully ACTIVE (not paused/tripped/half-open)."""
    return session_state_code(session) == 1


def is_session_scraping_metrics(session: dict[str, Any]) -> bool:
    """Return True for sessions whose metrics must remain scraped (ACTIVE or HALF_OPEN probing)."""
    return session_state_code(session) in {1, 4}


def normalize_session(session: dict[str, Any]) -> bool:
    """Enforce consistent in-memory/persisted invariants on a session dict.

    Returns True if any field was modified.
    """
    changed = False

    raw_status = str(session.get("status", "INITIALIZED")).upper()
    if raw_status not in VALID_STATUSES:
        raw_status = "INITIALIZED"
    if session.get("status") != raw_status:
        session["status"] = raw_status
        changed = True

    # Ensure circuit_breaker_active, status, and nested circuit_breaker.state never contradict.
    cb_active = bool(session.get("circuit_breaker_active", False))
    if cb_active and session["status"] != "CIRCUIT_BREAKER_TRIPPED":
        session["status"] = "CIRCUIT_BREAKER_TRIPPED"
        changed = True
    elif session["status"] == "CIRCUIT_BREAKER_TRIPPED" and not cb_active:
        session["circuit_breaker_active"] = True
        changed = True
    elif (
        session["status"] == "ACTIVE"
        and isinstance(session.get("circuit_breaker"), dict)
        and str(session["circuit_breaker"].get("state", "")).upper() == "HALF_OPEN"
    ):
        session["status"] = "CIRCUIT_BREAKER_HALF_OPEN"
        changed = True

    # Clamp mirror_percentage to valid integer range [0, 100].
    try:
        pct = int(session.get("mirror_percentage", 0) or 0)
    except (TypeError, ValueError):
        pct = 0
    pct = max(0, min(100, pct))
    if session.get("mirror_percentage") != pct:
        session["mirror_percentage"] = pct
        changed = True

    # Keep prometheus_active strictly aligned with canonical scraping state (ACTIVE or HALF_OPEN).
    expected_prom_active = is_session_scraping_metrics(session)
    if session.get("prometheus_active") is not expected_prom_active:
        session["prometheus_active"] = expected_prom_active
        changed = True

    # Refresh persisted grafana_url if one was already generated so disk matches API output.
    if session.get("grafana_url") and session.get("primary_url") and session.get("shadow_url") and session.get("id"):
        rebuilt = build_grafana_url(session)
        if session["grafana_url"] != rebuilt:
            session["grafana_url"] = rebuilt
            changed = True

    # Normalize isolated per-session circuit_breaker state dict so restarts preserve exact state.
    if session.get("id"):
        normalized_cb = CircuitBreakerEntry.from_session(session).to_dict()
        if session.get("circuit_breaker") != normalized_cb:
            session["circuit_breaker"] = normalized_cb
            changed = True

    return changed


class SessionStateStore:
    """Thread-safe and process-safe atomic JSON store for ShadowCast sessions and anomalies."""

    def __init__(self, state_file: Path):
        self.state_file = Path(state_file)
        self.lock_file = self.state_file.with_name(f"{self.state_file.name}.lock")
        self._lock = threading.RLock()
        self.sessions: dict[str, dict[str, Any]] = {}
        self.anomalies: list[dict[str, Any]] = []
        self.last_corrupt_backup: str | None = None
        self.last_reconciled_at: str | None = None
        self.last_reconcile_status: str = "not_run"
        self.last_write_error: str | None = None
        self.revision: int = 0
        self.load()

    def _acquire_file_lock(self, shared: bool = False):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_file, "a+", encoding="utf-8")
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fh.fileno(), mode)
        return fh

    @staticmethod
    def _release_file_lock(fh) -> None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    def _backup_corrupt_file(self) -> str | None:
        if not self.state_file.exists():
            return None
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = self.state_file.with_name(f"{self.state_file.name}.corrupt.{ts}")
        try:
            shutil.copy2(self.state_file, backup_path)
            os.chmod(backup_path, 0o600)
            self.last_corrupt_backup = str(backup_path)
            return str(backup_path)
        except OSError as exc:
            logger.error("Failed to back up corrupt session store: %s", exc)
            return None

    def _cleanup_orphaned_tmp_files(self) -> int:
        """Remove leftover temp files left behind by an abruptly terminated writer."""
        removed = 0
        pattern = f".{self.state_file.name}.*.tmp"
        for tmp in self.state_file.parent.glob(pattern):
            try:
                tmp.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def _read_disk_locked(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], int, bool]:
        """Read and validate JSON state from disk while caller holds file lock."""
        raw_text = self.state_file.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON value must be an object")
        sessions_raw = raw.get("sessions", {})
        anomalies_raw = raw.get("anomalies", [])
        if not isinstance(sessions_raw, dict) or not isinstance(anomalies_raw, list):
            raise ValueError("expected 'sessions' object and 'anomalies' list")

        disk_rev = int(raw.get("revision", 0) or 0)
        normalized_any = False
        loaded_sessions: dict[str, dict[str, Any]] = {}
        for sid, sess in sessions_raw.items():
            if not isinstance(sess, dict):
                normalized_any = True
                continue
            sess.setdefault("id", sid)
            if normalize_session(sess):
                normalized_any = True
            loaded_sessions[sid] = sess

        loaded_anomalies: list[dict[str, Any]] = []
        for item in anomalies_raw[-MAX_ANOMALIES:]:
            if isinstance(item, dict):
                loaded_anomalies.append(item)
        return loaded_sessions, loaded_anomalies, disk_rev, normalized_any

    def _refresh_from_disk_if_newer_locked(self) -> bool:
        """Reload disk state when another process committed a newer revision.

        Prevents silent stale overwrites / lost updates across independent processes
        sharing the same local/shared filesystem path. Multi-replica deployments across
        separate filesystems are NOT supported and must use replicas=1 or a shared DB.
        """
        if not self.state_file.exists():
            return False
        try:
            disk_sessions, disk_anomalies, disk_rev, _ = self._read_disk_locked()
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False
        if disk_rev > self.revision:
            self.sessions.clear()
            self.sessions.update(disk_sessions)
            self.anomalies.clear()
            self.anomalies.extend(disk_anomalies)
            self.revision = disk_rev
            return True
        return False

    def load(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """Load, validate, and normalize persisted state from disk."""
        with self._lock:
            self.sessions.clear()
            self.anomalies.clear()
            self._cleanup_orphaned_tmp_files()
            if not self.state_file.exists():
                return self.sessions, self.anomalies

            lock_fh = self._acquire_file_lock(shared=True)
            try:
                loaded_sessions, loaded_anomalies, disk_rev, normalized_any = self._read_disk_locked()
                self.revision = disk_rev
                self.sessions.update(loaded_sessions)
                self.anomalies.extend(loaded_anomalies)
                if normalized_any:
                    logger.info("Normalized session state invariants during load")
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                backup = self._backup_corrupt_file()
                logger.error("Corrupt or unreadable session state at %s (%s); backup=%s", self.state_file, exc, backup)
                emit_audit_event(
                    "state_store.corrupt_detected",
                    outcome="error",
                    actor="system",
                    resource=str(self.state_file),
                    details={"error": str(exc), "backup": backup or "none"},
                )
            finally:
                self._release_file_lock(lock_fh)
            return self.sessions, self.anomalies

    def _save_locked(self) -> None:
        """Atomically persist sessions and anomalies while caller holds RLock and LOCK_EX."""
        tmp_path: str | None = None
        try:
            # Never overwrite a newer disk revision with a lower stale revision.
            disk_rev = self.revision
            if self.state_file.exists():
                try:
                    _, _, on_disk, _ = self._read_disk_locked()
                    if on_disk > disk_rev:
                        disk_rev = on_disk
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    pass
            next_rev = disk_rev + 1
            payload = {
                "schema_version": SCHEMA_VERSION,
                "revision": next_rev,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": self.sessions,
                "anomalies": self.anomalies[-MAX_ANOMALIES:],
            }
            encoded = json.dumps(payload, indent=2, sort_keys=False).encode("utf-8")

            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self.state_file.name}.",
                suffix=".tmp",
                dir=str(self.state_file.parent),
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as tmp_f:
                    tmp_f.write(encoded)
                    tmp_f.flush()
                    os.fsync(tmp_f.fileno())
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise

            os.replace(tmp_path, self.state_file)
            tmp_path = None

            # Flush parent directory entry so rename survives abrupt crashes.
            try:
                dir_fd = os.open(str(self.state_file.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass

            self.revision = next_rev
            self.last_write_error = None
        except OSError as exc:
            self.last_write_error = str(exc)
            logger.error("Failed to atomically save session state: %s", exc)
            raise
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def save(self) -> None:
        """Atomically persist sessions and anomalies to disk with fsync + os.replace."""
        with self._lock:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            lock_fh = self._acquire_file_lock(shared=False)
            try:
                self._save_locked()
            finally:
                self._release_file_lock(lock_fh)

    def snapshot_sessions(self) -> list[dict[str, Any]]:
        """Return a deep-copied list of all sessions under lock."""
        with self._lock:
            return [copy.deepcopy(s) for s in self.sessions.values()]

    def snapshot_anomalies(self, session_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = self.anomalies if not session_id else [a for a in self.anomalies if a.get("session_id") == session_id]
            return copy.deepcopy(items[-limit:])

    def get_session_copy(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            sess = self.sessions.get(session_id)
            return copy.deepcopy(sess) if sess is not None else None

    def put_session(self, session: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            lock_fh = self._acquire_file_lock(shared=False)
            try:
                self._refresh_from_disk_if_newer_locked()
                normalize_session(session)
                self.sessions[session["id"]] = session
                self._save_locked()
                return copy.deepcopy(session)
            finally:
                self._release_file_lock(lock_fh)

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            lock_fh = self._acquire_file_lock(shared=False)
            try:
                self._refresh_from_disk_if_newer_locked()
                if session_id not in self.sessions:
                    return False
                del self.sessions[session_id]
                self._save_locked()
                return True
            finally:
                self._release_file_lock(lock_fh)

    def reconcile_with_k8s(self, live_policies: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
        """Reconcile persisted session status and metrics flags against live ShadowPolicy CRs.

        If live_policies is None (Kubernetes unreachable), persisted sessions are preserved
        unchanged so transient API outages never wipe state.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            summary: dict[str, Any] = {
                "checked": 0,
                "normalized": 0,
                "synced_from_k8s": 0,
                "deactivated_missing": 0,
                "deactivated_zero_mirror": 0,
            }

            changed = False
            for sess in self.sessions.values():
                if normalize_session(sess):
                    summary["normalized"] += 1
                    changed = True

            if live_policies is None:
                self.last_reconcile_status = "skipped_unreachable"
                self.last_reconciled_at = now_iso
                if changed:
                    self.save()
                return summary

            for sid, sess in self.sessions.items():
                summary["checked"] += 1
                crd_name = sid.replace("_", "-")
                policy = live_policies.get(crd_name)
                if policy is None:
                    if is_session_scraping_metrics(sess):
                        sess["status"] = "INITIALIZED"
                        sess["circuit_breaker_active"] = False
                        sess["prometheus_active"] = False
                        if isinstance(sess.get("circuit_breaker"), dict) and sess["circuit_breaker"].get("state") == "HALF_OPEN":
                            sess["circuit_breaker"]["state"] = "CLOSED"
                            sess["circuit_breaker"]["half_open_successes"] = 0
                        sess["k8s_sync"] = {"synced": False, "crd_name": crd_name, "reason": "missing_shadowpolicy_after_restart"}
                        sess["updated_at"] = now_iso
                        summary["deactivated_missing"] += 1
                        changed = True
                        emit_audit_event(
                            "session.restart_reconcile",
                            outcome="deactivated",
                            actor="system",
                            resource=sid,
                            details={"reason": "missing_shadowpolicy_crd"},
                        )
                    elif str(sess.get("status", "")).upper() == "CIRCUIT_BREAKER_TRIPPED":
                        # Preserve tripped status across restarts while flagging orphaned CR.
                        k8s_sync = sess.get("k8s_sync") if isinstance(sess.get("k8s_sync"), dict) else {}
                        if k8s_sync.get("reason") != "missing_shadowpolicy_after_restart":
                            sess["k8s_sync"] = {
                                "synced": False,
                                "crd_name": crd_name,
                                "reason": "missing_shadowpolicy_after_restart",
                            }
                            sess["updated_at"] = now_iso
                            summary["deactivated_missing"] += 1
                            changed = True
                    continue

                spec = policy.get("spec") or {}
                k8s_pct = int(spec.get("mirrorPercentage", 0) or 0)
                k8s_pct = max(0, min(100, k8s_pct))

                if is_session_actively_mirroring(sess):
                    if k8s_pct == 0:
                        sess["status"] = "PAUSED"
                        sess["prometheus_active"] = False
                        sess["k8s_sync"] = {
                            "synced": True,
                            "crd_name": crd_name,
                            "sourceService": spec.get("sourceService"),
                            "targetService": spec.get("targetService"),
                            "reconciled_reason": "zero_mirror_percentage_in_k8s",
                        }
                        sess["updated_at"] = now_iso
                        summary["deactivated_zero_mirror"] += 1
                        changed = True
                        emit_audit_event(
                            "session.restart_reconcile",
                            outcome="paused",
                            actor="system",
                            resource=sid,
                            details={"reason": "k8s_mirror_percentage_zero"},
                        )
                    elif sess.get("mirror_percentage") != k8s_pct:
                        prev_pct = sess.get("mirror_percentage")
                        sess["mirror_percentage"] = k8s_pct
                        sess["updated_at"] = now_iso
                        summary["synced_from_k8s"] += 1
                        changed = True
                        emit_audit_event(
                            "session.restart_reconcile",
                            outcome="synced",
                            actor="system",
                            resource=sid,
                            details={"previous_percentage": prev_pct, "k8s_percentage": k8s_pct},
                        )

            self.last_reconcile_status = "ok"
            self.last_reconciled_at = now_iso
            if changed:
                self.save()
            return summary

    def health_metadata(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state_revision": self.revision,
                "state_store_ok": self.last_write_error is None,
                "last_reconcile_status": self.last_reconcile_status,
                "last_reconciled_at": self.last_reconciled_at,
                "corrupt_backup": self.last_corrupt_backup,
            }
