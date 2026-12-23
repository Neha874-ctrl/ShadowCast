"""Semantic status badge widget matching the matte dark theme."""

from __future__ import annotations

from gi.repository import Gtk


_BADGE_CLASSES = (
    "shadowcast-badge-active",
    "shadowcast-badge-paused",
    "shadowcast-badge-initialized",
    "shadowcast-badge-error",
    "shadowcast-badge-neutral",
)


def classify_status(status: str) -> str:
    upper = (status or "").upper()
    if upper in {"ACTIVE", "OPERATIONAL", "NORMAL", "CONNECTED", "REACHABLE", "PASS", "OK"}:
        return "shadowcast-badge-active"
    if upper in {"PAUSED", "WARNING", "WARN", "CHECKING", "SYNCING", "PENDING"}:
        return "shadowcast-badge-paused"
    if upper in {"INITIALIZED", "INFO", "READY"}:
        return "shadowcast-badge-initialized"
    if any(tok in upper for tok in ("TRIPPED", "ERROR", "FAIL", "DISCONNECTED", "UNREACHABLE", "AUTH")):
        return "shadowcast-badge-error"
    return "shadowcast-badge-neutral"


class StatusBadge(Gtk.Label):
    """Compact pill badge showing a semantic state."""

    def __init__(self, text: str = "UNKNOWN", *, css_variant: str | None = None) -> None:
        super().__init__(label=text)
        self.add_css_class("shadowcast-badge")
        self.set_valign(Gtk.Align.CENTER)
        self.set_halign(Gtk.Align.CENTER)
        self.set_use_markup(False)
        self.set_status(text, css_variant=css_variant)

    def set_status(self, text: str, *, css_variant: str | None = None) -> None:
        self.set_text(text)
        for cls in _BADGE_CLASSES:
            self.remove_css_class(cls)
        variant = css_variant if css_variant else classify_status(text)
        self.add_css_class(variant)
