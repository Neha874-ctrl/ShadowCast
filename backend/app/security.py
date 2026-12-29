import hmac
import ipaddress
import socket
from urllib.parse import urlparse

from fastapi import Header, HTTPException, Request, status

from .audit import emit_audit_event
from .config import ALLOW_PRIVATE_CIDRS, validate_security_config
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

_ACTIVE_TOKENS: list[str] | None = None


def refresh_tokens() -> list[str]:
    """Re-read and validate configured API tokens (supports runtime rotation tests)."""
    global _ACTIVE_TOKENS
    _ACTIVE_TOKENS = validate_security_config()
    return _ACTIVE_TOKENS


def get_active_tokens() -> list[str]:
    if _ACTIVE_TOKENS is None:
        return refresh_tokens()
    return _ACTIVE_TOKENS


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
    if not token or not _is_token_valid(token, get_active_tokens()):
        emit_audit_event(
            "auth.failure",
            outcome="denied",
            actor=client_ip,
            resource=request.url.path,
            details={"reason": "invalid_api_token", "method": request.method},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid ShadowCast API token.",
        )
    return "admin-token"


def _parse_allowlisted_cidrs() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in ALLOW_PRIVATE_CIDRS:
        try:
            nets.append(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            continue
    return nets


def _is_ip_restricted(ip_str: str) -> tuple[bool, str]:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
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


def validate_url_ssrf(raw_url: str) -> str:
    """Validate URL scheme, hostname, and ALL resolved IPv4/IPv6 addresses against SSRF."""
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

    # Direct IP literal check (catches decimal/IPv4-mapped IPv6 tricks parsed by ipaddress)
    try:
        literal_ip = ipaddress.ip_address(hostname)
        # Unwrap IPv4-mapped IPv6 addresses like ::ffff:169.254.169.254
        if isinstance(literal_ip, ipaddress.IPv6Address) and literal_ip.ipv4_mapped:
            literal_ip = literal_ip.ipv4_mapped
        blocked, reason = _is_ip_restricted(str(literal_ip))
        if blocked:
            emit_audit_event("preflight.ssrf_blocked", outcome="denied", details={"reason": reason, "ip": str(literal_ip)})
            raise HTTPException(status_code=422, detail=f"Security Violation: Target IP {literal_ip} belongs to restricted {reason}.")
        return str(literal_ip)
    except ValueError:
        pass

    # Allow verified Kubernetes cluster services when backend runs outside cluster DNS
    if hostname.endswith(".svc.cluster.local") or hostname.endswith(".svc"):
        svc_name = hostname.split(".")[0]
        known_services = {s["name"] for s in k8s_bridge.list_cluster_services()}
        if svc_name in known_services:
            return f"k8s-service:{svc_name}"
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
        candidate_ip = entry[4][0]
        # Normalize IPv4-mapped IPv6 addresses before classification
        try:
            ip_obj = ipaddress.ip_address(candidate_ip)
            if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
                candidate_ip = str(ip_obj.ipv4_mapped)
        except ValueError:
            pass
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

    return resolved_ips[0]
