"""HTTPX API client for the ShadowCast FastAPI control plane.

Matches the verified endpoints in ``backend/app/main.py`` and reuses the shared
TOML configuration from ``~/.config/shadowcast/config.toml``.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional
from urllib.parse import quote

import httpx

from .config import ShadowCastConfig, load_config
from .utils.formatting import extract_error_detail, redact_secrets

logger = logging.getLogger(__name__)


class ShadowCastError(Exception):
    """Base exception for ShadowCast desktop API client failures."""


class ConfigError(ShadowCastError):
    """Raised when the shared TOML config or API token is missing/invalid."""


class AuthenticationError(ShadowCastError):
    """Raised when the backend rejects the Bearer token (HTTP 401/403)."""

    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


class BackendConnectionError(ShadowCastError):
    """Raised when the backend cannot be reached or times out."""


class APIError(ShadowCastError):
    """Raised for non-auth HTTP 4xx/5xx responses from the backend."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class ResponseParseError(ShadowCastError):
    """Raised when the backend returns malformed or unexpected JSON."""


class ShadowCastClient:
    """Thread-safe HTTPX client for the ShadowCast control plane.

    Uses thread-local ``httpx.Client`` instances for safe concurrent connection
    pooling across background worker threads, and never logs API tokens.
    """

    def __init__(
        self,
        config: Optional[ShadowCastConfig] = None,
        *,
        timeout: float = 10.0,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self._config = config if config is not None else load_config()
        self._timeout = httpx.Timeout(connect=5.0, read=timeout, write=timeout, pool=5.0)
        self._transport = transport
        self._local = threading.local()
        self._clients_lock = threading.Lock()
        self._clients: list[httpx.Client] = []
        self._closed = False

    @property
    def config(self) -> ShadowCastConfig:
        return self._config

    @property
    def base_url(self) -> str:
        return self._config.normalized_server_url

    def reload_config(self) -> ShadowCastConfig:
        """Reload `~/.config/shadowcast/config.toml` and reset pooled clients."""
        self._config = load_config(self._config.config_path)
        self._reset_clients()
        return self._config

    def _reset_clients(self) -> None:
        with self._clients_lock:
            old_clients = list(self._clients)
            self._clients.clear()
        self._local = threading.local()
        for client in old_clients:
            try:
                client.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close all pooled HTTPX clients cleanly."""
        self._closed = True
        self._reset_clients()

    def _get_http_client(self) -> httpx.Client:
        client: Optional[httpx.Client] = getattr(self._local, "client", None)
        if client is None or client.is_closed:
            kwargs: dict[str, Any] = {
                "timeout": self._timeout,
                "follow_redirects": False,
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            client = httpx.Client(**kwargs)
            self._local.client = client
            with self._clients_lock:
                if not self._closed:
                    self._clients.append(client)
        return client

    def _require_auth_headers(self) -> dict[str, str]:
        if not self._config.normalized_server_url:
            raise ConfigError(
                self._config.error or f"Missing server_url in {self._config.config_path}."
            )
        if not self._config.has_token:
            raise ConfigError(
                self._config.error
                or (
                    f"Not logged in (no api_token in {self._config.config_path}). "
                    "Run: shadowcast login --server <URL> --token <TOKEN>"
                )
            )
        return {"Authorization": f"Bearer {self._config.api_token.strip()}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        auth_required: bool = True,
        json_body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        base = self.base_url
        if not base:
            raise ConfigError("Backend server URL is empty. Configure it with `shadowcast login`.")

        headers: dict[str, str] = {"Accept": "application/json"}
        if auth_required:
            headers.update(self._require_auth_headers())

        url = f"{base}{path}"
        logger.debug("HTTP %s %s", method, path)

        client = self._get_http_client()
        req_timeout = (
            httpx.Timeout(connect=5.0, read=timeout, write=timeout, pool=5.0)
            if timeout is not None
            else self._timeout
        )

        try:
            resp = client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=req_timeout,
            )
        except httpx.TimeoutException as exc:
            msg = f"Request to {base}{path} timed out."
            logger.warning("%s (%s)", msg, type(exc).__name__)
            raise BackendConnectionError(msg) from exc
        except httpx.RequestError as exc:
            detail = redact_secrets(str(exc), self._config.api_token)
            msg = f"Cannot connect to ShadowCast backend at {base}: {detail}"
            logger.warning("Connection error for %s %s: %s", method, path, type(exc).__name__)
            raise BackendConnectionError(msg) from exc

        if resp.status_code in (401, 403):
            payload = self._safe_json(resp)
            detail = extract_error_detail(payload, "Invalid or missing ShadowCast API token.")
            detail = redact_secrets(detail, self._config.api_token)
            raise AuthenticationError(
                f"Authentication failed ({resp.status_code}): {detail}",
                status_code=resp.status_code,
            )

        if resp.status_code >= 400:
            payload = self._safe_json(resp)
            fallback = f"HTTP {resp.status_code}"
            detail = extract_error_detail(payload if payload is not None else resp.text, fallback)
            detail = redact_secrets(detail, self._config.api_token)
            raise APIError(f"{detail}", status_code=resp.status_code)

        if resp.status_code == 204 or not resp.content:
            return {}

        try:
            return resp.json()
        except ValueError as exc:
            raise ResponseParseError(
                f"Backend returned invalid JSON for {method} {path}."
            ) from exc

    @staticmethod
    def _safe_json(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return None

    @staticmethod
    def _encode_segment(value: str) -> str:
        return quote(value, safe="")

    # ------------------------------------------------------------------
    # Public & Diagnostic Endpoints
    # ------------------------------------------------------------------

    def healthz(self) -> dict[str, Any]:
        """GET /healthz (public)."""
        data = self._request("GET", "/healthz", auth_required=False, timeout=5.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected /healthz response shape.")
        return data

    def verify_auth(self) -> dict[str, Any]:
        """GET /api/v1/auth/verify."""
        data = self._request("GET", "/api/v1/auth/verify", timeout=6.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected /api/v1/auth/verify response shape.")
        return data

    def list_cluster_services(self) -> list[dict[str, Any]]:
        """GET /api/v1/cluster/services."""
        data = self._request("GET", "/api/v1/cluster/services", timeout=8.0)
        if not isinstance(data, list):
            raise ResponseParseError("Expected a list of cluster services.")
        return [item for item in data if isinstance(item, dict)]

    # ------------------------------------------------------------------
    # Pre-Flight Validation
    # ------------------------------------------------------------------

    def preflight(self, primary_url: str, shadow_url: str) -> dict[str, Any]:
        """POST /api/v1/validation/preflight."""
        data = self._request(
            "POST",
            "/api/v1/validation/preflight",
            json_body={
                "primary_url": primary_url.strip(),
                "shadow_url": shadow_url.strip(),
            },
            timeout=15.0,
        )
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected pre-flight response shape.")
        return data

    # ------------------------------------------------------------------
    # Session Lifecycle
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[dict[str, Any]]:
        """GET /api/v1/sessions."""
        data = self._request("GET", "/api/v1/sessions", timeout=10.0)
        if not isinstance(data, list):
            raise ResponseParseError("Expected a list of sessions.")
        return [item for item in data if isinstance(item, dict)]

    def get_session(self, session_id: str) -> dict[str, Any]:
        """GET /api/v1/sessions/{session_id}."""
        seg = self._encode_segment(session_id)
        data = self._request("GET", f"/api/v1/sessions/{seg}", timeout=10.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected session response shape.")
        return data

    def create_session(
        self,
        *,
        name: str,
        primary_url: str,
        shadow_url: str,
        mirror_percentage: int = 25,
        workspace: Optional[str] = None,
        inject_shadow_header: bool = True,
        strip_auth_headers: bool = True,
        circuit_breaker_threshold: float = 0.20,
    ) -> dict[str, Any]:
        """POST /api/v1/sessions."""
        ws = (workspace or self._config.default_workspace or "default").strip()
        payload = {
            "workspace": ws,
            "name": name.strip(),
            "primary_url": primary_url.strip(),
            "shadow_url": shadow_url.strip(),
            "mirror_percentage": int(mirror_percentage),
            "inject_shadow_header": bool(inject_shadow_header),
            "strip_auth_headers": bool(strip_auth_headers),
            "circuit_breaker_threshold": float(circuit_breaker_threshold),
        }
        data = self._request("POST", "/api/v1/sessions", json_body=payload, timeout=15.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected create session response shape.")
        return data

    def apply_session(self, session_id: str) -> dict[str, Any]:
        """POST /api/v1/sessions/{session_id}/apply."""
        seg = self._encode_segment(session_id)
        data = self._request("POST", f"/api/v1/sessions/{seg}/apply", timeout=15.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected apply session response shape.")
        return data

    def pause_session(self, session_id: str) -> dict[str, Any]:
        """POST /api/v1/sessions/{session_id}/pause."""
        seg = self._encode_segment(session_id)
        data = self._request("POST", f"/api/v1/sessions/{seg}/pause", timeout=15.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected pause session response shape.")
        return data

    def reset_circuit_breaker(self, session_id: str) -> dict[str, Any]:
        """POST /api/v1/sessions/{session_id}/circuit-breaker/reset."""
        seg = self._encode_segment(session_id)
        data = self._request("POST", f"/api/v1/sessions/{seg}/circuit-breaker/reset", timeout=15.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected circuit-breaker reset response shape.")
        return data

    def set_percent(self, session_id: str, mirror_percentage: int) -> dict[str, Any]:
        """PATCH /api/v1/sessions/{session_id}/percentage."""
        seg = self._encode_segment(session_id)
        pct = max(0, min(100, int(mirror_percentage)))
        data = self._request(
            "PATCH",
            f"/api/v1/sessions/{seg}/percentage",
            json_body={"mirror_percentage": pct},
            timeout=15.0,
        )
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected update percentage response shape.")
        return data

    def delete_session(self, session_id: str) -> dict[str, Any]:
        """DELETE /api/v1/sessions/{session_id}."""
        seg = self._encode_segment(session_id)
        data = self._request("DELETE", f"/api/v1/sessions/{seg}", timeout=15.0)
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected delete session response shape.")
        return data

    # ------------------------------------------------------------------
    # Telemetry & Anomalies
    # ------------------------------------------------------------------

    def get_metrics(self, session_id: str, window_seconds: int = 300) -> dict[str, Any]:
        """GET /api/v1/sessions/{session_id}/metrics?window=<seconds>."""
        seg = self._encode_segment(session_id)
        data = self._request(
            "GET",
            f"/api/v1/sessions/{seg}/metrics",
            params={"window": int(window_seconds)},
            timeout=10.0,
        )
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected metrics response shape.")
        return data

    def get_timeseries(self, session_id: str, minutes: int = 15) -> dict[str, Any]:
        """GET /api/v1/sessions/{session_id}/timeseries?minutes=<minutes>."""
        seg = self._encode_segment(session_id)
        data = self._request(
            "GET",
            f"/api/v1/sessions/{seg}/timeseries",
            params={"minutes": int(minutes)},
            timeout=10.0,
        )
        if not isinstance(data, dict):
            raise ResponseParseError("Unexpected timeseries response shape.")
        return data

    def list_anomalies(self, session_id: Optional[str] = None) -> list[dict[str, Any]]:
        """GET /api/v1/anomalies[?session_id=<id>]."""
        params = {"session_id": session_id} if session_id else None
        data = self._request("GET", "/api/v1/anomalies", params=params, timeout=10.0)
        if not isinstance(data, list):
            raise ResponseParseError("Expected a list of anomalies.")
        return [item for item in data if isinstance(item, dict)]
