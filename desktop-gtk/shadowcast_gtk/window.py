"""Main ShadowCast Cockpit window built with GTK4 + Libadwaita."""

from __future__ import annotations

import logging
import webbrowser
from typing import Any

from gi.repository import Adw, Gio, GLib, Gtk

from . import APP_ID, APP_NAME, __version__
from .api_client import AuthenticationError, ConfigError, ShadowCastClient
from .pages.new_session import NewSessionPage
from .pages.sessions import SessionsPage
from .pages.telemetry import TelemetryPage
from .utils.async_tasks import AsyncTaskRunner
from .utils.formatting import is_safe_http_url
from .widgets.status_badge import StatusBadge

logger = logging.getLogger(__name__)

_NAV_ITEMS: list[tuple[str, str, str]] = [
    ("sessions", "Sessions & Control", "network-workgroup-symbolic"),
    ("new", "New Session & Pre-Flight", "list-add-symbolic"),
    ("telemetry", "Live Telemetry", "utilities-system-monitor-symbolic"),
]

_SESSION_POLL_SECONDS = 10
_TELEMETRY_POLL_SECONDS = 5


class ShadowCastWindow(Adw.ApplicationWindow):
    """Responsive matte-dark Libadwaita cockpit window."""

    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(1180, 780)
        self.set_size_request(520, 480)
        self.set_icon_name(APP_ID)
        self.add_css_class("shadowcast-window")

        self._client = ShadowCastClient()
        self._runner = AsyncTaskRunner(max_workers=4)
        self._active_page = "sessions"
        self._sessions_timer_id: int | None = None
        self._telemetry_timer_id: int | None = None
        self._destroyed = False

        self._build_ui()
        self.connect("close-request", self._on_close_request)

        # Initial load
        if self._client.config.error:
            self._set_connection_state("CONFIG ERROR", "shadowcast-badge-error")
            self._sessions_page.set_error(self._client.config.error)
            self._config_banner.set_title(self._client.config.error)
            self._config_banner.set_revealed(True)
        else:
            self._set_connection_state("CHECKING", "shadowcast-badge-paused")
            self.refresh_all()

        self._start_timers()

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        self._split_view = Adw.NavigationSplitView()
        self._split_view.set_min_sidebar_width(236)
        self._split_view.set_max_sidebar_width(268)

        # --- Sidebar ---
        sidebar_toolbar = Adw.ToolbarView()
        sidebar_toolbar.add_css_class("shadowcast-sidebar")

        sidebar_header = Adw.HeaderBar()
        sidebar_header.add_css_class("shadowcast-headerbar")
        sidebar_header.set_show_end_title_buttons(False)

        brand_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        brand_box.set_valign(Gtk.Align.CENTER)
        brand_box.set_margin_start(15)
        brand_mark = Gtk.Image.new_from_icon_name(APP_ID)
        brand_mark.set_pixel_size(30)
        brand_mark.set_valign(Gtk.Align.CENTER)
        brand_mark.add_css_class("shadowcast-brand-logo")
        brand_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        b_title = Gtk.Label(label="ShadowCast", xalign=0)
        b_title.add_css_class("shadowcast-brand-title")
        b_sub = Gtk.Label(label=f"Cockpit  •  v{__version__}", xalign=0)
        b_sub.add_css_class("shadowcast-brand-subtitle")
        brand_text.append(b_title)
        brand_text.append(b_sub)
        brand_box.append(brand_mark)
        brand_box.append(brand_text)
        sidebar_header.set_title_widget(Gtk.Box())
        sidebar_header.pack_start(brand_box)
        sidebar_toolbar.add_top_bar(sidebar_header)

        sidebar_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        sidebar_content.set_vexpand(True)

        nav_section_lbl = Gtk.Label(label="OBSERVABILITY", xalign=0)
        nav_section_lbl.add_css_class("shadowcast-sidebar-section-label")
        sidebar_content.append(nav_section_lbl)

        self._nav_list = Gtk.ListBox()
        self._nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._nav_list.add_css_class("shadowcast-sidebar-list")
        self._nav_list.set_vexpand(True)

        for _page_id, label, icon_name in _NAV_ITEMS:
            row = Gtk.ListBoxRow()
            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            icon = Gtk.Image.new_from_icon_name(icon_name)
            icon.set_pixel_size(16)
            lbl = Gtk.Label(label=label, xalign=0)
            inner.append(icon)
            inner.append(lbl)
            row.set_child(inner)
            self._nav_list.append(row)

        self._nav_list.connect("row-selected", self._on_nav_row_selected)
        sidebar_content.append(self._nav_list)

        # Sidebar footer with shared config details (token redacted)
        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        footer.add_css_class("shadowcast-footer-meta")

        footer_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        footer_card.add_css_class("shadowcast-footer-card")

        fc_title = Gtk.Label(label="CONTROL PLANE", xalign=0)
        fc_title.add_css_class("shadowcast-section-eyebrow")
        footer_card.append(fc_title)

        self._footer_server = Gtk.Label(
            label=self._client.config.normalized_server_url or "—",
            xalign=0,
        )
        self._footer_server.add_css_class("shadowcast-label-muted")
        self._footer_server.add_css_class("shadowcast-mono")
        self._footer_server.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self._footer_server.set_tooltip_text(self._client.config.normalized_server_url or "")

        k8s_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        k8s_row.set_valign(Gtk.Align.CENTER)
        self._footer_k8s_dot = Gtk.Box()
        self._footer_k8s_dot.add_css_class("shadowcast-dot")
        self._footer_k8s_dot.add_css_class("shadowcast-dot-warn")
        self._footer_k8s_dot.set_valign(Gtk.Align.CENTER)
        self._footer_k8s = Gtk.Label(label="K8s: checking…", xalign=0)
        self._footer_k8s.add_css_class("shadowcast-label-dim")
        k8s_row.append(self._footer_k8s_dot)
        k8s_row.append(self._footer_k8s)

        conn_btn = Gtk.Button(label="Connection Info")
        conn_btn.set_margin_top(4)
        conn_btn.connect("clicked", lambda _b: self._show_connection_dialog())

        footer_card.append(self._footer_server)
        footer_card.append(k8s_row)
        footer_card.append(conn_btn)
        footer.append(footer_card)
        sidebar_content.append(footer)

        sidebar_toolbar.set_content(sidebar_content)
        sidebar_page = Adw.NavigationPage.new(sidebar_toolbar, "Navigation")
        self._split_view.set_sidebar(sidebar_page)

        # --- Content Area ---
        content_toolbar = Adw.ToolbarView()

        content_header = Adw.HeaderBar()
        content_header.add_css_class("shadowcast-headerbar")
        # Keep the center slot empty so the page title aligns cleanly to the left
        content_header.set_title_widget(Gtk.Box())

        self._content_title = Gtk.Label(label=_NAV_ITEMS[0][1], xalign=0)
        self._content_title.add_css_class("shadowcast-brand-title")
        self._content_title.add_css_class("shadowcast-header-title")
        content_header.pack_start(self._content_title)

        self._conn_badge = StatusBadge("CHECKING", css_variant="shadowcast-badge-paused")
        self._conn_badge.set_tooltip_text("Control plane connection status")
        content_header.pack_end(self._conn_badge)

        self._refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self._refresh_btn.set_tooltip_text("Refresh sessions, cluster status, and telemetry (Ctrl+R)")
        self._refresh_btn.connect("clicked", lambda _b: self.refresh_all())
        content_header.pack_end(self._refresh_btn)

        self._header_spinner = Gtk.Spinner()
        self._header_spinner.set_visible(False)
        content_header.pack_end(self._header_spinner)

        content_toolbar.add_top_bar(content_header)

        # Config / auth banner
        self._config_banner = Adw.Banner.new("")
        self._config_banner.set_button_label("Reload Config")
        self._config_banner.connect("button-clicked", lambda _b: self._reload_config())
        content_toolbar.add_top_bar(self._config_banner)

        # Page Stack
        self._pages_stack = Gtk.Stack()
        self._pages_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._pages_stack.set_transition_duration(120)

        self._sessions_page = SessionsPage(
            client=self._client,
            runner=self._runner,
            on_toast=self.show_toast,
            on_open_url=self.open_external_url,
            on_sessions_changed=self.refresh_sessions,
            on_view_telemetry=self._open_telemetry_for_session,
            on_go_new_session=lambda: self.navigate_to("new"),
        )
        self._new_session_page = NewSessionPage(
            client=self._client,
            runner=self._runner,
            on_toast=self.show_toast,
            on_session_created=lambda _s: self.refresh_sessions(),
            on_go_sessions=lambda: self.navigate_to("sessions"),
        )
        self._telemetry_page = TelemetryPage(
            client=self._client,
            runner=self._runner,
            on_open_url=self.open_external_url,
            on_toast=self.show_toast,
        )

        self._pages_stack.add_named(self._sessions_page, "sessions")
        self._pages_stack.add_named(self._new_session_page, "new")
        self._pages_stack.add_named(self._telemetry_page, "telemetry")

        content_toolbar.set_content(self._pages_stack)
        content_page = Adw.NavigationPage.new(content_toolbar, APP_NAME)
        self._split_view.set_content(content_page)

        self._toast_overlay.set_child(self._split_view)

        # Responsive collapse for smaller screens
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 780sp"))
        bp.add_setter(self._split_view, "collapsed", True)
        self.add_breakpoint(bp)

        # Keyboard shortcut: Ctrl+R to refresh
        refresh_action = Gio.SimpleAction.new("refresh", None)
        refresh_action.connect("activate", lambda _a, _p: self.refresh_all())
        self.add_action(refresh_action)
        app = self.get_application()
        if app is not None:
            app.set_accels_for_action("win.refresh", ["<Primary>r"])

        # Select initial page row
        first_row = self._nav_list.get_row_at_index(0)
        if first_row is not None:
            self._nav_list.select_row(first_row)

    # ------------------------------------------------------------------
    # Navigation & UI helpers
    # ------------------------------------------------------------------

    def _on_nav_row_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        idx = row.get_index()
        if 0 <= idx < len(_NAV_ITEMS):
            page_id, label, _icon = _NAV_ITEMS[idx]
            self._active_page = page_id
            self._pages_stack.set_visible_child_name(page_id)
            self._content_title.set_text(label)
            if self._split_view.get_collapsed():
                self._split_view.set_show_content(True)
            if page_id == "telemetry":
                self._telemetry_page.refresh_now()

    def navigate_to(self, page_id: str) -> None:
        for idx, (pid, _label, _icon) in enumerate(_NAV_ITEMS):
            if pid == page_id:
                row = self._nav_list.get_row_at_index(idx)
                if row is not None:
                    self._nav_list.select_row(row)
                return

    def _open_telemetry_for_session(self, session_id: str) -> None:
        self.navigate_to("telemetry")
        self._telemetry_page.select_session(session_id)

    def show_toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(4)
        self._toast_overlay.add_toast(toast)

    def open_external_url(self, url: str) -> None:
        if not is_safe_http_url(url):
            self.show_toast("Refused to open invalid or non-HTTP URL.")
            return
        launcher = Gtk.UriLauncher.new(url)

        def _done(obj: Gtk.UriLauncher, result: Any) -> None:
            try:
                obj.launch_finish(result)
            except Exception as exc:
                logger.warning("UriLauncher failed (%s); falling back to webbrowser", exc)
                try:
                    webbrowser.open(url)
                except Exception as web_exc:
                    self.show_toast(f"Could not open browser: {web_exc}")

        launcher.launch(self, None, _done)

    def _set_connection_state(self, text: str, variant: str) -> None:
        self._conn_badge.set_status(text, css_variant=variant)

    def _set_k8s_dot(self, dot_variant: str) -> None:
        for cls in (
            "shadowcast-dot-ok",
            "shadowcast-dot-warn",
            "shadowcast-dot-error",
            "shadowcast-dot-muted",
        ):
            self._footer_k8s_dot.remove_css_class(cls)
        self._footer_k8s_dot.add_css_class(dot_variant)

    def _show_connection_dialog(self) -> None:
        cfg = self._client.config
        body = (
            f"Config file: {cfg.config_path}\n"
            f"Server URL: {cfg.normalized_server_url or '(not set)'}\n"
            f"Default workspace: {cfg.default_workspace}\n"
            f"API Token: {cfg.masked_token}\n\n"
            "To update credentials, run:\n"
            "shadowcast login --server <URL> --token <TOKEN>\n"
            "and click Reload Config."
        )
        dialog = Adw.AlertDialog.new(f"{APP_NAME} v{__version__}", body)
        dialog.add_response("close", "Close")
        dialog.add_response("reload", "Reload Config")
        dialog.set_default_response("close")
        dialog.set_close_response("close")

        def _on_resp(dlg: Adw.AlertDialog, result: Any) -> None:
            if dlg.choose_finish(result) == "reload":
                self._reload_config()

        dialog.choose(self, None, _on_resp)

    def _reload_config(self) -> None:
        cfg = self._client.reload_config()
        self._footer_server.set_text(cfg.normalized_server_url or "—")
        self._new_session_page.set_default_workspace(cfg.default_workspace)
        if cfg.error:
            self._config_banner.set_title(cfg.error)
            self._config_banner.set_revealed(True)
            self._set_connection_state("CONFIG ERROR", "shadowcast-badge-error")
            self._sessions_page.set_error(cfg.error)
            self.show_toast("Configuration is still incomplete.")
        else:
            self._config_banner.set_revealed(False)
            self.show_toast("Reloaded shared ShadowCast configuration.")
            self.refresh_all()

    # ------------------------------------------------------------------
    # Async Refresh & Timers
    # ------------------------------------------------------------------

    def _start_timers(self) -> None:
        self._sessions_timer_id = GLib.timeout_add_seconds(
            _SESSION_POLL_SECONDS, self._on_sessions_timer
        )
        self._telemetry_timer_id = GLib.timeout_add_seconds(
            _TELEMETRY_POLL_SECONDS, self._on_telemetry_timer
        )

    def _on_sessions_timer(self) -> bool:
        if self._destroyed:
            return GLib.SOURCE_REMOVE
        if not self._client.config.error:
            self.refresh_sessions()
        return GLib.SOURCE_CONTINUE

    def _on_telemetry_timer(self) -> bool:
        if self._destroyed:
            return GLib.SOURCE_REMOVE
        if self._active_page == "telemetry" and not self._client.config.error:
            self._telemetry_page.refresh_now()
        return GLib.SOURCE_CONTINUE

    def refresh_all(self) -> None:
        self.refresh_sessions()
        self.refresh_cluster_services()
        if self._active_page == "telemetry":
            self._telemetry_page.refresh_now()

    def refresh_sessions(self) -> None:
        def _worker() -> dict[str, Any]:
            auth_info = self._client.verify_auth()
            sessions = self._client.list_sessions()
            return {"auth": auth_info, "sessions": sessions}

        def _ok(payload: dict[str, Any]) -> None:
            auth = payload["auth"]
            sessions = payload["sessions"]
            k8s_ok = bool(auth.get("k8s_connected"))
            self._config_banner.set_revealed(False)
            self._set_connection_state("CONNECTED", "shadowcast-badge-active")
            self._footer_k8s.set_text(
                "K8s: connected" if k8s_ok else "K8s: offline (local mode)"
            )
            self._set_k8s_dot("shadowcast-dot-ok" if k8s_ok else "shadowcast-dot-warn")
            self._sessions_page.set_error(None)
            self._sessions_page.set_sessions(sessions)
            self._telemetry_page.set_sessions(sessions)

        def _err(exc: BaseException) -> None:
            if isinstance(exc, ConfigError):
                self._set_connection_state("CONFIG ERROR", "shadowcast-badge-error")
                self._config_banner.set_title(str(exc))
                self._config_banner.set_revealed(True)
            elif isinstance(exc, AuthenticationError):
                self._set_connection_state("AUTH ERROR", "shadowcast-badge-error")
                self._config_banner.set_title(
                    f"{exc} Run: shadowcast login --server <URL> --token <TOKEN>"
                )
                self._config_banner.set_revealed(True)
            else:
                self._set_connection_state("DISCONNECTED", "shadowcast-badge-error")
            self._footer_k8s.set_text("K8s: unknown")
            self._set_k8s_dot("shadowcast-dot-error")
            self._sessions_page.set_error(str(exc))

        self._header_spinner.set_visible(True)
        self._header_spinner.start()
        self._runner.submit(
            _worker,
            on_success=_ok,
            on_error=_err,
            on_finally=self._stop_header_spinner,
            key="sessions_refresh",
        )

    def refresh_cluster_services(self) -> None:
        def _ok(services: list[dict[str, Any]]) -> None:
            self._new_session_page.set_cluster_services(services)

        def _err(_exc: BaseException) -> None:
            self._new_session_page.set_cluster_services([])

        self._runner.submit(
            self._client.list_cluster_services,
            on_success=_ok,
            on_error=_err,
            key="cluster_services",
        )

    def _stop_header_spinner(self) -> None:
        self._header_spinner.stop()
        self._header_spinner.set_visible(False)

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self._destroyed = True
        if self._sessions_timer_id is not None:
            GLib.source_remove(self._sessions_timer_id)
            self._sessions_timer_id = None
        if self._telemetry_timer_id is not None:
            GLib.source_remove(self._telemetry_timer_id)
            self._telemetry_timer_id = None
        self._runner.shutdown()
        self._client.close()
        return False
