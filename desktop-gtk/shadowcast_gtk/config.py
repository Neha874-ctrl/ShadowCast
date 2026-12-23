"""Shared configuration loader compatible with the ShadowCast CLI.

Reads `~/.config/shadowcast/config.toml` (or `$SHADOWCAST_CONFIG_DIR/config.toml`)
without duplicating or modifying CLI configuration logic.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


DEFAULT_SERVER_URL = "http://localhost:8000"
DEFAULT_WORKSPACE = "default"


def get_config_dir() -> Path:
    """Return the active ShadowCast config directory."""
    env_dir = os.getenv("SHADOWCAST_CONFIG_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "shadowcast"


def get_config_file() -> Path:
    """Return the path to the shared TOML config file."""
    return get_config_dir() / "config.toml"


@dataclass(frozen=True)
class ShadowCastConfig:
    """Loaded ShadowCast client configuration (token redacted in repr)."""

    server_url: str = DEFAULT_SERVER_URL
    api_token: str = field(default="", repr=False)
    default_workspace: str = DEFAULT_WORKSPACE
    config_path: Path = field(default_factory=get_config_file)
    exists: bool = False
    error: Optional[str] = None

    @property
    def has_token(self) -> bool:
        return bool(self.api_token.strip())

    @property
    def normalized_server_url(self) -> str:
        return self.server_url.strip().rstrip("/")

    @property
    def masked_token(self) -> str:
        token = self.api_token.strip()
        if not token:
            return "(not set)"
        if len(token) <= 6:
            return "•" * len(token)
        return f"{'•' * 8}{token[-4:]}"


def load_config(config_file: Optional[Path] = None) -> ShadowCastConfig:
    """Load the shared CLI TOML configuration safely.

    Never raises on missing or malformed config files; instead populates
    ``exists`` and ``error`` so the desktop UI can present clear guidance.
    """
    path = config_file if config_file is not None else get_config_file()
    if not path.exists():
        return ShadowCastConfig(
            config_path=path,
            exists=False,
            error=(
                f"Configuration file not found at {path}. "
                "Run: shadowcast login --server <URL> --token <TOKEN>"
            ),
        )

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except OSError as exc:
        return ShadowCastConfig(
            config_path=path,
            exists=True,
            error=f"Could not read configuration file {path}: {exc}",
        )
    except Exception as exc:
        return ShadowCastConfig(
            config_path=path,
            exists=True,
            error=f"Malformed TOML in {path}: {exc}",
        )

    if not isinstance(data, dict):
        return ShadowCastConfig(
            config_path=path,
            exists=True,
            error=f"Invalid configuration format in {path}: expected TOML table.",
        )

    server_url = str(data.get("server_url") or DEFAULT_SERVER_URL).strip().rstrip("/")
    api_token = str(data.get("api_token") or "").strip()
    default_workspace = str(data.get("default_workspace") or DEFAULT_WORKSPACE).strip() or DEFAULT_WORKSPACE

    error: Optional[str] = None
    if not server_url:
        error = f"Missing 'server_url' in {path}."
    elif not api_token:
        error = (
            f"Missing 'api_token' in {path}. "
            "Run: shadowcast login --server <URL> --token <TOKEN>"
        )

    return ShadowCastConfig(
        server_url=server_url,
        api_token=api_token,
        default_workspace=default_workspace,
        config_path=path,
        exists=True,
        error=error,
    )
