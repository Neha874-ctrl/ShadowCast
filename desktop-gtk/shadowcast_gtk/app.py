"""GTK4 + Libadwaita application entry point for ShadowCast Cockpit."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, Gtk

from . import APP_ID, APP_NAME
from .window import ShadowCastWindow


def _load_css() -> None:
    css_path = Path(__file__).resolve().parent / "styles" / "style.css"
    if not css_path.exists():
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(css_path))
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )


def _register_app_icons() -> None:
    icons_dir = Path(__file__).resolve().parent / "assets" / "icons"
    display = Gdk.Display.get_default()
    if display is not None and icons_dir.exists():
        icon_theme = Gtk.IconTheme.get_for_display(display)
        icon_theme.add_search_path(str(icons_dir))
    Gtk.Window.set_default_icon_name(APP_ID)


class ShadowCastApplication(Adw.Application):
    """Native GNOME/Libadwaita application shell."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._window: ShadowCastWindow | None = None

    def do_startup(self) -> None:  # noqa: N802 - GTK virtual method
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        _register_app_icons()
        _load_css()

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda _a, _p: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Primary>q"])

    def do_activate(self) -> None:  # noqa: N802 - GTK virtual method
        if self._window is None:
            self._window = ShadowCastWindow(self)
        self._window.set_title(APP_NAME)
        self._window.present()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Never let httpx emit full URLs/headers at INFO level
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    app = ShadowCastApplication()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
