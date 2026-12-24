"""PAGE 2: New Session & Pre-Flight Validation."""

from __future__ import annotations

from typing import Any, Callable

from gi.repository import Adw, Gtk

from ..api_client import ShadowCastClient
from ..utils.async_tasks import AsyncTaskRunner
from ..widgets.status_badge import StatusBadge


class NewSessionPage(Gtk.Box):
    """Form for running authoritative backend pre-flight checks and creating/applying sessions."""

    def __init__(
        self,
        *,
        client: ShadowCastClient,
        runner: AsyncTaskRunner,
        on_toast: Callable[[str], None],
        on_session_created: Callable[[dict[str, Any]], None],
        on_go_sessions: Callable[[], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._client = client
        self._runner = runner
        self._on_toast = on_toast
        self._on_session_created = on_session_created
        self._on_go_sessions = on_go_sessions

        self._preflight_busy = False
        self._submitting = False
        self._cluster_services: list[dict[str, Any]] = []
        self._preflight_urls: tuple[str, str] | None = None
        self._preflight_valid = False

        self._build_ui()

    def _build_ui(self) -> None:
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(860)
        clamp.set_tightening_threshold(620)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(28)
        clamp.set_margin_start(20)
        clamp.set_margin_end(20)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        # Page Header
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        title_box.set_hexpand(True)
        title = Gtk.Label(label="New Session & Pre-Flight", xalign=0)
        title.add_css_class("shadowcast-page-title")
        subtitle = Gtk.Label(
            label=(
                "Validate Primary and pre-staged Shadow URLs through the backend SSRF firewall "
                "and reachability probes before creating a mirroring session."
            ),
            xalign=0,
            wrap=True,
        )
        subtitle.add_css_class("shadowcast-page-subtitle")
        title_box.append(title)
        title_box.append(subtitle)
        header_row.append(title_box)

        ssrf_chip = Gtk.Label(label="SSRF Guarded")
        ssrf_chip.add_css_class("shadowcast-chip")
        ssrf_chip.add_css_class("shadowcast-chip-ok")
        ssrf_chip.set_valign(Gtk.Align.CENTER)
        header_row.append(ssrf_chip)
        root.append(header_row)

        # Compact workflow strip
        steps_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        steps_strip.add_css_class("shadowcast-inset-panel")
        for idx, (step_num, step_lbl, chip_cls) in enumerate((
            ("1", "Configure Endpoints", "shadowcast-chip-primary"),
            ("2", "Run Pre-Flight Check", "shadowcast-chip-shadow"),
            ("3", "Create & Apply Policy", "shadowcast-chip-ok"),
        )):
            if idx > 0:
                arr = Gtk.Label(label="→")
                arr.add_css_class("shadowcast-flow-arrow")
                steps_strip.append(arr)
            pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            pill.set_hexpand(True)
            pill.set_halign(Gtk.Align.CENTER)
            num_badge = Gtk.Label(label=step_num)
            num_badge.add_css_class("shadowcast-chip")
            num_badge.add_css_class(chip_cls)
            txt = Gtk.Label(label=step_lbl)
            txt.add_css_class("shadowcast-label-muted")
            pill.append(num_badge)
            pill.append(txt)
            steps_strip.append(pill)
        root.append(steps_strip)

        # Form Group 1: Endpoints & Identity
        endpoints_group = Adw.PreferencesGroup()
        endpoints_group.set_title("Session &amp; Target Endpoints")
        endpoints_group.set_description(
            "Supports public HTTP/HTTPS endpoints and verified *.svc.cluster.local services."
        )

        self._name_row = Adw.EntryRow()
        self._name_row.set_title("Session Name")
        endpoints_group.add(self._name_row)

        self._workspace_row = Adw.EntryRow()
        self._workspace_row.set_title("Workspace")
        self._workspace_row.set_text(self._client.config.default_workspace or "default")
        endpoints_group.add(self._workspace_row)

        self._primary_row = Adw.EntryRow()
        self._primary_row.set_title("Primary Service URL (Live Baseline)")
        self._primary_row.connect("changed", lambda _r: self._on_urls_modified())
        endpoints_group.add(self._primary_row)

        self._shadow_row = Adw.EntryRow()
        self._shadow_row.set_title("Shadow Service URL (Pre-Staged Candidate)")
        self._shadow_row.connect("changed", lambda _r: self._on_urls_modified())
        endpoints_group.add(self._shadow_row)

        root.append(endpoints_group)

        # Cluster service hints (populated dynamically from /api/v1/cluster/services)
        self._services_expander = Adw.ExpanderRow()
        self._services_expander.set_title("Discovered Kubernetes Services")
        self._services_expander.set_subtitle("Quick-fill verified internal *.svc.cluster.local URLs")
        self._services_group = Adw.PreferencesGroup()
        self._services_group.add(self._services_expander)
        self._services_rows: list[Gtk.Widget] = []
        root.append(self._services_group)

        # Form Group 2: Sampling & Guardrails
        mirror_group = Adw.PreferencesGroup()
        mirror_group.set_title("Mirroring &amp; Safety Guardrails")

        scale_row = Adw.ActionRow()
        scale_row.set_title("Initial Mirror Percentage")
        scale_row.set_subtitle("Fraction of live traffic asynchronously mirrored to Shadow")
        scale_ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        scale_ctrl.set_valign(Gtk.Align.CENTER)
        scale_ctrl.set_size_request(240, -1)
        self._mirror_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._mirror_scale.add_css_class("shadowcast-scale-shadow")
        self._mirror_scale.set_value(25)
        self._mirror_scale.set_draw_value(False)
        self._mirror_scale.set_hexpand(True)
        self._mirror_val_lbl = Gtk.Label(label="25%", xalign=1)
        self._mirror_val_lbl.add_css_class("shadowcast-mono")
        self._mirror_val_lbl.add_css_class("shadowcast-kpi-shadow")
        self._mirror_val_lbl.set_size_request(42, -1)
        self._mirror_scale.connect(
            "value-changed",
            lambda sc: self._mirror_val_lbl.set_text(f"{int(round(sc.get_value()))}%"),
        )
        scale_ctrl.append(self._mirror_scale)
        scale_ctrl.append(self._mirror_val_lbl)
        scale_row.add_suffix(scale_ctrl)
        mirror_group.add(scale_row)

        self._inject_header_row = Adw.SwitchRow()
        self._inject_header_row.set_title("Inject Shadow Header")
        self._inject_header_row.set_subtitle("Tag mirrored requests with X-Shadow-Permitted: true")
        self._inject_header_row.set_active(True)
        mirror_group.add(self._inject_header_row)

        self._strip_auth_row = Adw.SwitchRow()
        self._strip_auth_row.set_title("Strip Authentication Headers")
        self._strip_auth_row.set_subtitle("Record strip-auth intent on the ShadowPolicy CRD")
        self._strip_auth_row.set_active(True)
        mirror_group.add(self._strip_auth_row)

        self._cb_row = Adw.SpinRow.new_with_range(1, 100, 1)
        self._cb_row.set_title("Circuit Breaker Threshold (%)")
        self._cb_row.set_subtitle("Auto-zero mirroring when shadow 5xx error rate exceeds this value")
        self._cb_row.set_value(20)
        mirror_group.add(self._cb_row)

        root.append(mirror_group)

        # Action bar
        action_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        self._preflight_btn = Gtk.Button(label="Pre-Flight Check")
        self._preflight_btn.connect("clicked", lambda _b: self._run_preflight())

        self._preflight_spinner = Gtk.Spinner()
        self._preflight_spinner.set_visible(False)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)

        self._create_only_btn = Gtk.Button(label="Create Only")
        self._create_only_btn.set_tooltip_text("Save session as INITIALIZED without activating it yet")
        self._create_only_btn.connect("clicked", lambda _b: self._run_create(apply_after=False))

        self._create_apply_btn = Gtk.Button(label="Create & Apply Session")
        self._create_apply_btn.add_css_class("shadowcast-primary-btn")
        self._create_apply_btn.connect("clicked", lambda _b: self._run_create(apply_after=True))

        self._submit_spinner = Gtk.Spinner()
        self._submit_spinner.set_visible(False)

        action_bar.append(self._preflight_btn)
        action_bar.append(self._preflight_spinner)
        action_bar.append(spacer)
        action_bar.append(self._submit_spinner)
        action_bar.append(self._create_only_btn)
        action_bar.append(self._create_apply_btn)
        root.append(action_bar)

        # Feedback / validation result banner
        self._feedback_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._feedback_box.set_visible(False)
        self._feedback_label = Gtk.Label(xalign=0, wrap=True)
        self._feedback_label.set_selectable(True)
        self._feedback_box.append(self._feedback_label)
        root.append(self._feedback_box)

        # Pre-flight results grid
        self._preflight_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._preflight_card.add_css_class("shadowcast-card")
        self._preflight_card.set_visible(False)

        pf_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        pf_title = Gtk.Label(label="Pre-Flight Validation Results", xalign=0)
        pf_title.add_css_class("shadowcast-section-title")
        pf_title.set_hexpand(True)
        self._pf_overall_badge = StatusBadge("PENDING")
        pf_header.append(pf_title)
        pf_header.append(self._pf_overall_badge)
        self._preflight_card.append(pf_header)

        pf_cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        pf_cols.set_homogeneous(True)
        self._pri_result = self._build_probe_card("Primary (Baseline)", "shadowcast-kpi-primary", "shadowcast-accent-primary")
        self._shad_result = self._build_probe_card("Shadow (Candidate)", "shadowcast-kpi-shadow", "shadowcast-accent-shadow")
        pf_cols.append(self._pri_result["box"])
        pf_cols.append(self._shad_result["box"])
        self._preflight_card.append(pf_cols)

        root.append(self._preflight_card)

        clamp.set_child(root)
        scroll.set_child(clamp)
        self.append(scroll)

    def _build_probe_card(self, title: str, accent_cls: str, top_accent: str = "") -> dict[str, Any]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        box.add_css_class("shadowcast-metric-card")
        if top_accent:
            box.add_css_class(top_accent)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl = Gtk.Label(label=title, xalign=0)
        lbl.add_css_class("shadowcast-section-title")
        lbl.add_css_class(accent_cls)
        lbl.set_hexpand(True)
        badge = StatusBadge("UNKNOWN")
        top.append(lbl)
        top.append(badge)
        box.append(top)

        def _row(k: str) -> Gtk.Label:
            r = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            kl = Gtk.Label(label=k, xalign=0)
            kl.add_css_class("shadowcast-label-muted")
            kl.set_hexpand(True)
            vl = Gtk.Label(label="—", xalign=1)
            vl.add_css_class("shadowcast-mono")
            vl.set_selectable(True)
            r.append(kl)
            r.append(vl)
            box.append(r)
            return vl

        status_lbl = _row("HTTP Status")
        latency_lbl = _row("Latency")
        ip_lbl = _row("Resolved IP")

        err_lbl = Gtk.Label(xalign=0, wrap=True)
        err_lbl.add_css_class("shadowcast-kpi-error")
        err_lbl.set_visible(False)
        box.append(err_lbl)

        return {
            "box": box,
            "badge": badge,
            "status": status_lbl,
            "latency": latency_lbl,
            "ip": ip_lbl,
            "error": err_lbl,
        }

    # ------------------------------------------------------------------
    # Dynamic cluster services helper
    # ------------------------------------------------------------------

    def set_default_workspace(self, workspace: str) -> None:
        if not self._workspace_row.get_text().strip():
            self._workspace_row.set_text(workspace or "default")

    def set_cluster_services(self, services: list[dict[str, Any]]) -> None:
        self._cluster_services = list(services)
        for w in self._services_rows:
            self._services_expander.remove(w)
        self._services_rows.clear()

        if not self._cluster_services:
            row = Adw.ActionRow()
            row.set_use_markup(False)
            row.set_title("No Kubernetes services discovered")
            row.set_subtitle("Connect the backend to a cluster or enter public HTTP/HTTPS URLs manually.")
            self._services_expander.add_row(row)
            self._services_rows.append(row)
            self._services_expander.set_subtitle("0 cluster services available")
            return

        self._services_expander.set_subtitle(
            f"{len(self._cluster_services)} cluster services discovered — click to quick-fill"
        )
        for svc in self._cluster_services:
            name = str(svc.get("name", ""))
            ns = str(svc.get("namespace", "default"))
            internal_url = str(svc.get("internal_url", ""))
            if not internal_url:
                continue
            row = Adw.ActionRow()
            row.set_use_markup(False)
            row.set_title(f"{name} ({ns})")
            row.set_subtitle(internal_url)

            use_pri = Gtk.Button(label="Use Primary")
            use_pri.add_css_class("shadowcast-btn-use-primary")
            use_pri.set_valign(Gtk.Align.CENTER)
            use_pri.connect("clicked", lambda _b, u=internal_url: self._primary_row.set_text(u))

            use_shad = Gtk.Button(label="Use Shadow")
            use_shad.add_css_class("shadowcast-btn-use-shadow")
            use_shad.set_valign(Gtk.Align.CENTER)
            use_shad.connect("clicked", lambda _b, u=internal_url: self._shadow_row.set_text(u))

            row.add_suffix(use_pri)
            row.add_suffix(use_shad)
            self._services_expander.add_row(row)
            self._services_rows.append(row)

    # ------------------------------------------------------------------
    # Validation & submission
    # ------------------------------------------------------------------

    def _on_urls_modified(self) -> None:
        current = (self._primary_row.get_text().strip(), self._shadow_row.get_text().strip())
        if self._preflight_urls != current:
            self._preflight_valid = False

    def _show_feedback(self, message: str, variant: str = "error") -> None:
        for cls in ("shadowcast-callout-error", "shadowcast-callout-ok", "shadowcast-callout-warn"):
            self._feedback_box.remove_css_class(cls)
        self._feedback_box.add_css_class(f"shadowcast-callout-{variant}")
        self._feedback_label.set_text(message)
        self._feedback_box.set_visible(True)

    def _hide_feedback(self) -> None:
        self._feedback_box.set_visible(False)

    def _set_busy_controls(self) -> None:
        can_act = not self._submitting
        self._preflight_btn.set_sensitive((not self._preflight_busy) and can_act)
        self._create_only_btn.set_sensitive(can_act)
        self._create_apply_btn.set_sensitive(can_act)
        self._preflight_spinner.set_visible(self._preflight_busy)
        if self._preflight_busy:
            self._preflight_spinner.start()
        else:
            self._preflight_spinner.stop()
        self._submit_spinner.set_visible(self._submitting)
        if self._submitting:
            self._submit_spinner.start()
        else:
            self._submit_spinner.stop()

    def _read_and_check_basic_fields(self, *, require_name: bool) -> dict[str, Any] | None:
        name = self._name_row.get_text().strip()
        workspace = self._workspace_row.get_text().strip() or self._client.config.default_workspace or "default"
        primary_url = self._primary_row.get_text().strip()
        shadow_url = self._shadow_row.get_text().strip()

        if require_name and not name:
            self._show_feedback("Please enter a session name before creating the session.", "error")
            return None
        if not primary_url or not shadow_url:
            self._show_feedback("Both Primary Service URL and Shadow Service URL are required.", "error")
            return None

        return {
            "name": name,
            "workspace": workspace,
            "primary_url": primary_url,
            "shadow_url": shadow_url,
            "mirror_percentage": int(round(self._mirror_scale.get_value())),
            "inject_shadow_header": bool(self._inject_header_row.get_active()),
            "strip_auth_headers": bool(self._strip_auth_row.get_active()),
            "circuit_breaker_threshold": round(float(self._cb_row.get_value()) / 100.0, 2),
        }

    def _update_probe_card(self, target: dict[str, Any], data: dict[str, Any]) -> None:
        reachable = bool(data.get("reachable"))
        status_code = data.get("status_code", 0)
        latency = data.get("latency_ms", 0)
        resolved_ip = str(data.get("resolved_ip") or "—")
        err = data.get("error")

        target["badge"].set_status("REACHABLE" if reachable else "UNREACHABLE")
        target["status"].set_text(str(status_code) if status_code else "—")
        target["latency"].set_text(f"{latency} ms" if latency is not None else "—")
        target["ip"].set_text(resolved_ip)
        if err:
            target["error"].set_text(str(err))
            target["error"].set_visible(True)
        else:
            target["error"].set_visible(False)

    def _run_preflight(self) -> None:
        if self._preflight_busy or self._submitting:
            return
        fields = self._read_and_check_basic_fields(require_name=False)
        if fields is None:
            return

        pri_url = fields["primary_url"]
        shad_url = fields["shadow_url"]
        self._hide_feedback()
        self._preflight_busy = True
        self._set_busy_controls()

        def _ok(res: dict[str, Any]) -> None:
            self._preflight_urls = (pri_url, shad_url)
            valid = bool(res.get("valid"))
            self._preflight_valid = valid
            self._preflight_card.set_visible(True)
            self._pf_overall_badge.set_status("PASS" if valid else "FAILED", css_variant="shadowcast-badge-active" if valid else "shadowcast-badge-error")
            self._update_probe_card(self._pri_result, res.get("primary_check") or {})
            self._update_probe_card(self._shad_result, res.get("shadow_check") or {})
            if valid:
                self._show_feedback("Pre-flight checks passed for both Primary and Shadow targets.", "ok")
            else:
                self._show_feedback(
                    "One or both targets failed reachability checks. Review the details below before applying.",
                    "warn",
                )

        def _err(exc: BaseException) -> None:
            self._preflight_valid = False
            self._preflight_card.set_visible(False)
            self._show_feedback(f"Pre-flight check rejected: {exc}", "error")

        self._runner.submit(
            lambda: self._client.preflight(pri_url, shad_url),
            on_success=_ok,
            on_error=_err,
            on_finally=self._finish_preflight,
            key="preflight",
        )

    def _finish_preflight(self) -> None:
        self._preflight_busy = False
        self._set_busy_controls()

    def _run_create(self, *, apply_after: bool) -> None:
        if self._submitting:
            return
        fields = self._read_and_check_basic_fields(require_name=True)
        if fields is None:
            return

        self._hide_feedback()
        self._submitting = True
        self._set_busy_controls()

        def _worker() -> dict[str, Any]:
            created = self._client.create_session(**fields)
            if not apply_after:
                return {"session": created, "apply_error": None}
            sid = str(created.get("id", ""))
            try:
                applied = self._client.apply_session(sid)
                return {"session": applied, "apply_error": None}
            except BaseException as exc:  # noqa: BLE001
                return {"session": created, "apply_error": str(exc)}

        def _ok(outcome: dict[str, Any]) -> None:
            sess = outcome["session"]
            apply_err = outcome["apply_error"]
            sid = str(sess.get("id", ""))
            self._name_row.set_text("")
            self._on_session_created(sess)

            if apply_err:
                self._show_feedback(
                    f"Session {sid} was created as INITIALIZED, but applying it failed: {apply_err}. "
                    "Retry Apply from the Sessions & Control page to avoid creating a duplicate.",
                    "warn",
                )
                self._on_toast(f"Created {sid}, but Apply failed.")
                return

            if apply_after:
                self._show_feedback(
                    f"Session {sid} created and activated ({sess.get('mirror_percentage', 0)}% mirrored).",
                    "ok",
                )
                self._on_toast(f"Session {sid} is now ACTIVE.")
            else:
                self._show_feedback(
                    f"Session {sid} created in INITIALIZED state. Apply it from Sessions & Control when ready.",
                    "ok",
                )
                self._on_toast(f"Created session {sid}.")
            self._on_go_sessions()

        def _err(exc: BaseException) -> None:
            self._show_feedback(f"Could not create session: {exc}", "error")

        self._runner.submit(
            _worker,
            on_success=_ok,
            on_error=_err,
            on_finally=self._finish_submit,
            key="create_session",
        )

    def _finish_submit(self) -> None:
        self._submitting = False
        self._set_busy_controls()
