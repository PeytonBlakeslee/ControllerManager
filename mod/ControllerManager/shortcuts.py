"""Controller Manager SDK action catalog, persistent shortcut schema, and fast-path dispatcher."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mods_base import EInputEvent
from unrealsdk.hooks import Block

from .core_hooks import same_native
from .layout import SHORT

SCHEMA = 1
BUTTON_NAMES = frozenset(SHORT.values())
MODIFIERS = frozenset(('Start', 'Back'))

PHYSICAL: dict[str, str] = {key.casefold(): label for key, label in SHORT.items()}
PHYSICAL.update({
    'xboxtypes_leftthumb': 'LS',
    'xboxtypes_rightthumb': 'RS',
    'xboxtypes_start': 'Start',
    'xboxtypes_back': 'Back',
})


def button_name(key: Any) -> str | None:
    return PHYSICAL.get(str(key).casefold())


@dataclass(frozen=True)
class Action:
    key: str
    mod_label: str
    label: str
    description: str
    mod: object
    binding: object
    identifier: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'identifier', _binding_identifier(self.binding).casefold())

    @property
    def owner_key(self) -> str:
        return self.key.removesuffix('#' + self.identifier)


@dataclass(frozen=True)
class Shortcut:
    button: str
    modifier: str | None = None

    def __post_init__(self) -> None:
        if (not isinstance(self.button, str)
                or (self.modifier is not None and not isinstance(self.modifier, str))
                or self.button not in BUTTON_NAMES
                or self.modifier not in (None, *MODIFIERS)):
            raise ValueError('A controller shortcut is one button, optionally held with Start/Back')

    def describe(self) -> str:
        return ((self.modifier + ' + ') if self.modifier else '') + self.button

    def to_json(self) -> dict[str, str | None]:
        return {'button': self.button, 'modifier': self.modifier}

    @classmethod
    def from_json(cls, raw: Any) -> Shortcut:
        if not isinstance(raw, dict) or set(raw) != {'button', 'modifier'}:
            raise ValueError('Invalid shortcut format')
        return cls(raw['button'], raw['modifier'])


def identity(mod: Any) -> str:
    """Stable SDK settings basename first; author+name fallback without Path allocations."""
    settings = getattr(mod, 'settings_file', None)
    if settings:
        raw = str(settings).rstrip('/\\')
        slash = max(raw.rfind('/'), raw.rfind('\\'))
        name = raw[slash + 1:] if slash >= 0 else raw
        if name:
            return 'settings/' + name.casefold()
    author = str(getattr(mod, 'author', '')).strip().casefold()
    name = str(getattr(mod, 'name', '')).strip().casefold()
    return 'name/' + author + '/' + name


def _binding_identifier(binding: Any) -> str:
    return str(getattr(binding, 'identifier', '')).strip()


def _public_binding(binding: Any) -> bool:
    return (not getattr(binding, 'is_hidden', False)
            and getattr(binding, 'is_rebindable', True))


def discover(mods, our_mod) -> tuple[tuple[Action, ...], tuple[str, ...]]:
    """Discover public rebindable SDK actions, quarantining any ambiguous keys."""
    found: list[Action] = []
    seen: set[str] = set()
    collisions: set[str] = set()
    for mod in mods:
        if mod is our_mod:
            continue
        ident = identity(mod)
        for kb in getattr(mod, 'keybinds', ()) or ():
            if not _public_binding(kb):
                continue
            action_id = _binding_identifier(kb)
            if not action_id:
                continue
            key = ident + '#' + action_id.casefold()
            if key in seen:
                collisions.add(key)
                continue
            seen.add(key)
            found.append(Action(
                key,
                str(getattr(mod, 'name', ident)),
                str(getattr(kb, 'display_name', action_id)),
                str(getattr(kb, 'description', '')),
                mod,
                kb,
            ))
    return (
        tuple(action for action in found if action.key not in collisions),
        tuple(sorted(collisions)),
    )


class Assignments:
    def __init__(self, serialized=None) -> None:
        serialized = {} if serialized is None else serialized
        if not isinstance(serialized, dict):
            raise ValueError('Invalid saved shortcuts')
        ver = serialized.get('schema', SCHEMA)
        if type(ver) is not int or ver != SCHEMA:
            raise ValueError(f'Unsupported shortcut schema: {ver}')
        data = serialized.get('bindings', {})
        if not isinstance(data, dict) or len(data) > 1000:
            raise ValueError('Invalid shortcut entries')
        self.saved: dict[str, Shortcut] = {}
        self.rejected = 0
        for key, record in data.items():
            if not isinstance(key, str) or '#' not in key or len(key) > 500:
                self.rejected += 1
                continue
            try:
                self.saved[key] = Shortcut.from_json(record)
            except (TypeError, ValueError):
                self.rejected += 1

    def for_key(self, key: str) -> Shortcut | None:
        return self.saved.get(key)

    def assign(self, key: str, shortcut: Shortcut | None, swap: bool) -> dict[str, Shortcut | None]:
        """Set or clear one action's shortcut. The newest assignment always wins its buttons.

        Returns the actions which were using them. With `swap`, the first takes over the shortcut
        that `key` just gave up; any others become unassigned.
        """
        if not isinstance(key, str) or '#' not in key or len(key) > 500:
            raise ValueError('Invalid SDK action identity')
        if shortcut is None:
            self.saved.pop(key, None)
            return {}
        if key not in self.saved and len(self.saved) >= 1000:
            raise ValueError('Too many SDK action shortcuts (maximum 1000)')
        spare = self.saved.get(key) if swap else None
        if spare == shortcut:
            spare = None
        displaced: dict[str, Shortcut | None] = {}
        for other in [k for k, held in self.saved.items() if k != key and held == shortcut]:
            displaced[other] = spare
            if spare is None:
                del self.saved[other]
            else:
                self.saved[other] = spare
                spare = None
        self.saved[key] = shortcut
        return displaced

    def clear(self, owner: str | None = None) -> None:
        """Forget every shortcut, or only those which unambiguously belong to one mod."""
        for key in tuple(self.saved):
            namespace, _, identifier = key.partition('#')
            if owner is None or (namespace == owner and '#' not in identifier):
                del self.saved[key]

    def json(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA,
            'bindings': {key: binding.to_json() for key, binding in sorted(self.saved.items())},
        }


class CaptureState:
    """Independent, event-driven, two-stage controller shortcut capture."""

    def __init__(self) -> None:
        self.stage = 'modifier'
        self.modifier: str | None = None
        self.done = False
        self.value: Shortcut | None = None

    def press(self, physical: str) -> str:
        if self.done:
            return 'finished'
        if physical == 'Escape':
            self.done = True
            return 'cancel'
        if self.stage == 'modifier':
            if physical == 'Y':
                self.done = True
                return 'clear'
            if physical in MODIFIERS:
                self.modifier = physical
            elif physical == 'X':
                self.modifier = None
            else:
                self.done = True
                return 'cancel'
            self.stage = 'button'
            return 'next'
        if physical not in BUTTON_NAMES:
            self.done = True
            return 'cancel'
        self.value = Shortcut(physical, self.modifier)
        self.done = True
        return 'save'


@dataclass(frozen=True)
class _HeldShortcut:
    action: Action
    callback: Callable
    event_filter: EInputEvent | None


class ShortcutDispatcher:
    """O(1)-lookup controller shortcut dispatcher with press/repeat/release lifecycle."""

    def __init__(self, warn) -> None:
        self.warn = warn
        self.lookup: dict[tuple[str, str | None], Action] = {}
        self.bound_buttons: frozenset[str] = frozenset()
        self._route_signature = None
        self.modifier_actions: dict[str, tuple[Action, ...]] = {'Start': (), 'Back': ()}
        self.modifiers: dict[str, bool] = {}
        self.active: dict[str, _HeldShortcut] = {}
        self.draining: set[str] = set()
        self._input_owner = None
        self._tap_pc = None

    def current_binding(self, action: Action) -> Any:
        """Verify the action's live binding directly on action.mod without scanning all mods."""
        owner = action.mod
        target_id = action.identifier
        if not target_id:
            return None
        match = None
        for binding in getattr(owner, 'keybinds', ()) or ():
            if not _public_binding(binding) or _binding_identifier(binding).casefold() != target_id:
                continue
            if match is not None:
                self.warn('sdk_live_duplicate:' + action.key,
                          'Ambiguous SDK shortcut suppressed: ' + action.key)
                return None
            match = binding
        if match is None:
            return None
        return match if callable(getattr(match, 'callback', None)) else None

    def _enabled_binding(self, action: Action | None) -> Any:
        if action is None:
            return None
        binding = self.current_binding(action)
        return binding if binding is not None and binding.is_enabled else None

    def _still_current(self, hold: _HeldShortcut) -> bool:
        binding = self._enabled_binding(hold.action)
        return (binding is not None and binding.callback is hold.callback
                and binding.event_filter == hold.event_filter)

    def configure(self, actions, assignments: Assignments) -> None:
        lookup: dict[tuple[str, str | None], Action] = {}
        for action in actions:
            shortcut = assignments.for_key(action.key)
            if shortcut is not None:
                pair = (shortcut.button, shortcut.modifier)
                previous = lookup.setdefault(pair, action)
                if previous is not action:
                    self.warn(
                        'sdk_saved_conflict:' + action.key,
                        shortcut.describe() + ' is also assigned to '
                        + previous.mod_label + ' / ' + previous.label,
                    )

        signature = {
            pair: (
                action.key,
                id(action.mod),
                id(action.binding),
                id(getattr(action.binding, 'callback', None)),
                getattr(action.binding, 'event_filter', None),
                bool(getattr(action.binding, 'is_enabled', False)),
                bool(_public_binding(action.binding)),
            )
            for pair, action in lookup.items()
        }
        if signature == self._route_signature:
            return
        self.lookup = lookup
        self.bound_buttons = frozenset(button for button, _ in lookup)
        self._route_signature = signature
        self.modifier_actions = {
            modifier: tuple(action for (_, assigned), action in lookup.items() if assigned == modifier)
            for modifier in ('Start', 'Back')
        }
        self.cancel()

    def _fire(self, hold: _HeldShortcut, event: EInputEvent) -> None:
        try:
            if hold.event_filter is None:
                hold.callback(event)
            elif hold.event_filter == event:
                hold.callback()
        except Exception as exc:
            action = hold.action
            self.warn('sdk_callback:' + action.key,
                      action.mod_label + ' / ' + action.label + ': ' + str(exc))

    def cancel(self) -> None:
        self.draining.update(self.modifiers)
        self.draining.update(self.active)
        active = tuple(self.active.values())
        self.active.clear()
        self.modifiers.clear()
        for hold in active:
            if hold.event_filter is None:
                self._fire(hold, EInputEvent.IE_Released)

    def reset_owner(self) -> None:
        self._input_owner = None

    @property
    def needs_input(self) -> bool:
        """Whether physical button events can currently matter to any shortcut."""
        return bool(self.lookup or self.active or self.modifiers or self.draining)

    def _replay_tap(self, modifier: str) -> None:
        pc = self._tap_pc
        if pc is None:
            return
        if modifier == 'Start':
            pc.ShowPauseMenu()
        else:
            pc.ShowStatusMenu()

    def handle_physical_input(self, obj: Any, args: Any, get_pc_fn, is_ready_fn) -> Any:
        """Fast-path ViewportClient:InputKey PRE handler with zero idle UE3 calls."""
        if not self.needs_input:
            return None
        physical = button_name(args.Key)
        event = args.EventType
        if physical is None:
            if (event == EInputEvent.IE_Pressed
                    and not bool(getattr(args, 'bGamepad', False))
                    and (self.active or self.modifiers)):
                pc = get_pc_fn()
                if pc is None:
                    self.cancel()
                    self._input_owner = None
                    return None
                player = getattr(pc, 'Player', None)
                if same_native(obj, getattr(player, 'ViewportClient', None)):
                    self.cancel()
            return None
        if not (self.active or self.modifiers or self.draining):
            if event != EInputEvent.IE_Pressed:
                return None
            if physical in MODIFIERS:
                if not self.modifier_actions[physical]:
                    return None
            elif physical not in self.bound_buttons:
                return None
        pc = get_pc_fn()
        if pc is None:
            self.cancel()
            self._input_owner = None
            return None
        player = getattr(pc, 'Player', None)
        if not same_native(obj, getattr(player, 'ViewportClient', None)):
            return None
        getter = getattr(pc, 'GetMyControllerId', None)
        local_id = getter() if callable(getter) else getattr(player, 'ControllerId', None)
        if local_id is not None and int(args.ControllerId) != int(local_id):
            return None
        pi = pc.PlayerInput
        owner = (pc._get_address(), pi._get_address() if pi is not None else None)
        owner_changed = owner != self._input_owner
        if owner_changed:
            self.cancel()
            self._input_owner = owner
            pi = pc.PlayerInput
        ready = is_ready_fn(pc, pi)
        self._tap_pc = pc
        try:
            if self.input(physical, event, ready, self._replay_tap):
                return (Block, True)
        finally:
            self._tap_pc = None
        return None

    def input(self, button: str, event: EInputEvent, ready: bool, tap: Callable[[str], None]) -> bool:
        if button in self.draining:
            if event == EInputEvent.IE_Pressed:
                self.draining.discard(button)
            else:
                if event == EInputEvent.IE_Released:
                    self.draining.discard(button)
                return True
        if not ready:
            if self.active or self.modifiers:
                self.cancel()
                return self.input(button, event, False, tap)
            return False
        if button in MODIFIERS:
            if event == EInputEvent.IE_Pressed:
                if button in self.modifiers:
                    return True
                used = any(self._enabled_binding(action) is not None
                           for action in self.modifier_actions[button])
                if not used:
                    return False
                if self.modifiers:
                    # Dual-modifier (Start + Back): suppress taps on both and block unmodified fallthrough.
                    for held_mod in self.modifiers:
                        self.modifiers[held_mod] = True
                    self.modifiers[button] = True
                else:
                    self.modifiers[button] = False
                return True
            if button in self.modifiers:
                if event == EInputEvent.IE_Released:
                    consumed = self.modifiers.pop(button)
                    if not consumed:
                        tap(button)
                return True
            return False
        if button in self.active:
            hold = self.active[button]
            if event == EInputEvent.IE_Released:
                self.active.pop(button)
                if (hold.event_filter is None
                        or (hold.event_filter == event and self._still_current(hold))):
                    self._fire(hold, event)
            elif (event == EInputEvent.IE_Repeat
                  and hold.event_filter in (None, event) and self._still_current(hold)):
                self._fire(hold, event)
            return True
        if event != EInputEvent.IE_Pressed:
            return False
        if len(self.modifiers) >= 2:
            return False
        modifier = next(iter(self.modifiers)) if len(self.modifiers) == 1 else None
        action = self.lookup.get((button, modifier)) if modifier else None
        binding = self._enabled_binding(action)
        if binding is None and modifier is None:
            action = self.lookup.get((button, None))
            binding = self._enabled_binding(action)
        elif binding is None and modifier is not None:
            # Single modifier held, but no valid (button, modifier) binding: fall back to unmodified.
            modifier = None
            action = self.lookup.get((button, None))
            binding = self._enabled_binding(action)
        if binding is None:
            return False
        hold = _HeldShortcut(action, binding.callback, binding.event_filter)
        self.active[button] = hold
        if modifier is not None:
            self.modifiers[modifier] = True
        self._fire(hold, event)
        return True
