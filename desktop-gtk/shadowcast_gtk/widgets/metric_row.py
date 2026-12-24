"""KPI cards and Primary vs Shadow comparison row widgets."""

from __future__ import annotations

from gi.repository import Gtk, Pango


class KpiCard(Gtk.Box):
    """Compact metric card with semantic top accent, label, tabular value, and caption."""

    def __init__(
        self,
        title: str,
        initial_value: str = "—",
        caption: str = "",
        value_css_class: str = "",
        accent_css_class: str = "",
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.add_css_class("shadowcast-metric-card")
        if accent_css_class:
            self.add_css_class(accent_css_class)
        self.set_hexpand(True)

        self._title_label = Gtk.Label(label=title.upper(), xalign=0)
        self._title_label.add_css_class("shadowcast-kpi-label")
        self._title_label.set_ellipsize(Pango.EllipsizeMode.END)

        self._value_label = Gtk.Label(label=initial_value, xalign=0)
        self._value_label.add_css_class("shadowcast-kpi-value")
        if value_css_class:
            self._value_label.add_css_class(value_css_class)
        self._value_label.set_selectable(True)
        self._value_label.set_ellipsize(Pango.EllipsizeMode.END)

        self._caption_label = Gtk.Label(label=caption, xalign=0)
        self._caption_label.add_css_class("shadowcast-label-dim")
        self._caption_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._caption_label.set_visible(bool(caption))

        self.append(self._title_label)
        self.append(self._value_label)
        self.append(self._caption_label)

    def set_accent(self, accent_css_class: str) -> None:
        for cls in (
            "shadowcast-accent-primary",
            "shadowcast-accent-shadow",
            "shadowcast-accent-success",
            "shadowcast-accent-warning",
            "shadowcast-accent-danger",
        ):
            self.remove_css_class(cls)
        if accent_css_class:
            self.add_css_class(accent_css_class)

    def set_value(self, value: str, caption: str | None = None, css_class: str | None = None) -> None:
        self._value_label.set_text(value)
        if caption is not None:
            self._caption_label.set_text(caption)
            self._caption_label.set_visible(bool(caption))
        if css_class is not None:
            for cls in (
                "shadowcast-kpi-primary",
                "shadowcast-kpi-shadow",
                "shadowcast-kpi-ok",
                "shadowcast-kpi-warn",
                "shadowcast-kpi-error",
            ):
                self._value_label.remove_css_class(cls)
            if css_class:
                self._value_label.add_css_class(css_class)


class ComparisonRow(Gtk.Box):
    """Four-column row displaying Metric | Primary | Shadow | Delta."""

    def __init__(self, label: str, description: str = "") -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("shadowcast-compare-row")
        self.set_hexpand(True)

        meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        meta.set_hexpand(True)
        meta.set_size_request(180, -1)

        title = Gtk.Label(label=label, xalign=0)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        meta.append(title)

        if description:
            desc = Gtk.Label(label=description, xalign=0)
            desc.add_css_class("shadowcast-label-dim")
            desc.set_ellipsize(Pango.EllipsizeMode.END)
            meta.append(desc)

        self._primary_lbl = Gtk.Label(label="—", xalign=1)
        self._primary_lbl.add_css_class("shadowcast-mono")
        self._primary_lbl.add_css_class("shadowcast-kpi-primary")
        self._primary_lbl.set_size_request(124, -1)
        self._primary_lbl.set_selectable(True)

        self._shadow_lbl = Gtk.Label(label="—", xalign=1)
        self._shadow_lbl.add_css_class("shadowcast-mono")
        self._shadow_lbl.add_css_class("shadowcast-kpi-shadow")
        self._shadow_lbl.set_size_request(124, -1)
        self._shadow_lbl.set_selectable(True)

        self._delta_lbl = Gtk.Label(label="—", xalign=1)
        self._delta_lbl.add_css_class("shadowcast-mono")
        self._delta_lbl.set_size_request(128, -1)

        self.append(meta)
        self.append(self._primary_lbl)
        self.append(self._shadow_lbl)
        self.append(self._delta_lbl)

    def update(self, primary: str, shadow: str, delta: str, delta_class: str = "") -> None:
        self._primary_lbl.set_text(primary)
        self._shadow_lbl.set_text(shadow)
        self._delta_lbl.set_text(delta)
        for cls in (
            "shadowcast-kpi-ok",
            "shadowcast-kpi-warn",
            "shadowcast-kpi-error",
            "shadowcast-label-muted",
        ):
            self._delta_lbl.remove_css_class(cls)
        self._delta_lbl.add_css_class(delta_class or "shadowcast-label-muted")
