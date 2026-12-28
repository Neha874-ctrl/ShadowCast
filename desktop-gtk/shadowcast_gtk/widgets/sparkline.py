"""Modern Cairo timeseries area/line chart for live Primary vs Shadow RPS."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import cairo
from gi.repository import Gtk


class RpsChartWidget(Gtk.DrawingArea):
    """Draws real backend Prometheus RPS timeseries without any mock data."""

    def __init__(self, height: int = 190) -> None:
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self.add_css_class("shadowcast-sparkline-box")
        self._primary: list[tuple[float, float]] = []
        self._shadow: list[tuple[float, float]] = []
        self._empty_message = "No Prometheus samples in this window yet."
        self._empty_hint = "Send traffic through Envoy or wait for the next 5s scrape interval."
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

    @staticmethod
    def _format_tick_time(ts: float) -> str:
        try:
            return datetime.fromtimestamp(ts).strftime("%H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return ""

    def _on_draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        pad_left = 52.0
        pad_right = 20.0
        pad_top = 20.0
        pad_bottom = 28.0
        plot_w = max(1.0, width - pad_left - pad_right)
        plot_h = max(1.0, height - pad_top - pad_bottom)

        # Inset dark background (#0E131A)
        cr.set_source_rgba(0.055, 0.075, 0.102, 1.0)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        all_pts = self._primary + self._shadow
        if not all_pts:
            # Subtle dashed background grid so empty state feels intentional
            cr.set_line_width(1.0)
            cr.set_dash([4.0, 5.0])
            for i in range(4):
                y = pad_top + plot_h * (i / 3.0)
                cr.set_source_rgba(0.149, 0.196, 0.267, 0.42)
                cr.move_to(pad_left, y)
                cr.line_to(pad_left + plot_w, y)
                cr.stroke()
            cr.set_dash([])

            # Centered headline + subtle hint
            cr.set_source_rgba(0.796, 0.835, 0.882, 0.90)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(12.5)
            ext = cr.text_extents(self._empty_message)
            cr.move_to((width - ext.width) / 2.0, (height / 2.0) - 4.0)
            cr.show_text(self._empty_message)

            cr.set_source_rgba(0.392, 0.455, 0.545, 0.95)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(11.0)
            hext = cr.text_extents(self._empty_hint)
            cr.move_to((width - hext.width) / 2.0, (height / 2.0) + 16.0)
            cr.show_text(self._empty_hint)
            return

        min_ts = min(p[0] for p in all_pts)
        max_ts = max(p[0] for p in all_pts)
        if max_ts <= min_ts:
            max_ts = min_ts + 1.0

        max_val = max(p[1] for p in all_pts)
        if max_val <= 0:
            max_val = 1.0
        else:
            max_val *= 1.18

        # Horizontal dashed grid lines + Y-axis labels
        cr.set_line_width(1.0)
        cr.select_font_face("Monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(10.0)
        steps = 4
        for i in range(steps + 1):
            frac = i / steps
            y = pad_top + plot_h * (1.0 - frac)
            if i == 0:
                cr.set_dash([])
                cr.set_source_rgba(0.149, 0.196, 0.267, 0.95)
            else:
                cr.set_dash([3.0, 4.0])
                cr.set_source_rgba(0.149, 0.196, 0.267, 0.55)
            cr.move_to(pad_left, y)
            cr.line_to(pad_left + plot_w, y)
            cr.stroke()

            cr.set_dash([])
            val_label = f"{max_val * frac:.2f}" if max_val < 10 else f"{max_val * frac:.1f}"
            cr.set_source_rgba(0.580, 0.639, 0.722, 0.90)
            ext = cr.text_extents(val_label)
            cr.move_to(pad_left - ext.width - 10.0, y + ext.height / 2.0 - 1.0)
            cr.show_text(val_label)

        # X-axis timestamps (start, mid, end)
        tick_count = 3 if plot_w >= 260 else 2
        for i in range(tick_count):
            frac = i / (tick_count - 1) if tick_count > 1 else 0.0
            ts = min_ts + (max_ts - min_ts) * frac
            lbl = self._format_tick_time(ts)
            if not lbl:
                continue
            x = pad_left + plot_w * frac
            ext = cr.text_extents(lbl)
            draw_x = max(pad_left, min(pad_left + plot_w - ext.width, x - ext.width / 2.0))
            cr.set_source_rgba(0.392, 0.455, 0.545, 0.95)
            cr.move_to(draw_x, height - 9.0)
            cr.show_text(lbl)

        def _xy(ts: float, val: float) -> tuple[float, float]:
            x = pad_left + ((ts - min_ts) / (max_ts - min_ts)) * plot_w
            y = pad_top + plot_h * (1.0 - val / max_val)
            return x, y

        def _draw_series(
            points: list[tuple[float, float]],
            rgb: tuple[float, float, float],
            *,
            line_width: float,
            dash: list[float],
            area_alpha: float | None,
            line_cap: int = cairo.LINE_CAP_ROUND,
            hollow_marker: bool = False,
        ) -> None:
            if not points:
                return
            r, g, b = rgb
            coords = [_xy(ts, val) for ts, val in points]

            cr.save()
            try:
                if len(coords) == 1:
                    x, y = coords[0]
                    if hollow_marker:
                        cr.set_source_rgba(r, g, b, 1.0)
                        cr.set_line_width(2.0)
                        cr.set_dash([])
                        cr.arc(x, y, 5.5, 0, 6.28318)
                        cr.stroke()
                    else:
                        cr.set_source_rgba(r, g, b, 0.22)
                        cr.arc(x, y, 7.0, 0, 6.28318)
                        cr.fill()
                        cr.set_source_rgba(r, g, b, 1.0)
                        cr.arc(x, y, 3.5, 0, 6.28318)
                        cr.fill()
                    return

                # Optional subtle area gradient fill (Primary only)
                if area_alpha is not None and area_alpha > 0.0:
                    base_y = pad_top + plot_h
                    grad = cairo.LinearGradient(0, pad_top, 0, base_y)
                    grad.add_color_stop_rgba(0.0, r, g, b, area_alpha)
                    grad.add_color_stop_rgba(1.0, r, g, b, 0.01)
                    cr.move_to(coords[0][0], base_y)
                    for x, y in coords:
                        cr.line_to(x, y)
                    cr.line_to(coords[-1][0], base_y)
                    cr.close_path()
                    cr.set_source(grad)
                    cr.fill()

                # Crisp line stroke
                cr.set_source_rgba(r, g, b, 1.0)
                cr.set_line_width(line_width)
                cr.set_dash(dash)
                cr.set_line_join(cairo.LINE_JOIN_ROUND)
                cr.set_line_cap(line_cap)
                for idx, (x, y) in enumerate(coords):
                    if idx == 0:
                        cr.move_to(x, y)
                    else:
                        cr.line_to(x, y)
                cr.stroke()

                # Terminal point marker (always reset dash before drawing marker)
                cr.set_dash([])
                lx, ly = coords[-1]
                if hollow_marker:
                    cr.set_source_rgba(r, g, b, 1.0)
                    cr.set_line_width(2.0)
                    cr.arc(lx, ly, 4.8, 0, 6.28318)
                    cr.stroke()
                else:
                    cr.set_source_rgba(0.055, 0.075, 0.102, 1.0)
                    cr.arc(lx, ly, 4.5, 0, 6.28318)
                    cr.fill()
                    cr.set_source_rgba(r, g, b, 1.0)
                    cr.arc(lx, ly, 3.0, 0, 6.28318)
                    cr.fill()
            finally:
                cr.restore()

        same_end = False
        if self._primary and self._shadow:
            px, py = _xy(*self._primary[-1])
            sx, sy = _xy(*self._shadow[-1])
            same_end = abs(px - sx) < 1.5 and abs(py - sy) < 1.5

        # Draw Primary first: solid #3B82F6, 2.5px, subtle 15% blue fill
        _draw_series(
            self._primary,
            (0.231, 0.510, 0.965),
            line_width=2.5,
            dash=[],
            area_alpha=0.15,
            line_cap=cairo.LINE_CAP_ROUND,
        )
        # Draw Shadow second: dashed [6, 4] #A855F7, 2.0px, no fill so Primary stays visible
        _draw_series(
            self._shadow,
            (0.659, 0.333, 0.969),
            line_width=2.0,
            dash=[6.0, 4.0],
            area_alpha=None,
            line_cap=cairo.LINE_CAP_BUTT,
            hollow_marker=same_end,
        )
