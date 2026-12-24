"""Controller look sensitivity scaling and the optional Deadzone mod bridge."""
from __future__ import annotations

import re
import sys
from typing import Any

from unrealsdk.hooks import Type
from unrealsdk.unreal import WeakPointer

from .core_hooks import HookGroup, find_function, object_address, require_obj_prop

UNSCALED = (1.0, 1.0)


class LookController:
    """Scales controller look input with one hook, installed only while a factor differs from 1.00.

    `WillowPlayerInput:PreProcessInput` runs once per input frame and applies the game's own controller
    sensitivity. When it returns, `aTurn`/`aLookUp` hold only stick input; the mouse is added later, by
    `PIPostAdjustInput`, followed by aim assist. The engine refills both fields from the sticks before
    the next frame, so there is nothing to restore afterwards.
    """

    _TAG = 'look-scale'

    def __init__(self, hooks: HookGroup, get_sensitivities, get_context, is_blocked, warn) -> None:
        self.hooks = hooks
        self._get_sensitivities = get_sensitivities
        self._get_context = get_context
        self._is_blocked = is_blocked
        self.warn = warn
        self._factors: dict[str, tuple[float, float]] | None = None
        self._zoom_schemas: dict[int, tuple[WeakPointer, int]] = {}
        self._pc_addr = 0
        self._validated = False

    @property
    def is_scaling(self) -> bool:
        return self.hooks.has_tag(self._TAG)

    def reset_state(self) -> None:
        self.hooks.remove_tags(self._TAG)
        self._pc_addr = 0
        self._validated = False
        self._zoom_schemas.clear()

    def invalidate_values(self) -> None:
        self._factors = None

    def factors(self) -> dict[str, tuple[float, float]]:
        """Return {'hip' | 'ads' | 'vehicle': (horizontal, vertical)}."""
        if self._factors is None:
            values = {name: float(option.value) for name, option in self._get_sensitivities().items()}
            self._factors = {p: (values[p + '_x'], values[p + '_y']) for p in ('hip', 'ads', 'vehicle')}
        return self._factors

    def needs_scaling(self, context: str) -> bool:
        factors = self.factors()
        if context == 'vehicle':
            return factors['vehicle'] != UNSCALED
        return factors['hip'] != UNSCALED or factors['ads'] != UNSCALED

    def configure(self, pc: Any = None) -> None:
        """Install or remove the look input hook for the current player, context and sensitivities."""
        pi = getattr(pc, 'PlayerInput', None)
        if pi is None or not self.needs_scaling(self._get_context(pc)):
            self.hooks.remove_tags(self._TAG)
            return
        if not self._validated:
            require_obj_prop(pi, 'aTurn', 'FloatProperty')
            require_obj_prop(pi, 'aLookUp', 'FloatProperty')
            require_obj_prop(pi, 'RawJoyLookRight', 'FloatProperty')
            require_obj_prop(pi, 'RawJoyLookUp', 'FloatProperty')
            self._validated = True
        self._pc_addr = object_address(pc) or 0
        if not self.is_scaling:
            path = find_function(pi, 'PreProcessInput')._path_name()
            self.hooks.register(path, Type.POST, self._TAG, self.on_look_input)

    def on_look_input(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        # Nonzero only while a stick is moved; the mouse and vehicle auto-centring never set these.
        turn, look = obj.RawJoyLookRight, obj.RawJoyLookUp
        if not turn and not look:
            return
        pc = obj.Outer
        if pc._get_address() != self._pc_addr:
            return
        pawn = pc.Pawn
        if self._is_blocked(pc, pawn):
            return
        turn_factor, look_factor = self._active_factors(self._get_context(pc), pawn)
        if turn and turn_factor != 1.0:
            obj.aTurn *= turn_factor
        if look and look_factor != 1.0:
            obj.aLookUp *= look_factor

    def _active_factors(self, context: str, pawn: Any) -> tuple[float, float]:
        factors = self.factors()
        if context == 'vehicle':
            return factors['vehicle']
        hip, ads = factors['hip'], factors['ads']
        if hip == ads:
            return hip
        zoomed = self._is_zoomed(pawn)
        if zoomed is None:
            # The weapon hides its zoom state: never apply hip factors to a possible ADS frame.
            return hip if ads == UNSCALED else UNSCALED
        return ads if zoomed else hip

    def _is_zoomed(self, pawn: Any) -> bool | None:
        weapon = getattr(pawn, 'Weapon', None)
        if weapon is None:
            return False
        try:
            cls = weapon.Class
            address = cls._get_address()
            schema = self._zoom_schemas.get(address)
            if schema is None or schema[0]() is None:
                schema = (WeakPointer(cls), self._zoomed_state(cls))
                if len(self._zoom_schemas) >= 32:
                    self._zoom_schemas.clear()
                self._zoom_schemas[address] = schema
            return int(weapon.ZoomState) == schema[1]
        except (AttributeError, ValueError):
            self.warn('zoom_unknown', 'ADS state unverified; ADS look controls omitted')
            return None

    @staticmethod
    def _zoomed_state(cls: Any) -> int:
        members = cls._find_prop('ZoomState').Enum._as_py().__members__
        settled = [
            name for name in members
            if re.sub(r'[^a-z]', '', name.lower()).endswith(('zoomed', 'zoomedin'))
            and not re.search(r'unzoom|not.?zoom|zoom.*out', name, re.I)
        ]
        if len(settled) != 1:
            raise ValueError(f'unknown settled ADS enum {list(members)}')
        return int(members[settled[0]])

    # -- Controller Deadzone bridge -------------------------------------------------------------

    @staticmethod
    def _deadzone() -> Any:
        """Return the Controller Deadzone module while that mod is enabled."""
        module = sys.modules.get('ControllerDeadzone')
        return module if module is not None and getattr(getattr(module, 'mod', None), 'is_enabled', False) else None

    def notify_input_rebuilt(self, pc: Any | None, pi: Any | None) -> None:
        notify = getattr(self._deadzone(), 'notify_input_rebuilt', None)
        if callable(notify):
            notify(pc, pi)

    def notify_input_rebuild_failed(self, pc: Any | None, pi: Any | None) -> None:
        deadzone = self._deadzone()
        if deadzone is None:
            return
        suspend = getattr(deadzone, 'notify_input_rebuild_failed', None)
        if not callable(suspend):
            self.warn('deadzone_rebuild_failed',
                      'Installed Deadzone lacks partial-rebuild suspension; restart game after failure')
        elif suspend(pc, pi) is False:
            self.warn('deadzone_rebuild_failed', 'Deadzone could not suspend a partial native rebuild')
