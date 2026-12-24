"""PAGE 3: Live Telemetry (Primary vs Shadow differential comparison)."""

from __future__ import annotations

from typing import Any, Callable

from gi.repository import Adw, Gtk

from ..api_client import ShadowCastClient
from ..utils.async_tasks import AsyncTaskRunner
from ..utils.formatting import format_float, format_signed_delta, format_time_short, format_timestamp
from ..widgets.metric_row import ComparisonRow, KpiCard
from ..widgets.sparkline import RpsChartWidget
from ..widgets.status_badge import StatusBadge

_WINDOWS: list[tuple[str, int, int]] = [
    ("Last 1 min", 60, 5),
    ("Last 5 mins", 300, 5),
    ("Last 15 mins", 900, 15),
    ("Last 1 hour", 3600, 60),
]


class TelemetryPage(Gtk.Box):
    """Displays live Primary vs Shadow metrics, timeseries chart, and anomaly feed."""

    def __init__(
        self,
        *,
        client: ShadowCastClient,
        runner: AsyncTaskRunner,
        on_open_url: Callable[[str], None],
        on_toast: Callable[[str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._client = client
        self._runner = runner
        self._on_open_url = on_open_url
        self._on_toast = on_toast

        self._sessions: list[dict[str, Any]] = []
        self._session_ids: list[str] = []
        self._selected_id: str | None = None
        self._window_idx = 1  # Default 5m (300s)
        self._updating_dropdown = False

        self._build_ui()

    def _build_ui(self) -> None:
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1120)
        clamp.set_tightening_threshold(760)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(28)
        clamp.set_margin_start(20)
        clamp.set_margin_end(20)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Header & controls
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_box.set_hexpand(True)
        title = Gtk.Label(label="Live Telemetry", xalign=0)
        title.add_css_class("shadowcast-page-title")
        subtitle = Gtk.Label(
            label="Real-time Primary vs Shadow differential metrics sourced from Prometheus & Diferencia",
            xalign=0,
        )
        subtitle.add_css_class("shadowcast-page-subtitle")
        subtitle.set_wrap(True)
        title_box.append(title)
        title_box.append(subtitle)
        header.append(title_box)

        self._last_updated_lbl = Gtk.Label(label="Not refreshed yet")
        self._last_updated_lbl.add_css_class("shadowcast-label-dim")
        self._last_updated_lbl.add_css_class("shadowcast-mono")
        self._last_updated_lbl.set_valign(Gtk.Align.CENTER)
        header.append(self._last_updated_lbl)

        self._spinner = Gtk.Spinner()
        self._spinner.set_visible(False)
        self._spinner.set_valign(Gtk.Align.CENTER)
        header.append(self._spinner)

        self._refresh_btn = Gtk.Button(label="Refresh")
        self._refresh_btn.set_valign(Gtk.Align.CENTER)
        self._refresh_btn.connect("clicked", lambda _b: self.refresh_now())
        header.append(self._refresh_btn)

        self._grafana_btn = Gtk.Button(label="Open Grafana ↗")
        self._grafana_btn.set_valign(Gtk.Align.CENTER)
        self._grafana_btn.set_sensitive(False)
        self._grafana_btn.connect("clicked", lambda _b: self._open_selected_grafana())
        header.append(self._grafana_btn)

        root.append(header)

        # Session & window selector strip
        selector_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        selector_bar.add_css_class("shadowcast-inset-panel")
        sel_lbl = Gtk.Label(label="SESSION")
        sel_lbl.add_css_class("shadowcast-section-eyebrow")
        self._session_dropdown = Gtk.DropDown.new_from_strings([])
        self._session_dropdown.set_hexpand(True)
        self._session_dropdown.connect("notify::selected", self._on_session_selected)

        win_lbl = Gtk.Label(label="WINDOW")
        win_lbl.add_css_class("shadowcast-section-eyebrow")
        win_lbl.set_margin_start(6)
        self._window_dropdown = Gtk.DropDown.new_from_strings([w[0] for w in _WINDOWS])
        self._window_dropdown.set_selected(self._window_idx)
        self._window_dropdown.connect("notify::selected", self._on_window_selected)

        selector_bar.append(sel_lbl)
        selector_bar.append(self._session_dropdown)
        selector_bar.append(win_lbl)
        selector_bar.append(self._window_dropdown)
        root.append(selector_bar)

        # Error callout
        self._error_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._error_box.add_css_class("shadowcast-callout-error")
        self._error_box.set_visible(False)
        self._error_lbl = Gtk.Label(xalign=0, wrap=True)
        self._error_lbl.set_hexpand(True)
        self._error_box.append(self._error_lbl)
        root.append(self._error_box)

        # Content stack: empty / data
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        empty = Adw.StatusPage()
        empty.set_icon_name("utilities-system-monitor-symbolic")
        empty.set_title("No Session Selected")
        empty.set_description("Create or select a ShadowCast session to inspect live Primary vs Shadow telemetry.")
        self._stack.add_named(empty, "empty")

        data_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Circuit breaker alert banner (only visible when TRIPPED)
        self._cb_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._cb_banner.add_css_class("shadowcast-callout-error")
        self._cb_banner.set_visible(False)
        self._cb_banner_lbl = Gtk.Label(
            label="CIRCUIT BREAKER TRIPPED — Mirroring was halted automatically due to elevated Shadow 5xx errors.",
            xalign=0,
            wrap=True,
        )
        self._cb_banner.append(self._cb_banner_lbl)
        data_box.append(self._cb_banner)

        # Top KPI row
        kpi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        kpi_row.set_homogeneous(True)
        self._kpi_cb = KpiCard(
            "Circuit Breaker", "—", "5s watchdog status", accent_css_class="shadowcast-accent-success"
        )
        self._kpi_mirror = KpiCard(
            "Configured Mirror", "—", "Session status", accent_css_class="shadowcast-accent-shadow"
        )
        self._kpi_err = KpiCard(
            "Shadow 5xx Rate", "—", "Error ratio in window", accent_css_class="shadowcast-accent-primary"
        )
        self._kpi_mismatch = KpiCard(
            "Diferencia Mismatch", "—", "mismatches / sec", accent_css_class="shadowcast-accent-warning"
        )
        kpi_row.append(self._kpi_cb)
        kpi_row.append(self._kpi_mirror)
        kpi_row.append(self._kpi_err)
        kpi_row.append(self._kpi_mismatch)
        data_box.append(kpi_row)

        # Primary vs Shadow highlight cards (powered by real Prometheus values)
        side_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        side_row.set_homogeneous(True)
        self._card_primary = KpiCard(
            "Primary Baseline (RPS)",
            "—",
            "2xx: —  •  P95: —",
            value_css_class="shadowcast-kpi-primary",
            accent_css_class="shadowcast-accent-primary",
        )
        self._card_shadow = KpiCard(
            "Shadow Candidate (RPS)",
            "—",
            "2xx: —  •  P95: —",
            value_css_class="shadowcast-kpi-shadow",
            accent_css_class="shadowcast-accent-shadow",
        )
        side_row.append(self._card_primary)
        side_row.append(self._card_shadow)
        data_box.append(side_row)

        # Comparison matrix card
        cmp_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        cmp_card.add_css_class("shadowcast-card")
        cmp_card.set_margin_top(2)

        cmp_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        cmp_top.set_margin_bottom(12)
        cmp_title = Gtk.Label(label="Primary vs Shadow Comparison", xalign=0)
        cmp_title.add_css_class("shadowcast-section-title")
        cmp_title.set_hexpand(True)
        self._cb_badge = StatusBadge("NORMAL")
        cmp_top.append(cmp_title)
        cmp_top.append(self._cb_badge)
        cmp_card.append(cmp_top)

        tbl_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        tbl_hdr.add_css_class("shadowcast-compare-header")
        h_metric = Gtk.Label(label="METRIC", xalign=0)
        h_metric.set_hexpand(True)
        h_metric.set_size_request(180, -1)

        h_pri_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        h_pri_box.set_size_request(124, -1)
        h_pri_box.set_halign(Gtk.Align.END)
        h_pri_dot = Gtk.Box()
        h_pri_dot.add_css_class("shadowcast-dot")
        h_pri_dot.add_css_class("shadowcast-dot-primary")
        h_pri_dot.set_valign(Gtk.Align.CENTER)
        h_pri = Gtk.Label(label="PRIMARY", xalign=1)
        h_pri.add_css_class("shadowcast-kpi-primary")
        h_pri_box.append(h_pri_dot)
        h_pri_box.append(h_pri)

        h_shad_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        h_shad_box.set_size_request(124, -1)
        h_shad_box.set_halign(Gtk.Align.END)
        h_shad_dot = Gtk.Box()
        h_shad_dot.add_css_class("shadowcast-dot")
        h_shad_dot.add_css_class("shadowcast-dot-shadow")
        h_shad_dot.set_valign(Gtk.Align.CENTER)
        h_shad = Gtk.Label(label="SHADOW", xalign=1)
        h_shad.add_css_class("shadowcast-kpi-shadow")
        h_shad_box.append(h_shad_dot)
        h_shad_box.append(h_shad)

        h_delta = Gtk.Label(label="DELTA / HEALTH", xalign=1)
        h_delta.set_size_request(128, -1)
        tbl_hdr.append(h_metric)
        tbl_hdr.append(h_pri_box)
        tbl_hdr.append(h_shad_box)
        tbl_hdr.append(h_delta)
        cmp_card.append(tbl_hdr)

        self._rows: dict[str, ComparisonRow] = {
            "rps": ComparisonRow("Throughput (RPS)", "Upstream request rate per second"),
            "pass_rate": ComparisonRow("2xx Success Rate", "HTTP 2xx share of total upstream requests"),
            "p50": ComparisonRow("P50 Latency", "Median upstream response time"),
            "p95": ComparisonRow("P95 Latency", "95th-percentile tail latency"),
            "p99": ComparisonRow("P99 Latency", "99th-percentile extreme tail latency"),
            "apdex": ComparisonRow("Apdex Score", "Composite health (T=250ms, F=1000ms)"),
            "err5xx": ComparisonRow("Shadow 5xx Error Rate", "Server error ratio monitored by circuit breaker"),
            "mismatch": ComparisonRow("Diferencia Mismatch Rate", "Response mismatches per second"),
        }
        for row in self._rows.values():
            cmp_card.append(row)

        self._no_traffic_note = Gtk.Label(
            label=(
                "No upstream traffic samples returned by Prometheus for this window yet. "
                "Values of 0.00 reflect absent metrics rather than synthetic placeholders."
            ),
            xalign=0,
            wrap=True,
        )
        self._no_traffic_note.add_css_class("shadowcast-callout-info")
        self._no_traffic_note.set_margin_top(12)
        self._no_traffic_note.set_visible(False)
        cmp_card.append(self._no_traffic_note)

        data_box.append(cmp_card)

        # Timeseries chart card
        chart_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        chart_card.add_css_class("shadowcast-card")

        chart_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        chart_title = Gtk.Label(label="Throughput Timeseries (RPS)", xalign=0)
        chart_title.add_css_class("shadowcast-section-title")
        chart_title.set_hexpand(True)

        leg_pri_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        leg_pri_dot = Gtk.Box()
        leg_pri_dot.add_css_class("shadowcast-dot")
        leg_pri_dot.add_css_class("shadowcast-dot-primary")
        leg_pri_dot.set_valign(Gtk.Align.CENTER)
        leg_pri = Gtk.Label(label="Primary")
        leg_pri.add_css_class("shadowcast-kpi-primary")
        leg_pri.add_css_class("shadowcast-label-muted")
        leg_pri_box.append(leg_pri_dot)
        leg_pri_box.append(leg_pri)

        leg_shad_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        leg_shad_dot = Gtk.Box()
        leg_shad_dot.add_css_class("shadowcast-dot")
        leg_shad_dot.add_css_class("shadowcast-dot-shadow")
        leg_shad_dot.set_valign(Gtk.Align.CENTER)
        leg_shad = Gtk.Label(label="Shadow")
        leg_shad.add_css_class("shadowcast-kpi-shadow")
        leg_shad.add_css_class("shadowcast-label-muted")
        leg_shad_box.append(leg_shad_dot)
        leg_shad_box.append(leg_shad)

        chart_hdr.append(chart_title)
        chart_hdr.append(leg_pri_box)
        chart_hdr.append(leg_shad_box)
        chart_card.append(chart_hdr)

        self._chart = RpsChartWidget(height=195)
        chart_card.append(self._chart)
        data_box.append(chart_card)

        # Anomalies card
        anom_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        anom_card.add_css_class("shadowcast-card")
        anom_title = Gtk.Label(label="Session Anomalies & Circuit Breaker Events", xalign=0)
        anom_title.add_css_class("shadowcast-section-title")
        anom_card.append(anom_title)

        self._anomalies_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        anom_card.append(self._anomalies_box)
        data_box.append(anom_card)

        self._stack.add_named(data_box, "data")
        self._stack.set_visible_child_name("empty")
        root.append(self._stack)

        clamp.set_child(root)
        scroll.set_child(clamp)
        self.append(scroll)

    # ------------------------------------------------------------------
    # Session syncing & selection
    # ------------------------------------------------------------------

    def set_sessions(self, sessions: list[dict[str, Any]]) -> None:
        self._sessions = list(sessions)
        new_ids = [str(s.get("id", "")) for s in self._sessions]
        labels = [
            f"{s.get('name') or s.get('id')} ({s.get('status', 'UNKNOWN')})"
            for s in self._sessions
        ]

        # Preserve selection when possible
        prev_selected = self._selected_id
        self._updating_dropdown = True
        try:
            self._session_ids = new_ids
            self._session_dropdown.set_model(Gtk.StringList.new(labels))
            if not new_ids:
                self._selected_id = None
                self._grafana_btn.set_sensitive(False)
                self._stack.set_visible_child_name("empty")
                return
            if prev_selected in new_ids:
                idx = new_ids.index(prev_selected)
                self._session_dropdown.set_selected(idx)
                self._selected_id = prev_selected
            else:
                self._session_dropdown.set_selected(0)
                self._selected_id = new_ids[0]
        finally:
            self._updating_dropdown = False

        self._update_session_header_state()
        self._stack.set_visible_child_name("data")

    def select_session(self, session_id: str) -> None:
        if session_id in self._session_ids:
            idx = self._session_ids.index(session_id)
            self._selected_id = session_id
            self._updating_dropdown = True
            try:
                self._session_dropdown.set_selected(idx)
            finally:
                self._updating_dropdown = False
            self._runner.invalidate("telemetry")
            self._update_session_header_state()
            self._stack.set_visible_child_name("data")
            self.refresh_now()

    def _current_session(self) -> dict[str, Any] | None:
        if not self._selected_id:
            return None
        for s in self._sessions:
            if str(s.get("id", "")) == self._selected_id:
                return s
        return None

    def _update_session_header_state(self) -> None:
        sess = self._current_session()
        if not sess:
            self._grafana_btn.set_sensitive(False)
            return
        self._grafana_btn.set_sensitive(bool(sess.get("grafana_url")))
        status = str(sess.get("status", "UNKNOWN")).upper()
        pct = sess.get("mirror_percentage", 0)
        self._kpi_mirror.set_value(f"{pct}%", f"Status: {status}")

    def _on_session_selected(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        if self._updating_dropdown:
            return
        idx = dropdown.get_selected()
        if 0 <= idx < len(self._session_ids):
            self._selected_id = self._session_ids[idx]
            self._runner.invalidate("telemetry")
            self._update_session_header_state()
            self.refresh_now()

    def _on_window_selected(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        idx = dropdown.get_selected()
        if 0 <= idx < len(_WINDOWS):
            self._window_idx = idx
            self._runner.invalidate("telemetry")
            self.refresh_now()

    def _open_selected_grafana(self) -> None:
        sess = self._current_session()
        if sess and sess.get("grafana_url"):
            self._on_open_url(str(sess["grafana_url"]))
        else:
            self._on_toast("Grafana URL is not available until the session is applied.")

    # ------------------------------------------------------------------
    # Async Telemetry Fetching
    # ------------------------------------------------------------------

    def refresh_now(self) -> None:
        sid = self._selected_id
        if not sid:
            self._stack.set_visible_child_name("empty")
            return

        _label, window_sec, minutes = _WINDOWS[self._window_idx]

        def _worker() -> dict[str, Any]:
            metrics = self._client.get_metrics(sid, window_seconds=window_sec)
            timeseries: dict[str, Any] = {"primary_rps": [], "shadow_rps": []}
            anomalies: list[dict[str, Any]] = []
            try:
                timeseries = self._client.get_timeseries(sid, minutes=minutes)
            except Exception:
                pass
            try:
                anomalies = self._client.list_anomalies(session_id=sid)
            except Exception:
                pass
            return {
                "session_id": sid,
                "metrics": metrics,
                "timeseries": timeseries,
                "anomalies": anomalies,
            }

        def _ok(payload: dict[str, Any]) -> None:
            if payload.get("session_id") != self._selected_id:
                return
            self._error_box.set_visible(False)
            self._apply_telemetry(payload["metrics"], payload["timeseries"], payload["anomalies"])
            self._last_updated_lbl.set_text(f"Updated {format_time_short()}")

        def _err(exc: BaseException) -> None:
            self._error_lbl.set_text(f"Telemetry unavailable: {exc}")
            self._error_box.set_visible(True)

        self._spinner.set_visible(True)
        self._spinner.start()
        self._runner.submit(
            _worker,
            on_success=_ok,
            on_error=_err,
            on_finally=self._stop_spinner,
            key="telemetry",
        )

    def _stop_spinner(self) -> None:
        self._spinner.stop()
        self._spinner.set_visible(False)

    def _apply_telemetry(
        self,
        metrics: dict[str, Any],
        timeseries: dict[str, Any],
        anomalies: list[dict[str, Any]],
    ) -> None:
        pri = metrics.get("primary") or {}
        shad = metrics.get("shadow") or {}
        delta = metrics.get("delta") or {}

        pri_rps = float(pri.get("rps", 0) or 0)
        shad_rps = float(shad.get("rps", 0) or 0)
        pri_pass = float(pri.get("success_rate_2xx", 0) or 0)
        shad_pass = float(shad.get("success_rate_2xx", 0) or 0)
        pri_p50 = float(pri.get("latency_p50_ms", 0) or 0)
        shad_p50 = float(shad.get("latency_p50_ms", 0) or 0)
        pri_p95 = float(pri.get("latency_p95_ms", 0) or 0)
        shad_p95 = float(shad.get("latency_p95_ms", 0) or 0)
        pri_p99 = float(pri.get("latency_p99_ms", 0) or 0)
        shad_p99 = float(shad.get("latency_p99_ms", 0) or 0)
        pri_apdex = float(pri.get("apdex_score", 0) or 0)
        shad_apdex = float(shad.get("apdex_score", 0) or 0)
        err_5xx = float(shad.get("error_rate_5xx", 0) or 0)
        mismatch_rps = float(shad.get("diferencia_mismatch_rps", 0) or 0)

        p95_delta = float(delta.get("p95_latency_ms", shad_p95 - pri_p95) or 0)
        pass_drop = float(delta.get("success_rate_drop", pri_pass - shad_pass) or 0)
        cb_status = str(delta.get("circuit_breaker_status") or "NORMAL").upper()
        tripped = "TRIPPED" in cb_status

        self._cb_banner.set_visible(tripped)
        self._cb_badge.set_status(cb_status)
        self._kpi_cb.set_accent("shadowcast-accent-danger" if tripped else "shadowcast-accent-success")
        self._kpi_cb.set_value(
            cb_status,
            "Auto-halted on 5xx spike" if tripped else "Monitoring active sessions",
            "shadowcast-kpi-error" if tripped else "shadowcast-kpi-ok",
        )
        self._kpi_err.set_accent(
            "shadowcast-accent-danger"
            if err_5xx > 0.1
            else ("shadowcast-accent-warning" if err_5xx > 0.02 else "shadowcast-accent-success")
        )
        self._kpi_err.set_value(
            format_float(err_5xx * 100.0, 2, "%"),
            "Shadow 5xx / total",
            "shadowcast-kpi-error" if err_5xx > 0.1 else ("shadowcast-kpi-warn" if err_5xx > 0.02 else "shadowcast-kpi-ok"),
        )
        self._kpi_mismatch.set_accent(
            "shadowcast-accent-warning" if mismatch_rps > 0 else "shadowcast-accent-success"
        )
        self._kpi_mismatch.set_value(
            format_float(mismatch_rps, 3, " /s"),
            "Diferencia comparator",
            "shadowcast-kpi-warn" if mismatch_rps > 0 else "shadowcast-kpi-ok",
        )

        self._card_primary.set_value(
            format_float(pri_rps, 2, " req/s"),
            f"2xx: {format_float(pri_pass, 2, '%')}  •  P95: {format_float(pri_p95, 2, ' ms')}",
        )
        self._card_shadow.set_value(
            format_float(shad_rps, 2, " req/s"),
            f"2xx: {format_float(shad_pass, 2, '%')}  •  P95: {format_float(shad_p95, 2, ' ms')}",
        )

        self._rows["rps"].update(
            format_float(pri_rps, 2, " req/s"),
            format_float(shad_rps, 2, " req/s"),
            format_signed_delta(shad_rps - pri_rps, 2, " /s"),
            "shadowcast-label-muted",
        )

        drop_cls = "shadowcast-kpi-ok" if pass_drop <= 0.5 else ("shadowcast-kpi-warn" if pass_drop <= 5.0 else "shadowcast-kpi-error")
        self._rows["pass_rate"].update(
            format_float(pri_pass, 2, "%"),
            format_float(shad_pass, 2, "%"),
            format_signed_delta(-pass_drop, 2, "%"),
            drop_cls,
        )

        p50_diff = shad_p50 - pri_p50
        self._rows["p50"].update(
            format_float(pri_p50, 2, " ms"),
            format_float(shad_p50, 2, " ms"),
            format_signed_delta(p50_diff, 2, " ms"),
            "shadowcast-kpi-ok" if p50_diff <= 10 else ("shadowcast-kpi-warn" if p50_diff <= 50 else "shadowcast-kpi-error"),
        )

        p95_cls = "shadowcast-kpi-ok" if p95_delta <= 15 else ("shadowcast-kpi-warn" if p95_delta <= 100 else "shadowcast-kpi-error")
        self._rows["p95"].update(
            format_float(pri_p95, 2, " ms"),
            format_float(shad_p95, 2, " ms"),
            format_signed_delta(p95_delta, 2, " ms"),
            p95_cls,
        )

        p99_diff = shad_p99 - pri_p99
        self._rows["p99"].update(
            format_float(pri_p99, 2, " ms"),
            format_float(shad_p99, 2, " ms"),
            format_signed_delta(p99_diff, 2, " ms"),
            "shadowcast-kpi-ok" if p99_diff <= 25 else ("shadowcast-kpi-warn" if p99_diff <= 150 else "shadowcast-kpi-error"),
        )

        apdex_cls = "shadowcast-kpi-ok" if shad_apdex >= 0.85 else ("shadowcast-kpi-warn" if shad_apdex >= 0.70 else "shadowcast-kpi-error")
        apdex_text = "PASS" if shad_apdex >= 0.85 else ("WARN" if shad_apdex >= 0.70 else "POOR")
        self._rows["apdex"].update(
            format_float(pri_apdex, 2),
            format_float(shad_apdex, 2),
            apdex_text,
            apdex_cls,
        )

        self._rows["err5xx"].update(
            "—",
            format_float(err_5xx * 100.0, 2, "%"),
            "HIGH" if err_5xx > 0.20 else ("ELEVATED" if err_5xx > 0.05 else "HEALTHY"),
            "shadowcast-kpi-error" if err_5xx > 0.20 else ("shadowcast-kpi-warn" if err_5xx > 0.05 else "shadowcast-kpi-ok"),
        )

        self._rows["mismatch"].update(
            "—",
            format_float(mismatch_rps, 3, " /s"),
            "DIFFS" if mismatch_rps > 0 else "CLEAN",
            "shadowcast-kpi-warn" if mismatch_rps > 0 else "shadowcast-kpi-ok",
        )

        self._no_traffic_note.set_visible(pri_rps == 0.0 and shad_rps == 0.0)

        self._chart.set_series(
            timeseries.get("primary_rps") if isinstance(timeseries, dict) else [],
            timeseries.get("shadow_rps") if isinstance(timeseries, dict) else [],
        )

        # Render anomalies
        while child := self._anomalies_box.get_first_child():
            self._anomalies_box.remove(child)

        if not anomalies:
            empty_lbl = Gtk.Label(
                label="All clear — no anomalies or circuit-breaker trips recorded for this session.",
                xalign=0,
                wrap=True,
            )
            empty_lbl.add_css_class("shadowcast-callout-ok")
            self._anomalies_box.append(empty_lbl)
        else:
            for item in reversed(anomalies[-15:]):
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                row.add_css_class("shadowcast-anomaly-row")
                badge = StatusBadge(str(item.get("type", "EVENT")), css_variant="shadowcast-badge-error")
                info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                info.set_hexpand(True)
                details = Gtk.Label(label=str(item.get("details", "—")), xalign=0, wrap=True)
                ts_lbl = Gtk.Label(
                    label=f"{format_timestamp(item.get('timestamp'))}  •  Shadow 5xx: {item.get('shadow_5xx_rate', '—')}%",
                    xalign=0,
                )
                ts_lbl.add_css_class("shadowcast-label-dim")
                ts_lbl.add_css_class("shadowcast-mono")
                info.append(details)
                info.append(ts_lbl)
                row.append(badge)
                row.append(info)
                self._anomalies_box.append(row)
