"""PAGE 1: Sessions & Control."""

from __future__ import annotations

from typing import Any, Callable

from gi.repository import Adw, Gtk, Pango

from ..api_client import ShadowCastClient
from ..utils.async_tasks import AsyncTaskRunner
from ..utils.formatting import format_timestamp
from ..widgets.status_badge import StatusBadge


class SessionsPage(Gtk.Box):
    """Lists all ShadowCast sessions with live controls and confirmation dialogs."""

    def __init__(
        self,
        *,
        client: ShadowCastClient,
        runner: AsyncTaskRunner,
        on_toast: Callable[[str], None],
        on_open_url: Callable[[str], None],
        on_sessions_changed: Callable[[], None],
        on_view_telemetry: Callable[[str], None],
        on_go_new_session: Callable[[], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._client = client
        self._runner = runner
        self._on_toast = on_toast
        self._on_open_url = on_open_url
        self._on_sessions_changed = on_sessions_changed
        self._on_view_telemetry = on_view_telemetry
        self._on_go_new_session = on_go_new_session

        self._sessions: list[dict[str, Any]] = []
        self._busy_ids: set[str] = set()
        self._draft_percents: dict[str, int] = {}
        self._filter_status = "ALL"
        self._search_text = ""
        self._last_error: str | None = None
        self._loaded_once = False

        self._build_ui()

    def _build_ui(self) -> None:
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1120)
        clamp.set_tightening_threshold(760)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(20)
        clamp.set_margin_end(20)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Header row
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_box.set_hexpand(True)
        title = Gtk.Label(label="Sessions & Control", xalign=0)
        title.add_css_class("shadowcast-page-title")
        subtitle = Gtk.Label(
            label="Manage live Kubernetes ShadowPolicy traffic-mirroring sessions and Grafana deep links",
            xalign=0,
        )
        subtitle.add_css_class("shadowcast-page-subtitle")
        subtitle.set_wrap(True)
        title_box.append(title)
        title_box.append(subtitle)
        header.append(title_box)

        self._count_chip = Gtk.Label(label="0 sessions")
        self._count_chip.add_css_class("shadowcast-chip")
        self._count_chip.set_valign(Gtk.Align.CENTER)
        header.append(self._count_chip)

        new_btn = Gtk.Button(label="New Session")
        new_btn.add_css_class("shadowcast-primary-btn")
        new_btn.set_valign(Gtk.Align.CENTER)
        new_btn.connect("clicked", lambda _b: self._on_go_new_session())
        header.append(new_btn)

        root.append(header)

        # Error callout (shown when backend unreachable / auth fails)
        self._error_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._error_box.add_css_class("shadowcast-callout-error")
        self._error_box.set_visible(False)
        self._error_label = Gtk.Label(xalign=0, wrap=True)
        self._error_label.set_hexpand(True)
        self._error_box.append(self._error_label)
        root.append(self._error_box)

        # Compact live summary strip (computed strictly from real loaded sessions)
        stats_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        stats_strip.set_homogeneous(True)
        self._stat_total = self._make_stat_tile("TOTAL SESSIONS", "0", "")
        self._stat_active = self._make_stat_tile("ACTIVE", "0", "shadowcast-kpi-ok")
        self._stat_paused = self._make_stat_tile("PAUSED", "0", "shadowcast-kpi-warn")
        self._stat_tripped = self._make_stat_tile("CB TRIPPED", "0", "shadowcast-kpi-error")
        stats_strip.append(self._stat_total["box"])
        stats_strip.append(self._stat_active["box"])
        stats_strip.append(self._stat_paused["box"])
        stats_strip.append(self._stat_tripped["box"])
        root.append(stats_strip)

        # Search + filter controls
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text("Filter by session name, ID, workspace, or URL…")
        self._search_entry.set_hexpand(True)
        self._search_entry.connect("search-changed", self._on_search_changed)
        toolbar.append(self._search_entry)

        self._filter_dropdown = Gtk.DropDown.new_from_strings(
            ["All Statuses", "Active", "Paused", "Initialized", "Tripped"]
        )
        self._filter_dropdown.connect("notify::selected", self._on_filter_changed)
        toolbar.append(self._filter_dropdown)
        root.append(toolbar)

        # Main stack: loading / empty / list
        self._content_stack = Gtk.Stack()
        self._content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        loading_box.set_valign(Gtk.Align.CENTER)
        loading_box.set_margin_top(60)
        loading_box.set_margin_bottom(60)
        spinner = Gtk.Spinner()
        spinner.set_size_request(28, 28)
        spinner.start()
        loading_lbl = Gtk.Label(label="Loading sessions from ShadowCast control plane…")
        loading_lbl.add_css_class("shadowcast-label-muted")
        loading_box.append(spinner)
        loading_box.append(loading_lbl)
        self._content_stack.add_named(loading_box, "loading")

        empty_status = Adw.StatusPage()
        empty_status.set_icon_name("network-workgroup-symbolic")
        empty_status.set_title("No Shadow Sessions Found")
        empty_status.set_description(
            "Create a traffic-mirroring session to validate a candidate service against live requests."
        )
        empty_btn = Gtk.Button(label="Create First Session")
        empty_btn.add_css_class("shadowcast-primary-btn")
        empty_btn.set_halign(Gtk.Align.CENTER)
        empty_btn.connect("clicked", lambda _b: self._on_go_new_session())
        empty_status.set_child(empty_btn)
        self._content_stack.add_named(empty_status, "empty")

        no_match_status = Adw.StatusPage()
        no_match_status.set_icon_name("system-search-symbolic")
        no_match_status.set_title("No Matching Sessions")
        no_match_status.set_description("Try clearing the search query or changing the status filter.")
        self._content_stack.add_named(no_match_status, "no-match")

        self._cards_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._content_stack.add_named(self._cards_box, "list")

        self._content_stack.set_visible_child_name("loading")
        root.append(self._content_stack)

        clamp.set_child(root)
        scroll.set_child(clamp)
        self.append(scroll)

    # ------------------------------------------------------------------
    # State updates
    # ------------------------------------------------------------------

    def set_error(self, message: str | None) -> None:
        self._last_error = message
        if message:
            self._error_label.set_text(message)
            self._error_box.set_visible(True)
        else:
            self._error_box.set_visible(False)
        if not self._loaded_once and message:
            self._loaded_once = True
            self._render_sessions()

    def set_sessions(self, sessions: list[dict[str, Any]]) -> None:
        self._sessions = list(sessions)
        self._loaded_once = True
        valid_ids = {str(s.get("id", "")) for s in self._sessions}
        self._draft_percents = {k: v for k, v in self._draft_percents.items() if k in valid_ids}
        self._render_sessions()

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_text = entry.get_text().strip().lower()
        self._render_sessions()

    def _on_filter_changed(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        mapping = {0: "ALL", 1: "ACTIVE", 2: "PAUSED", 3: "INITIALIZED", 4: "TRIPPED"}
        self._filter_status = mapping.get(dropdown.get_selected(), "ALL")
        self._render_sessions()

    def _filtered_sessions(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for s in self._sessions:
            st = str(s.get("status", "")).upper()
            if self._filter_status == "ACTIVE" and st != "ACTIVE":
                continue
            if self._filter_status == "PAUSED" and st != "PAUSED":
                continue
            if self._filter_status == "INITIALIZED" and st != "INITIALIZED":
                continue
            if self._filter_status == "TRIPPED" and "TRIPPED" not in st:
                continue
            if self._search_text:
                hay = " ".join(
                    str(s.get(k, ""))
                    for k in ("id", "name", "workspace", "primary_url", "shadow_url", "status")
                ).lower()
                if self._search_text not in hay:
                    continue
            result.append(s)
        return result

    @staticmethod
    def _make_stat_tile(label: str, value: str, value_cls: str) -> dict[str, Any]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("shadowcast-stat-tile")
        lbl = Gtk.Label(label=label, xalign=0)
        lbl.add_css_class("shadowcast-stat-tile-label")
        val = Gtk.Label(label=value, xalign=0)
        val.add_css_class("shadowcast-stat-tile-value")
        if value_cls:
            val.add_css_class(value_cls)
        box.append(lbl)
        box.append(val)
        return {"box": box, "value": val}

    def _render_sessions(self) -> None:
        total = len(self._sessions)
        active = sum(1 for s in self._sessions if str(s.get("status", "")).upper() == "ACTIVE")
        paused = sum(1 for s in self._sessions if str(s.get("status", "")).upper() == "PAUSED")
        tripped = sum(
            1
            for s in self._sessions
            if "TRIPPED" in str(s.get("status", "")).upper() or bool(s.get("circuit_breaker_active"))
        )
        noun = "session" if total == 1 else "sessions"
        self._count_chip.set_text(f"{total} {noun} • {active} active")
        self._stat_total["value"].set_text(str(total))
        self._stat_active["value"].set_text(str(active))
        self._stat_paused["value"].set_text(str(paused))
        self._stat_tripped["value"].set_text(str(tripped))

        while child := self._cards_box.get_first_child():
            self._cards_box.remove(child)

        if not self._loaded_once:
            self._content_stack.set_visible_child_name("loading")
            return

        if not self._sessions:
            self._content_stack.set_visible_child_name("empty")
            return

        filtered = self._filtered_sessions()
        if not filtered:
            self._content_stack.set_visible_child_name("no-match")
            return

        for session in filtered:
            self._cards_box.append(self._build_session_card(session))
        self._content_stack.set_visible_child_name("list")

    def _build_session_card(self, session: dict[str, Any]) -> Gtk.Widget:
        session_id = str(session.get("id", ""))
        name = str(session.get("name") or session_id)
        workspace = str(session.get("workspace") or "default")
        status = str(session.get("status") or "UNKNOWN").upper()
        primary_url = str(session.get("primary_url") or "—")
        shadow_url = str(session.get("shadow_url") or "—")
        backend_pct = int(session.get("mirror_percentage", 0) or 0)
        draft_pct = self._draft_percents.get(session_id, backend_pct)
        grafana_url = session.get("grafana_url") or ""
        created_at = format_timestamp(session.get("created_at"))
        cb_active = bool(session.get("circuit_breaker_active"))
        is_busy = session_id in self._busy_ids

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=13)
        card.add_css_class("shadowcast-card")
        card.add_css_class("shadowcast-session-card")
        if cb_active or "TRIPPED" in status:
            card.add_css_class("shadowcast-session-tripped")
        elif status == "ACTIVE":
            card.add_css_class("shadowcast-session-active")
        elif status == "PAUSED":
            card.add_css_class("shadowcast-session-paused")
        elif status == "INITIALIZED":
            card.add_css_class("shadowcast-session-initialized")

        # Row 1: Identity + Status Badge
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        id_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        id_box.set_hexpand(True)

        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status_dot = Gtk.Box()
        status_dot.add_css_class("shadowcast-dot")
        if cb_active or "TRIPPED" in status:
            status_dot.add_css_class("shadowcast-dot-error")
        elif status == "ACTIVE":
            status_dot.add_css_class("shadowcast-dot-ok")
        elif status == "PAUSED":
            status_dot.add_css_class("shadowcast-dot-warn")
        elif status == "INITIALIZED":
            status_dot.add_css_class("shadowcast-dot-primary")
        else:
            status_dot.add_css_class("shadowcast-dot-muted")
        status_dot.set_valign(Gtk.Align.CENTER)
        name_row.append(status_dot)

        name_lbl = Gtk.Label(label=name, xalign=0)
        name_lbl.add_css_class("shadowcast-section-title")
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        name_row.append(name_lbl)

        ws_chip = Gtk.Label(label=workspace)
        ws_chip.add_css_class("shadowcast-chip")
        name_row.append(ws_chip)
        id_box.append(name_row)

        meta_lbl = Gtk.Label(label=f"{session_id}  •  Created {created_at}", xalign=0)
        meta_lbl.add_css_class("shadowcast-label-dim")
        meta_lbl.add_css_class("shadowcast-mono")
        meta_lbl.set_selectable(True)
        meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        id_box.append(meta_lbl)

        top.append(id_box)

        if is_busy:
            sp = Gtk.Spinner()
            sp.start()
            top.append(sp)

        pct_badge_txt = f"{backend_pct}% LIVE" if status == "ACTIVE" else f"TARGET {backend_pct}%"
        pct_chip = Gtk.Label(label=pct_badge_txt)
        pct_chip.add_css_class("shadowcast-chip")
        pct_chip.add_css_class("shadowcast-mono")
        if status == "ACTIVE":
            pct_chip.add_css_class("shadowcast-chip-shadow")
        pct_chip.set_valign(Gtk.Align.CENTER)
        top.append(pct_chip)

        badge = StatusBadge(status)
        top.append(badge)
        card.append(top)

        # Row 2: Inset directional Primary -> Shadow endpoint strip
        endpoint_panel = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        endpoint_panel.add_css_class("shadowcast-inset-panel")

        for idx, (label_text, url_val, color_cls, dot_cls) in enumerate((
            ("PRIMARY SERVICE", primary_url, "shadowcast-kpi-primary", "shadowcast-dot-primary"),
            ("SHADOW CANDIDATE", shadow_url, "shadowcast-kpi-shadow", "shadowcast-dot-shadow"),
        )):
            if idx == 1:
                arrow = Gtk.Label(label="→")
                arrow.add_css_class("shadowcast-flow-arrow")
                arrow.set_valign(Gtk.Align.CENTER)
                arrow.set_margin_top(14)
                endpoint_panel.append(arrow)

            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            col.set_hexpand(True)

            cap_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            dot = Gtk.Box()
            dot.add_css_class("shadowcast-dot")
            dot.add_css_class(dot_cls)
            dot.set_valign(Gtk.Align.CENTER)
            cap = Gtk.Label(label=label_text, xalign=0)
            cap.add_css_class("shadowcast-section-eyebrow")
            cap.add_css_class(color_cls)
            cap_row.append(dot)
            cap_row.append(cap)

            pill = Gtk.Label(label=url_val, xalign=0)
            pill.add_css_class("shadowcast-url-pill")
            pill.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            pill.set_tooltip_text(url_val)
            pill.set_selectable(True)

            col.append(cap_row)
            col.append(pill)
            endpoint_panel.append(col)

        card.append(endpoint_panel)

        if cb_active or "TRIPPED" in status:
            cb_note = Gtk.Label(
                label="Circuit breaker tripped: mirroring was automatically zeroed due to high shadow 5xx rate.",
                xalign=0,
                wrap=True,
            )
            cb_note.add_css_class("shadowcast-callout-error")
            card.append(cb_note)

        # Row 3: Mirror Percentage Scale + Apply %
        slider_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        slider_box.add_css_class("shadowcast-inset-panel")
        slider_box.set_valign(Gtk.Align.CENTER)

        pct_caption = "Mirror %" if status != "PAUSED" else "Target % (paused at 0%)"
        pct_meta = Gtk.Label(label=pct_caption, xalign=0)
        pct_meta.add_css_class("shadowcast-label-muted")
        pct_meta.set_size_request(152, -1)

        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        scale.add_css_class("shadowcast-scale-shadow")
        scale.set_value(draft_pct)
        scale.set_draw_value(False)
        scale.set_hexpand(True)
        scale.set_sensitive(not is_busy)

        val_lbl = Gtk.Label(label=f"{draft_pct}%", xalign=1)
        val_lbl.add_css_class("shadowcast-mono")
        val_lbl.add_css_class("shadowcast-kpi-shadow")
        val_lbl.set_size_request(44, -1)

        apply_pct_btn = Gtk.Button(label="Apply %")
        apply_pct_btn.set_sensitive((not is_busy) and (draft_pct != backend_pct))

        def _on_scale_changed(sc: Gtk.Scale) -> None:
            new_val = int(round(sc.get_value()))
            self._draft_percents[session_id] = new_val
            val_lbl.set_text(f"{new_val}%")
            apply_pct_btn.set_sensitive((session_id not in self._busy_ids) and (new_val != backend_pct))

        scale.connect("value-changed", _on_scale_changed)
        apply_pct_btn.connect(
            "clicked",
            lambda _b, sid=session_id: self._run_set_percent(
                sid, self._draft_percents.get(sid, backend_pct)
            ),
        )

        slider_box.append(pct_meta)
        slider_box.append(scale)
        slider_box.append(val_lbl)
        slider_box.append(apply_pct_btn)
        card.append(slider_box)

        # Separator
        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.add_css_class("shadowcast-separator")
        card.append(sep)

        # Row 4: Action buttons
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        apply_btn = Gtk.Button(label="Apply")
        apply_btn.add_css_class("shadowcast-primary-btn")
        apply_btn.set_tooltip_text("Activate ShadowPolicy CRD and Prometheus/Grafana telemetry")
        apply_btn.set_sensitive(not is_busy)
        apply_btn.connect("clicked", lambda _b, sid=session_id: self._run_apply(sid))

        pause_btn = Gtk.Button(label="Pause")
        pause_btn.set_tooltip_text("Set ShadowPolicy mirrorPercentage to 0 and deactivate Prometheus SD")
        pause_btn.set_sensitive((not is_busy) and status == "ACTIVE")
        pause_btn.connect("clicked", lambda _b, sid=session_id: self._run_pause(sid))

        telemetry_btn = Gtk.Button(label="Telemetry")
        telemetry_btn.set_tooltip_text("Inspect live Primary vs Shadow metrics for this session")
        telemetry_btn.connect("clicked", lambda _b, sid=session_id: self._on_view_telemetry(sid))

        grafana_btn = Gtk.Button(label="Open Grafana ↗")
        grafana_btn.set_sensitive(bool(grafana_url))
        grafana_btn.set_tooltip_text(
            "Open pre-filtered Grafana dashboard in your default browser"
            if grafana_url
            else "Apply this session first to unlock the Grafana deep link"
        )
        grafana_btn.connect("clicked", lambda _b, url=str(grafana_url): self._on_open_url(url))

        spacer = Gtk.Box()
        spacer.set_hexpand(True)

        delete_btn = Gtk.Button(label="Delete")
        delete_btn.add_css_class("destructive-action")
        delete_btn.set_sensitive(not is_busy)
        delete_btn.connect("clicked", lambda _b, s=session: self._confirm_delete(s))

        actions.append(apply_btn)
        actions.append(pause_btn)
        actions.append(telemetry_btn)
        actions.append(grafana_btn)
        actions.append(spacer)
        actions.append(delete_btn)
        card.append(actions)

        return card

    # ------------------------------------------------------------------
    # Backend actions (async off main thread)
    # ------------------------------------------------------------------

    def _begin_action(self, session_id: str) -> bool:
        if session_id in self._busy_ids:
            return False
        self._busy_ids.add(session_id)
        self._render_sessions()
        return True

    def _end_action(self, session_id: str) -> None:
        self._busy_ids.discard(session_id)
        self._render_sessions()

    def _run_apply(self, session_id: str) -> None:
        if not self._begin_action(session_id):
            return

        def _ok(updated: dict[str, Any]) -> None:
            k8s_sync = updated.get("k8s_sync") or {}
            suffix = "" if k8s_sync.get("synced", True) else " (K8s offline — saved locally)"
            self._on_toast(f"Session {session_id} is now ACTIVE{suffix}.")
            self._on_sessions_changed()

        def _err(exc: BaseException) -> None:
            self._on_toast(f"Failed to apply {session_id}: {exc}")

        self._runner.submit(
            lambda: self._client.apply_session(session_id),
            on_success=_ok,
            on_error=_err,
            on_finally=lambda: self._end_action(session_id),
            key=f"action:{session_id}",
        )

    def _run_pause(self, session_id: str) -> None:
        if not self._begin_action(session_id):
            return

        def _ok(_updated: dict[str, Any]) -> None:
            self._on_toast(f"Paused {session_id} (mirroring set to 0%).")
            self._on_sessions_changed()

        def _err(exc: BaseException) -> None:
            self._on_toast(f"Failed to pause {session_id}: {exc}")

        self._runner.submit(
            lambda: self._client.pause_session(session_id),
            on_success=_ok,
            on_error=_err,
            on_finally=lambda: self._end_action(session_id),
            key=f"action:{session_id}",
        )

    def _run_set_percent(self, session_id: str, percent: int) -> None:
        if not self._begin_action(session_id):
            return

        def _ok(updated: dict[str, Any]) -> None:
            new_pct = updated.get("mirror_percentage", percent)
            self._draft_percents[session_id] = int(new_pct)
            self._on_toast(f"Updated mirror percentage for {session_id} to {new_pct}%.")
            self._on_sessions_changed()

        def _err(exc: BaseException) -> None:
            self._on_toast(f"Failed to update percentage for {session_id}: {exc}")

        self._runner.submit(
            lambda: self._client.set_percent(session_id, percent),
            on_success=_ok,
            on_error=_err,
            on_finally=lambda: self._end_action(session_id),
            key=f"action:{session_id}",
        )

    def _confirm_delete(self, session: dict[str, Any]) -> None:
        session_id = str(session.get("id", ""))
        name = str(session.get("name") or session_id)
        root = self.get_root()

        dialog = Adw.AlertDialog.new(
            f"Delete “{name}”?",
            (
                f"This will permanently delete session {session_id} and remove its "
                "Kubernetes ShadowPolicy CRD. This action cannot be undone."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete Session")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(dlg: Adw.AlertDialog, result: Any) -> None:
            if dlg.choose_finish(result) == "delete":
                self._run_delete(session_id)

        dialog.choose(root if isinstance(root, Gtk.Widget) else None, None, _on_response)

    def _run_delete(self, session_id: str) -> None:
        if not self._begin_action(session_id):
            return

        def _ok(_res: dict[str, Any]) -> None:
            self._draft_percents.pop(session_id, None)
            self._on_toast(f"Deleted session {session_id}.")
            self._on_sessions_changed()

        def _err(exc: BaseException) -> None:
            self._on_toast(f"Failed to delete {session_id}: {exc}")

        self._runner.submit(
            lambda: self._client.delete_session(session_id),
            on_success=_ok,
            on_error=_err,
            on_finally=lambda: self._end_action(session_id),
            key=f"action:{session_id}",
        )
