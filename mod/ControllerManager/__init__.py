"""Per-player controller layouts, look sensitivity, and shortcuts for other SDK mods.

    settings     saved options and the edits made to them
    runtime      everything that happens during gameplay
    menu         the options page, usable even while the runtime is stopped
"""
from __future__ import annotations

from collections.abc import Iterator

from mods_base import SETTINGS_DIR, BaseOption, Mod, build_mod

from .core_hooks import Reporter
from .menu import Menu
from .runtime import Runtime
from .settings import Settings, migrate_settings

_report = Reporter()
_settings = Settings(_report.warn)
_runtime = Runtime(_settings, _report)
_menu = _runtime.menu = Menu(_settings, _runtime, _report)


class ControllerManagerMod(Mod):
    def load_settings(self) -> None:
        _runtime.mod = self
        if _settings.load(self.settings_file, lambda: _runtime.should_enable) and self.auto_enable:
            self.enable()

    def save_settings(self) -> None:
        _settings.save()

    def iter_display_options(self) -> Iterator[BaseOption]:
        yield from _menu.options()


_menu.panel.install_ui_hooks()
migrate_settings(SETTINGS_DIR, _report.warn)
mod = build_mod(
    cls=ControllerManagerMod,
    settings_file=SETTINGS_DIR / 'ControllerManager.json',
    options=_settings.options,
    on_enable=_runtime.enable,
    on_disable=_runtime.disable,
)
