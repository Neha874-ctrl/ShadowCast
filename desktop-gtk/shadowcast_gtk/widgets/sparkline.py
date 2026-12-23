"""Minimal Cairo timeseries line chart for live Primary vs Shadow RPS."""

from __future__ import annotations

from typing import Any

from gi.repository import Gtk


class RpsChartWidget(Gtk.DrawingArea):
    """Draws real backend Prometheus RPS timeseries without any mock data."""

    def __init__(self, height: int = 160) -> None:
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self.add_css_class("shadowcast-sparkline-box")
        self._primary: list[tuple[float, float]] = []
        self._shadow: list[tuple[float, float]] = []
        self._empty_message = "No timeseries data returned by Prometheus for this window."
        self.set_draw_func(self._on_draw)

    def set_series(
        self,
        primary_points: list[dict[str, Any]] | None,
        shadow_points: list[dict[str, Any]] | None,
        empty_message: str | None = None,
    ) -> None:
        self._primary = self._parse_points(primary_points)
        self._shadow = self._parse_points(shadow_points)
        if empty_message is not None:
            self._empty_message = empty_message
        self.queue_draw()

    @staticmethod
    def _parse_points(points: list[dict[str, Any]] | None) -> list[tuple[float, float]]:
        if not points:
            return []
        parsed: list[tuple[float, float]] = []
        for pt in points:
            try:
                ts = float(pt["ts"])
                val = float(pt["value"])
                if val == val:  # filter NaN
                    parsed.append((ts, val))
            except (KeyError, TypeError, ValueError):
                continue
        parsed.sort(key=lambda item: item[0])
        return parsed

    def _on_draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        pad_left = 48.0
        pad_right = 16.0
        pad_top = 18.0
        pad_bottom = 24.0
        plot_w = max(1.0, width - pad_left - pad_right)
        plot_h = max(1.0, height - pad_top - pad_bottom)

        # Subtle background fill
        cr.set_source_rgba(0.078, 0.090, 0.110, 1.0)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        all_pts = self._primary + self._shadow
        if not all_pts:
            cr.set_source_rgba(0.55, 0.58, 0.64, 1.0)
            cr.select_font_face("Sans", 0, 0)
            cr.set_font_size(12.0)
            ext = cr.text_extents(self._empty_message)
            cr.move_to((width - ext.width) / 2.0, (height + ext.height) / 2.0)
            cr.show_text(self._empty_message)
            return

        min_ts = min(p[0] for p in all_pts)
        max_ts = max(p[0] for p in all_pts)
        if max_ts <= min_ts:
            max_ts = min_ts + 1.0

        max_val = max(p[1] for p in all_pts)
        if max_val <= 0:
            max_val = 1.0
        else:
            max_val *= 1.15

        # Grid lines + Y-axis labels
        cr.set_line_width(1.0)
        cr.select_font_face("Monospace", 0, 0)
        cr.set_font_size(10.0)
        steps = 3
        for i in range(steps + 1):
            frac = i / steps
            y = pad_top + plot_h * (1.0 - frac)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.06)
            cr.move_to(pad_left, y)
            cr.line_to(pad_left + plot_w, y)
            cr.stroke()

            val_label = f"{max_val * frac:.2f}" if max_val < 10 else f"{max_val * frac:.1f}"
            cr.set_source_rgba(0.54, 0.58, 0.65, 1.0)
            ext = cr.text_extents(val_label)
            cr.move_to(pad_left - ext.width - 8.0, y + ext.height / 2.0 - 1.0)
            cr.show_text(val_label)

        def _draw_line(points: list[tuple[float, float]], rgba: tuple[float, float, float, float]) -> None:
            if not points:
                return
            cr.set_source_rgba(*rgba)
            cr.set_line_width(2.0)
            if len(points) == 1:
                x = pad_left + ((points[0][0] - min_ts) / (max_ts - min_ts)) * plot_w
                y = pad_top + plot_h * (1.0 - points[0][1] / max_val)
                cr.arc(x, y, 3.0, 0, 6.28318)
                cr.fill()
                return
            for idx, (ts, val) in enumerate(points):
                x = pad_left + ((ts - min_ts) / (max_ts - min_ts)) * plot_w
                y = pad_top + plot_h * (1.0 - val / max_val)
                if idx == 0:
                    cr.move_to(x, y)
                else:
                    cr.line_to(x, y)
            cr.stroke()

        _draw_line(self._primary, (0.494, 0.698, 0.941, 0.95))  # Primary blue
        _draw_line(self._shadow, (0.706, 0.655, 0.961, 0.95))   # Shadow violet
