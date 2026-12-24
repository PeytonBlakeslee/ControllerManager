"""Optional adapter which keeps the Controller Binds mod's action lookup in step with our layouts."""
from __future__ import annotations

import copy
import sys
from collections.abc import Mapping

from .layout import KEYS, SHORT, resolve_keys


class ControllerBindsAdapter:
    """Remaps Controller Binds' lookup table while a custom layout is live, and only while we own it."""

    def __init__(self, warn) -> None:
        self.warn = warn
        self.lost = False
        self._module = self._original = self._applied = None
        self._keys: dict[str, str] = {}

    @property
    def applied(self) -> bool:
        return self._applied is not None

    @property
    def awaiting_layout(self) -> bool:
        return self._module is not None and self._applied is None

    @staticmethod
    def _is_running() -> bool | None:
        """Whether Controller Binds is live, or None while it is still importing."""
        root = sys.modules.get('ControllerBinds')
        states = sys.modules.get('ControllerBinds.game_states')
        hook = getattr(states, 'ui_interaction_input_key', None)
        if hook is not None and hasattr(hook, 'get_active_count'):
            return hook.get_active_count() > 0
        if getattr(root, 'mod', None) is not None:
            return bool(root.mod.is_enabled)
        return None if root is not None or 'ControllerBinds.game_commands' in sys.modules else False

    def check(self, native_refresh: bool = False) -> tuple[bool, str]:
        """Return whether layouts may be applied alongside Controller Binds, and why not."""
        if native_refresh:
            self.lost = False
        running = self._is_running()
        if running is None:
            return False, 'Controller Binds is initializing'
        if not running:
            self.restore()
            self._module = None
            self._keys = {}
            return True, ''
        module = sys.modules.get('ControllerBinds.game_commands')
        table = getattr(module, 'controller_commands', None)
        if not isinstance(table, Mapping):
            return False, 'Controller Binds lookup is initializing'
        matched, missing = resolve_keys(table)
        if missing:
            return False, 'Controller Binds missing: ' + ', '.join(SHORT[k] for k in missing)
        if any(not isinstance(table[matched[k]], Mapping) for k in KEYS):
            return False, 'Invalid Controller Binds action lookup'
        if self._module is not None and module is not self._module:
            self.restore()
        if self._applied is not None and not self._matches(table, self._applied):
            if self._matches(table, self._original):
                self._original = self._applied = None
                self.lost = False
            else:
                self.lost = True
        if self.lost:
            return False, 'Controller Binds lookup edited externally; layouts paused'
        self._module = module
        self._keys = matched
        return True, ''

    @staticmethod
    def _matches(table: Mapping, expected: Mapping) -> bool:
        return all(table.get(key) == value for key, value in expected.items())

    def apply(self, mapping: dict[str, str | None], native: dict[str, str]) -> None:
        if self._module is None:
            return
        table = self._module.controller_commands
        keys = self._keys
        if self._original is None:
            self._original = {keys[k]: copy.deepcopy(table[keys[k]]) for k in KEYS}
        applied = {keys[k]: {} for k in KEYS}
        for logical, physical in mapping.items():
            if physical is not None:
                applied[keys[physical]] = copy.deepcopy(self._original[keys[native[logical]]])
        self._applied = applied
        self._module.controller_commands = {**table, **copy.deepcopy(applied)}

    def restore(self) -> None:
        if self._module is not None and self._applied is not None:
            table = self._module.controller_commands
            if self._matches(table, self._applied):
                self._module.controller_commands = {**table, **copy.deepcopy(self._original)}
            elif self._matches(table, self._original):
                self.lost = False
            else:
                self.lost = True
                self.warn('compat_external', 'Controller Binds external edit preserved')
        self._original = self._applied = None
