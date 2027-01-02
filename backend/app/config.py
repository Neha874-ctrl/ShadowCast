import logging
import os
from pathlib import Path

logger = logging.getLogger("shadowcast.config")

INSECURE_PLACEHOLDER_TOKEN = "sc-dev-token-change-in-prod"  # noqa: S105 - explicit denylist constant

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("SHADOWCAST_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "sessions.json"

# Environment mode: production fails closed when API tokens are missing or insecure.
SHADOWCAST_ENV = os.getenv("SHADOWCAST_ENV", "production").strip().lower()
DEV_MODE = os.getenv("SHADOWCAST_DEV_MODE", "0").strip() in {"1", "true", "yes"} or SHADOWCAST_ENV in {"dev", "development", "local"}


def load_api_tokens() -> list[str]:
    """Load active API tokens supporting zero-downtime rotation.

    Sources (deduplicated, preserving order):
      - SHADOWCAST_API_TOKEN (primary active token)
      - SHADOWCAST_API_TOKEN_NEXT (optional rotation token)
      - SHADOWCAST_API_TOKENS (optional comma-separated list)
    """
    candidates: list[str] = []
    for raw in (
        os.getenv("SHADOWCAST_API_TOKEN", ""),
        os.getenv("SHADOWCAST_API_TOKEN_NEXT", ""),
    ):
        tok = raw.strip()
        if tok:
            candidates.append(tok)

    multi = os.getenv("SHADOWCAST_API_TOKENS", "")
    for part in multi.split(","):
        tok = part.strip()
        if tok:
            candidates.append(tok)

    seen: set[str] = set()
    unique: list[str] = []
    for tok in candidates:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    return unique


def validate_security_config() -> list[str]:
    """Validate authentication configuration at startup.

    Production deployments fail closed when no secure token is supplied.
    """
    tokens = load_api_tokens()
    if DEV_MODE:
        if not tokens:
            logger.warning(
                "SHADOWCAST_DEV_MODE is enabled with no SHADOWCAST_API_TOKEN set; "
                "using an insecure dev-only placeholder token"
            )
            return [INSECURE_PLACEHOLDER_TOKEN]
        return tokens

    if not tokens:
        raise RuntimeError(
            "Refusing to start in production mode without SHADOWCAST_API_TOKEN "
            "(or SHADOWCAST_API_TOKENS). Set SHADOWCAST_DEV_MODE=1 for local dev only."
        )
    for tok in tokens:
        if tok == INSECURE_PLACEHOLDER_TOKEN:
            raise RuntimeError(
                "Refusing to start in production mode with the legacy default placeholder token. "
                "Generate a strong random token (e.g. `openssl rand -hex 32`)."
            )
        if len(tok) < 16:
            raise RuntimeError(
                "Refusing to start in production mode with a weak API token (< 16 characters)."
            )
    return tokens


# Explicit persistent revocation/rotation storage for TokenManager.
# In production, startup fails closed if TOKEN_PERSISTENCE_REQUIRED is true and
# TOKEN_STATE_FILE is missing, unwritable, or corrupted.
TOKEN_STATE_FILE = os.getenv("TOKEN_STATE_FILE", str(DATA_DIR / "token_state.json")).strip()
TOKEN_PERSISTENCE_REQUIRED = os.getenv(
    "TOKEN_PERSISTENCE_REQUIRED",
    "0" if DEV_MODE else "1",
).strip().lower() in {"1", "true", "yes"}

# Comma-separated explicit CORS origin allowlist (no wildcard default).
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "SHADOWCAST_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000",
    ).split(",")
    if origin.strip()
]

# Explicit private CIDR allowlist for SSRF validation (empty by default).
ALLOW_PRIVATE_CIDRS = [
    cidr.strip()
    for cidr in os.getenv("SHADOWCAST_ALLOW_PRIVATE_CIDRS", "").split(",")
    if cidr.strip()
]

# Strict TLS verification for preflight HTTP checks by default.
PREFLIGHT_VERIFY_TLS = os.getenv("SHADOWCAST_PREFLIGHT_VERIFY_TLS", "true").strip().lower() not in {"0", "false", "no"}

# Optional audit log file path (stdout structured JSON logging is always active).
AUDIT_LOG_FILE = os.getenv("SHADOWCAST_AUDIT_LOG_FILE", "").strip()

# Cluster & Telemetry Endpoints
K8S_NAMESPACE = os.getenv("SHADOWCAST_NAMESPACE", "default")
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
GRAFANA_URL = os.getenv("GRAFANA_URL", "http://localhost:3000").rstrip("/")
GRAFANA_DASHBOARD_UID = os.getenv("GRAFANA_DASHBOARD_UID", "shadowcast-live")
GRAFANA_ORG_ID = os.getenv("GRAFANA_ORG_ID", "1")
ENVOY_METRICS_TARGET = os.getenv("ENVOY_METRICS_TARGET", "envoy-service.default.svc.cluster.local:9901")
ENVOY_METRICS_PATH = os.getenv("ENVOY_METRICS_PATH", "/stats/prometheus")
ENVOY_SHADOW_CLUSTER = os.getenv("ENVOY_SHADOW_CLUSTER", "diferencia-service")
DIFERENCIA_METRICS_TARGET = os.getenv("DIFERENCIA_METRICS_TARGET", "diferencia.default.svc.cluster.local:8060")
DIFERENCIA_METRICS_PATH = os.getenv("DIFERENCIA_METRICS_PATH", "/metrics")
