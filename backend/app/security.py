import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import httpx
from fastapi import Header, HTTPException, Request, status

from .audit import emit_audit_event
from .config import (
    ALLOW_PRIVATE_CIDRS,
    TOKEN_PERSISTENCE_REQUIRED,
    TOKEN_STATE_FILE,
    validate_security_config,
)
from .k8s_bridge import k8s_bridge

ALLOWED_SCHEMES = {"http", "https"}

BLOCKED_HOSTS = {
    "kubernetes.default.svc",
    "kubernetes.default.svc.cluster.local",
    "kubernetes.default",
    "kubernetes",
    "localhost",
    "metadata.google.internal",
    "metadata.azure.internal",
    "metadata",
    "instance-data",
}

METADATA_IPS = {
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
}


def generate_secure_token() -> str:
    """Generate a cryptographically strong URL-safe bearer token (>= 43 chars)."""
    return secrets.token_urlsafe(32)


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class _TokenRecord:
    value: str
    digest: str
    expires_at: float | None = None


class TokenManager:
    """Thread-safe and process-safe API token lifecycle manager.

    Supports expiration, revocation (SHA-256 digests only), and atomic rotation.
    When persistence_required is True (production default), startup and mutations
    fail closed if the revocation state file is unset, unwritable, or corrupted.
    Single-host multi-process access is coordinated with flock(); multi-replica
    deployments across separate filesystems require a shared transactional DB.
    """

    def __init__(
        self,
        state_file: Path | str | None = None,
        *,
        persistence_required: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._state_file = Path(state_file) if state_file else None
        self._persistence_required = bool(persistence_required)
        self._active: list[_TokenRecord] = []
        self._revoked_digests: set[str] = set()
        self._loaded = False

    def configure(
        self,
        state_file: Path | str | None,
        *,
        persistence_required: bool,
    ) -> None:
        with self._lock:
            self._state_file = Path(state_file) if state_file else None
            self._persistence_required = bool(persistence_required)
            self._loaded = False

    def _lock_path(self) -> Path:
        assert self._state_file is not None
        return self._state_file.with_name(f"{self._state_file.name}.lock")

    def _acquire_file_lock(self, *, shared: bool):
        assert self._state_file is not None
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._lock_path(), "a+", encoding="utf-8")
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        return fh

    @staticmethod
    def _release_file_lock(fh) -> None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    def _ensure_persistence_ready_locked(self) -> None:
        if not self._persistence_required:
            return
        if not self._state_file:
            raise RuntimeError(
                "TOKEN_PERSISTENCE_REQUIRED is enabled but TOKEN_STATE_FILE is empty. "
                "Configure a writable persistent path or set SHADOWCAST_DEV_MODE=1 for dev only."
            )
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            if not os.access(str(self._state_file.parent), os.W_OK | os.X_OK):
                raise PermissionError(f"directory {self._state_file.parent} is not writable")
            if self._state_file.exists():
                lock_fh = self._acquire_file_lock(shared=True)
                try:
                    self._load_revocations_locked(strict=True)
                finally:
                    self._release_file_lock(lock_fh)
            else:
                lock_fh = self._acquire_file_lock(shared=False)
                try:
                    if not self._state_file.exists():
                        self._save_revocations_locked()
                finally:
                    self._release_file_lock(lock_fh)
        except Exception as exc:
            raise RuntimeError(
                f"Refusing to start without valid persistent token revocation state at {self._state_file}: {exc}"
            ) from exc

    def _load_revocations_locked(self, *, strict: bool = False) -> None:
        if not self._state_file or not self._state_file.exists():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("revoked_digests"), list):
                raise ValueError("expected JSON object with 'revoked_digests' list")
            for entry in raw["revoked_digests"]:
                if not isinstance(entry, str) or len(entry) != 64:
                    raise ValueError("invalid SHA-256 digest entry in token state file")
            self._revoked_digests.update(raw["revoked_digests"])
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            if strict or self._persistence_required:
                raise RuntimeError(f"Corrupt or unreadable token revocation state at {self._state_file}: {exc}") from exc

    def _save_revocations_locked(self) -> None:
        if not self._state_file:
            if self._persistence_required:
                raise RuntimeError("TOKEN_PERSISTENCE_REQUIRED is enabled but TOKEN_STATE_FILE is unset")
            return
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"schema_version": 1, "revoked_digests": sorted(self._revoked_digests)},
            indent=2,
        ).encode("utf-8")
        fd, tmp_path = tempfile.mkstemp(prefix=f".{self._state_file.name}.", suffix=".tmp", dir=str(self._state_file.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._state_file)
            tmp_path = None
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def refresh(self, *, ttl_seconds: float | None = None, reset_revocations: bool = False) -> list[str]:
        """Re-read and validate configured API tokens from environment."""
        tokens = validate_security_config()
        now = time.time()
        exp = (now + ttl_seconds) if ttl_seconds is not None else None
        with self._lock:
            if reset_revocations:
                self._revoked_digests.clear()
                if self._persistence_required:
                    self._ensure_persistence_ready_locked()
            else:
                self._ensure_persistence_ready_locked()
                if self._state_file and self._state_file.exists():
                    lock_fh = self._acquire_file_lock(shared=True)
                    try:
                        self._load_revocations_locked(strict=self._persistence_required)
                    finally:
                        self._release_file_lock(lock_fh)
            self._active = [
                _TokenRecord(value=t, digest=_token_digest(t), expires_at=exp)
                for t in tokens
                if _token_digest(t) not in self._revoked_digests
            ]
            self._loaded = True
            return [rec.value for rec in self._active]

    def active_tokens(self) -> list[str]:
        with self._lock:
            if not self._loaded:
                self.refresh()
            now = time.time()
            return [
                rec.value
                for rec in self._active
                if rec.digest not in self._revoked_digests
                and (rec.expires_at is None or rec.expires_at > now)
            ]

    def register_token(self, token: str, *, expires_at: float | None = None) -> None:
        if len(token) < 16:
            raise ValueError("API token must be at least 16 characters long")
        digest = _token_digest(token)
        with self._lock:
            if self._state_file and self._state_file.exists():
                lock_fh = self._acquire_file_lock(shared=True)
                try:
                    self._load_revocations_locked(strict=self._persistence_required)
                finally:
                    self._release_file_lock(lock_fh)
            if digest in self._revoked_digests:
                raise ValueError("Cannot register a previously revoked API token")
            self._active = [r for r in self._active if r.digest != digest]
            self._active.append(_TokenRecord(value=token, digest=digest, expires_at=expires_at))
            self._loaded = True

    def revoke_token(self, token: str) -> None:
        digest = _token_digest(token)
        with self._lock:
            if self._state_file:
                lock_fh = self._acquire_file_lock(shared=False)
                try:
                    self._load_revocations_locked(strict=self._persistence_required)
                    self._revoked_digests.add(digest)
                    self._active = [r for r in self._active if r.digest != digest]
                    self._save_revocations_locked()
                finally:
                    self._release_file_lock(lock_fh)
            else:
                if self._persistence_required:
                    raise RuntimeError("TOKEN_PERSISTENCE_REQUIRED is enabled but TOKEN_STATE_FILE is unset")
                self._revoked_digests.add(digest)
                self._active = [r for r in self._active if r.digest != digest]
        emit_audit_event("auth.token_revoked", outcome="success", details={"token_digest_prefix": digest[:12]})

    def rotate_token(
        self,
        new_token: str | None = None,
        *,
        revoke_old: bool = True,
        ttl_seconds: float | None = None,
    ) -> str:
        """Atomically add a new token and optionally revoke all prior tokens."""
        candidate = new_token if new_token is not None else generate_secure_token()
        if len(candidate) < 16:
            raise ValueError("Rotated API token must be at least 16 characters long")
        new_digest = _token_digest(candidate)
        now = time.time()
        exp = (now + ttl_seconds) if ttl_seconds is not None else None
        with self._lock:
            if self._state_file:
                lock_fh = self._acquire_file_lock(shared=False)
                try:
                    self._load_revocations_locked(strict=self._persistence_required)
                    if new_digest in self._revoked_digests:
                        raise ValueError("Rotated API token matches a previously revoked token")
                    old_digests = [r.digest for r in self._active if r.digest != new_digest]
                    if revoke_old:
                        self._revoked_digests.update(old_digests)
                        self._active = [_TokenRecord(value=candidate, digest=new_digest, expires_at=exp)]
                    else:
                        self._active = [r for r in self._active if r.digest != new_digest]
                        self._active.append(_TokenRecord(value=candidate, digest=new_digest, expires_at=exp))
                    self._loaded = True
                    self._save_revocations_locked()
                finally:
                    self._release_file_lock(lock_fh)
            else:
                if self._persistence_required:
                    raise RuntimeError("TOKEN_PERSISTENCE_REQUIRED is enabled but TOKEN_STATE_FILE is unset")
                old_digests = [r.digest for r in self._active if r.digest != new_digest]
                if revoke_old:
                    self._revoked_digests.update(old_digests)
                    self._active = [_TokenRecord(value=candidate, digest=new_digest, expires_at=exp)]
                else:
                    self._active = [r for r in self._active if r.digest != new_digest]
                    self._active.append(_TokenRecord(value=candidate, digest=new_digest, expires_at=exp))
                self._loaded = True
        emit_audit_event(
            "auth.token_rotated",
            outcome="success",
            details={"revoked_previous_count": len(old_digests) if revoke_old else 0},
        )
        return candidate

    def verify(self, presented: str) -> tuple[bool, str]:
        """Validate token in constant time; returns (ok, reason)."""
        presented_bytes = presented.encode("utf-8")
        presented_digest = _token_digest(presented)
        now = time.time()
        with self._lock:
            if not self._loaded:
                self.refresh()
            records = list(self._active)
            revoked = set(self._revoked_digests)

        matched_active = False
        matched_expired = False
        for rec in records:
            if hmac.compare_digest(presented_bytes, rec.value.encode("utf-8")):
                if rec.expires_at is not None and rec.expires_at <= now:
                    matched_expired = True
                else:
                    matched_active = True

        if presented_digest in revoked:
            return False, "revoked_api_token"
        if matched_active:
            return True, "ok"
        if matched_expired:
            return False, "expired_api_token"
        return False, "invalid_api_token"


token_manager = TokenManager(
    state_file=TOKEN_STATE_FILE or None,
    persistence_required=TOKEN_PERSISTENCE_REQUIRED,
)


def refresh_tokens(*, ttl_seconds: float | None = None, reset_revocations: bool = True) -> list[str]:
    """Re-read and validate configured API tokens (supports runtime rotation tests)."""
    return token_manager.refresh(ttl_seconds=ttl_seconds, reset_revocations=reset_revocations)


def get_active_tokens() -> list[str]:
    return token_manager.active_tokens()


def _is_token_valid(presented: str, valid_tokens: list[str]) -> bool:
    """Compare presented token against every configured token in constant time."""
    matched = False
    for expected in valid_tokens:
        if hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
            matched = True
    return matched


def verify_bearer_token(
    request: Request,
    authorization: str = Header(default=""),
) -> str:
    client_ip = request.client.host if request.client else "unknown"
    if not authorization.startswith("Bearer "):
        emit_audit_event(
            "auth.failure",
            outcome="denied",
            actor=client_ip,
            resource=request.url.path,
            details={"reason": "missing_or_malformed_bearer_header", "method": request.method},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header. Expected: Bearer <token>",
        )

    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        emit_audit_event(
            "auth.failure",
            outcome="denied",
            actor=client_ip,
            resource=request.url.path,
            details={"reason": "empty_api_token", "method": request.method},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid ShadowCast API token.",
        )

    ok, reason = token_manager.verify(token)
    if not ok:
        emit_audit_event(
            "auth.failure",
            outcome="denied",
            actor=client_ip,
            resource=request.url.path,
            details={"reason": reason, "method": request.method},
        )
        detail = (
            "Expired ShadowCast API token."
            if reason == "expired_api_token"
            else ("Revoked ShadowCast API token." if reason == "revoked_api_token" else "Invalid ShadowCast API token.")
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return "admin-token"


def _parse_allowlisted_cidrs() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in ALLOW_PRIVATE_CIDRS:
        try:
            nets.append(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            continue
    return nets


def _normalize_ip(ip_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return None
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_ip_restricted(ip_str: str) -> tuple[bool, str]:
    ip_obj = _normalize_ip(ip_str)
    if ip_obj is None:
        return True, "invalid IP address"

    if str(ip_obj) in METADATA_IPS:
        return True, "cloud metadata endpoint"
    if ip_obj.is_loopback:
        return True, "loopback address"
    if ip_obj.is_link_local:
        return True, "link-local address"
    if ip_obj.is_unspecified:
        return True, "unspecified address"
    if ip_obj.is_multicast:
        return True, "multicast address"
    if ip_obj.is_reserved:
        return True, "reserved address"

    if ip_obj.is_private:
        allow_nets = _parse_allowlisted_cidrs()
        if any(ip_obj in net for net in allow_nets):
            return False, ""
        return True, "private infrastructure network (set SHADOWCAST_ALLOW_PRIVATE_CIDRS to allow explicitly)"

    return False, ""


def resolve_and_validate_url(raw_url: str) -> tuple[str, list[str]]:
    """Validate URL scheme, credentials, hostname, and ALL resolved IPv4/IPv6 addresses.

    Returns (primary_target, validated_ip_list). For verified Kubernetes cluster services
    returns ("k8s-service:<name>", []).
    """
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        emit_audit_event("preflight.ssrf_blocked", outcome="denied", details={"reason": "disallowed_scheme", "scheme": scheme})
        raise HTTPException(status_code=422, detail=f"Security Violation: URL scheme '{scheme}' is not allowed.")

    if parsed.username or parsed.password:
        emit_audit_event("preflight.ssrf_blocked", outcome="denied", details={"reason": "embedded_credentials"})
        raise HTTPException(status_code=422, detail="Security Violation: URLs must not contain embedded credentials.")

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise HTTPException(status_code=422, detail="Invalid URL: missing hostname.")
    if hostname in BLOCKED_HOSTS:
        emit_audit_event("preflight.ssrf_blocked", outcome="denied", details={"reason": "blocked_host", "host": hostname})
        raise HTTPException(status_code=422, detail=f"Security Violation: Host '{hostname}' is restricted.")

    # Direct IP literal check (catches IPv4, IPv6, and IPv4-mapped IPv6 literals)
    literal_ip = _normalize_ip(hostname)
    if literal_ip is not None:
        blocked, reason = _is_ip_restricted(str(literal_ip))
        if blocked:
            emit_audit_event("preflight.ssrf_blocked", outcome="denied", details={"reason": reason, "ip": str(literal_ip)})
            raise HTTPException(status_code=422, detail=f"Security Violation: Target IP {literal_ip} belongs to restricted {reason}.")
        return str(literal_ip), [str(literal_ip)]

    # Allow verified Kubernetes cluster services when backend runs outside cluster DNS
    if hostname.endswith(".svc.cluster.local") or hostname.endswith(".svc"):
        svc_name = hostname.split(".")[0]
        known_services = {s["name"] for s in k8s_bridge.list_cluster_services()}
        if svc_name in known_services:
            return f"k8s-service:{svc_name}", []
        raise HTTPException(status_code=422, detail=f"Kubernetes service '{svc_name}' not found in cluster.")

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise HTTPException(status_code=422, detail=f"DNS resolution failed for host: {hostname}")

    if not addr_info:
        raise HTTPException(status_code=422, detail=f"DNS resolution returned no addresses for host: {hostname}")

    resolved_ips: list[str] = []
    for entry in addr_info:
        norm = _normalize_ip(entry[4][0])
        candidate_ip = str(norm) if norm is not None else entry[4][0]
        blocked, reason = _is_ip_restricted(candidate_ip)
        if blocked:
            emit_audit_event(
                "preflight.ssrf_blocked",
                outcome="denied",
                details={"reason": reason, "host": hostname, "ip": candidate_ip},
            )
            raise HTTPException(
                status_code=422,
                detail=f"Security Violation: Host '{hostname}' resolved to restricted IP {candidate_ip} ({reason}).",
            )
        if candidate_ip not in resolved_ips:
            resolved_ips.append(candidate_ip)

    return resolved_ips[0], resolved_ips


def validate_url_ssrf(raw_url: str) -> str:
    """Validate URL scheme, hostname, and ALL resolved IPv4/IPv6 addresses against SSRF."""
    primary_ip, _ = resolve_and_validate_url(raw_url)
    return primary_ip


async def pinned_http_get(
    raw_url: str,
    pinned_ip: str,
    *,
    timeout: float = 4.0,
    verify_tls: bool = True,
) -> httpx.Response:
    """Perform an HTTP GET directly to the validated pinned_ip to prevent DNS rebinding (TOCTOU).

    Preserves the original Host header and TLS SNI hostname, and strictly disables redirects
    so 3xx responses cannot redirect traffic to prohibited internal addresses.
    """
    ip_obj = _normalize_ip(pinned_ip)
    if ip_obj is None:
        raise HTTPException(status_code=422, detail="Security Violation: Invalid pinned target IP.")
    blocked, reason = _is_ip_restricted(str(ip_obj))
    if blocked:
        raise HTTPException(status_code=422, detail=f"Security Violation: Target IP {ip_obj} belongs to restricted {reason}.")

    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "http").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise HTTPException(status_code=422, detail=f"Security Violation: URL scheme '{scheme}' is not allowed.")

    orig_host = parsed.hostname or ""
    default_port = 443 if scheme == "https" else 80
    port = parsed.port or default_port
    host_header = orig_host if port == default_port else f"{orig_host}:{port}"

    formatted_ip = f"[{ip_obj}]" if isinstance(ip_obj, ipaddress.IPv6Address) else str(ip_obj)
    netloc = f"{formatted_ip}:{port}"
    pinned_url = urlunparse((scheme, netloc, parsed.path or "/", parsed.params, parsed.query, ""))

    extensions = {"sni_hostname": orig_host} if scheme == "https" and orig_host else {}
    headers = {"Host": host_header} if orig_host else {}

    async with httpx.AsyncClient(timeout=timeout, verify=verify_tls, follow_redirects=False) as hc:
        resp = await hc.get(pinned_url, headers=headers, extensions=extensions)
        if 300 <= resp.status_code < 400:
            emit_audit_event(
                "preflight.ssrf_redirect_blocked",
                outcome="denied",
                details={"host": orig_host, "status_code": resp.status_code},
            )
            raise HTTPException(
                status_code=422,
                detail=f"Security Violation: Redirect ({resp.status_code}) blocked during SSRF-safe preflight check.",
            )
        return resp
