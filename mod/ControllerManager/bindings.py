"""Own only handler arrays in the local player's verified live button table.

Physical button names/state/map pointers, native configuration and shared input
definitions remain untouched. Changes wait for two released-input boundaries.
"""
from __future__ import annotations

import copy
import math

import unrealsdk
from unrealsdk.hooks import Type
from unrealsdk.unreal import UObject, WeakPointer, WrappedArray, WrappedStruct

from .compat import ControllerBindsAdapter
from .core_hooks import HookGroup, require_prop as require, resolve_function_path, same_native as same
from .layout import KEY_SET, KEYS, SHORT, canonical, solve, validate

_schema_cache: dict[int, tuple[WeakPointer, tuple[str, ...]]] = {}


def clear_schema_cache() -> None:
    _schema_cache.clear()


def schema_names(struct) -> tuple[str, ...]:
    address = struct._get_address()
    cached = _schema_cache.get(address)
    if cached is not None and cached[0]() is not None:
        return cached[1]
    names = tuple(str(p.Name) for p in struct._properties())
    if len(names) > 128:
        raise ValueError('Handler schema exceeds supported bounds')
    if len(_schema_cache) >= 64:
        _schema_cache.clear()
    _schema_cache[address] = (WeakPointer(struct), names)
    return names


def fingerprint(value, depth: int = 0):
    """Compare owned struct contents without comparing mutable button state."""
    if depth > 10:
        raise ValueError('Handler nesting is unsupported')
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, (WrappedArray, list, tuple)):
        if len(value) > 128:
            raise ValueError('Handler array exceeds supported bounds')
        return tuple(fingerprint(v, depth + 1) for v in value)
    if isinstance(value, WrappedStruct):
        return tuple((name, fingerprint(getattr(value, name), depth + 1)) for name in schema_names(value._type))
    if isinstance(value, UObject):
        return ('object', value._get_address())
    raise ValueError(f'Unsupported handler value: {type(value).__name__}')


def _row_matches(actual, expected, original) -> bool:
    if isinstance(expected, frozenset):
        return actual == original or actual in expected
    return actual == expected


def _pending_union(expected, desired, original) -> frozenset:
    base = expected if isinstance(expected, frozenset) else frozenset((expected,))
    return (base | {desired}) - {original}


class BindingRuntime:
    def __init__(self, get_pc, log, warn, input_rebuilt=None, layout_committed=None, input_rebuild_failed=None):
        self.get_pc, self.log, self.warn = get_pc, log, warn
        self.input_rebuilt, self.input_rebuild_failed, self.layout_committed = (
            input_rebuilt, input_rebuild_failed, layout_committed
        )
        self.pc = self.pi = None
        self.ready = self.refresh = self.paused = self.last_enabled = False
        self.issue = 'waiting for a loaded player'
        self.native, self.baseline, self.baseline_fp, self.base_fp, self.applied = {}, {}, {}, {}, {}
        self.released: int | None = None
        self.quiet = self.generation = 0
        self.last_layout = self.config = None
        self.compat = ControllerBindsAdapter(warn)
        self._drain_hooks = HookGroup('ControllerManager')
        self.draining = self.drain_stalled = self.compat_refresh = self.retry = False
        self.drain_failures = 0
        self.drain_issue = ''
        self.base_latent, self.latent_fp, self.latent_applied = [], (), None
        self.layout_cache, self.layout_inputs, self.row_indices = {}, {}, {}
        self._sync_request = self._sync_choices = None
        self.sync_pending = False
        self.pending_keys = tuple(KEYS)
        self.override_active = self._forcing_native = self.native_change_pending = self._native_transition_pending = False
        self.user_preset_index: int | None = None
        self.user_rebindings: list = []

    @property
    def drain_hook(self):
        return self._drain_hooks.ledger[0] if self._drain_hooks.ledger else None

    @property
    def can_retry_restore(self) -> bool:
        return not self.draining and not self._native_transition_pending and self.has_pending_restore

    @property
    def has_pending_restore(self) -> bool:
        return bool(
            self._drain_hooks.ledger
            or self.drain_stalled
            or self.drain_issue
            or self.applied
            or self.latent_applied is not None
            or self.override_active
            or self.compat.applied
        )

    def invalidate_layout(self) -> None:
        self.layout_cache.clear()
        self.layout_inputs.clear()
        self._sync_request = None

    def invalidate_rows(self) -> None:
        self.row_indices.clear()

    def _clear_override_state(self) -> None:
        self.override_active = self.native_change_pending = False
        self.user_preset_index = None
        self.user_rebindings = []

    def _pause_external(self, message: str = 'Live input handlers edited externally; layouts paused until native rebuild or Off/On') -> None:
        self.paused = True
        self.issue = message
        self.warn('binding_external', message)

    def _arm_pending(self, pending: bool, keys: tuple[str, ...]) -> None:
        if pending and (not self.sync_pending or self.pending_keys != keys):
            self.quiet = 0
        self.sync_pending = pending
        self.pending_keys = keys

    def _finish_restore(self, *, recapture: bool) -> None:
        if self.override_active:
            if self.restore_user_native(recapture=recapture) is False and self.override_active:
                raise RuntimeError('Native preset restore still pending')
        else:
            self.restore_owned()

    def _matches_owned(self, current: dict[str, tuple], latent_current) -> bool:
        for key in KEYS:
            orig = self.base_fp[key]
            if not _row_matches(current[key], self.applied.get(key, orig), orig):
                return False
        latent_expected = self.latent_applied if self.latent_applied is not None else self.latent_fp
        return _row_matches(latent_current, latent_expected, self.latent_fp)

    def notify_layout_committed(self, context, mapping, enabled=True) -> None:
        """Notify optional consumers only after the final live mapping is stable."""
        if self.layout_committed is None:
            return
        try:
            snapshot = None if mapping is None else dict(mapping)
            self.layout_committed(context, snapshot, bool(enabled))
        except Exception as exc:
            self.warn('layout_commit_notify', f'Binding-consumer refresh failed safely: {type(exc).__name__}: {exc}')

    def stage_rebase(self) -> None:
        """Finish adopting a native baseline before solving a custom layout against it."""
        self.quiet = 0
        self._sync_request = None
        self._sync_choices = None
        self.sync_pending = True
        self.pending_keys = tuple(KEYS)

    def _run_native_rebuild(self, pc, pi, action_fn) -> None:
        """Execute a native SetupInputDevices rebuild with partial-mutation quarantine."""
        if self._native_transition_pending:
            raise RuntimeError('Native preset transition still unresolved')
        before = (self.current(self.rows()), fingerprint(pi.LatentButtons), self.configuration())
        self._native_transition_pending = True
        self._forcing_native = True
        try:
            with unrealsdk.hooks.prevent_hooking_direct_calls():
                action_fn()
        except Exception:
            try:
                unchanged = (
                    self.current(self.rows()) == before[0]
                    and fingerprint(pi.LatentButtons) == before[1]
                    and self.configuration() == before[2]
                )
            except Exception:
                unchanged = False
            if unchanged:
                self._native_transition_pending = False
            else:
                self.paused = True
                self.warn(
                    'native_override_pending',
                    'Native controller preset rebuild stopped after a possible '
                    'partial change; preserving live input until a new PlayerInput',
                )
                if self.input_rebuild_failed is not None:
                    try:
                        self.input_rebuild_failed(pc, pi)
                    except Exception as notify_exc:
                        self.warn('native_rebuild_failed_notify', f'Deadzone suspension unavailable: {notify_exc}')
            raise
        else:
            self._native_transition_pending = False
        finally:
            self._forcing_native = False
        if self.input_rebuilt is not None:
            try:
                self.input_rebuilt(pc, pi)
            except Exception as exc:
                self.warn('deadzone_rebuild_notify', f'Deadzone rebuild notification failed safely: {exc}')
        self.invalidate_rows()
        clear_schema_cache()

    def rebuild_native_override(self) -> bool:
        """Rebuild fresh factory-Default native input devices, then stage reapply."""
        if self._native_transition_pending or not self.ready or not self.override_active or self.paused:
            return False
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            return False
        if not self._matches_owned(self.current(self.rows()), fingerprint(pi.LatentButtons)) or self.configuration() != self.config:
            self._pause_external('Live input changed externally; skipped restart input rebuild')
            return False
        self.applied = {}
        self.latent_applied = None
        self.compat.restore()
        self.invalidate_rows()
        clear_schema_cache()
        self._force_factory_default()
        self._capture_after_native_reset()
        self.compat.lost = False
        self.compat_refresh = True
        self.retry = False
        self.last_layout = None
        self.stage_rebase()
        return True

    def needs_service(self, enabled: bool) -> bool:
        """Whether a temporary PlayerInput boundary hook is currently needed."""
        if self._native_transition_pending:
            return False
        return bool(
            self.refresh or self.retry or self.sync_pending
            or (enabled and not self.paused
                and (not self.ready or not self.last_enabled or not self.override_active))
        )

    def resolved_layout(self, context: str, choices: dict[str, str]):
        signature = (self.generation, tuple(choices[k] for k in KEYS))
        if self.layout_inputs.get(context) != signature:
            self.layout_cache[context] = solve(self.native, choices)
            self.layout_inputs[context] = signature
        return self.layout_cache[context]

    def rows(self) -> dict[str, object]:
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            return {}
        if self.row_indices:
            try:
                buttons = pi.Buttons
                cached = {key: buttons[index] for key, index in self.row_indices.items()}
                if len(cached) == len(KEYS) and all(canonical(row.ButtonName) == key for key, row in cached.items()):
                    return cached
            except (IndexError, KeyError, TypeError, ValueError, AttributeError):
                pass
            self.row_indices.clear()
        rows: dict[str, object] = {}
        indices: dict[str, int] = {}
        for index, row in enumerate(pi.Buttons):
            key = canonical(row.ButtonName)
            if key not in KEY_SET:
                continue
            if key in rows:
                raise ValueError(f'Duplicate physical button: {SHORT[key]}')
            rows[key] = row
            indices[key] = index
        missing = [SHORT[k] for k in KEYS if k not in rows]
        if missing:
            raise ValueError('Missing live buttons: ' + ', '.join(missing))
        self.row_indices = indices
        return rows

    def current(self, rows: dict[str, object]) -> dict[str, tuple]:
        return {key: fingerprint(row.InputDeviceHandlers) for key, row in rows.items()}

    def recover_stale_press(self, physical: str) -> int | None:
        """Reset only an impossible pre-press row state; return old state if repaired."""
        if not self.ready or self.released is None or physical not in KEY_SET:
            return None
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            return None
        row = None
        index = self.row_indices.get(physical)
        if index is not None:
            try:
                candidate = pi.Buttons[index]
                if canonical(candidate.ButtonName) == physical:
                    row = candidate
            except (IndexError, AttributeError, TypeError):
                row = None
        if row is None:
            row = self.rows()[physical]
        old = int(row.State)
        if old == self.released:
            return None
        row.State = self.released
        row.LastPressedTime = -1.0
        if int(row.State) != self.released:
            raise ValueError(f'Stale button state repair failed readback: {SHORT[physical]}')
        return old

    def attach(self, pc, override: bool = False) -> None:
        if self._native_transition_pending and self.pi is not None and same(self.pi(), pc.PlayerInput):
            self.ready = False
            self.paused = True
            self.issue = 'Native preset transition incomplete; wait for a fresh PlayerInput'
            return
        if self.pi is not None and same(self.pi(), pc.PlayerInput) and self.ready:
            if override and not self.override_active:
                self.activate_native_override()
            elif not override and self.override_active:
                self.restore_user_native(recapture=True)
            self.cancel_drain()
            return
        try:
            self.detach()
        except Exception as exc:
            self.warn('binding_retired', f'Retired input cleanup unavailable; no unknown fields overwritten: {exc}')
            self.compat.restore()
            self.applied = {}
        self.pc = WeakPointer(pc)
        self.pi = WeakPointer(pc.PlayerInput)
        self.ready = False
        self.paused = False
        self.applied = {}
        self.refresh = False
        self.native = {}
        self.baseline = {}
        self.baseline_fp = {}
        self.base_fp = {}
        self._native_transition_pending = False
        self.invalidate_rows()
        try:
            pi = pc.PlayerInput
            buttons = require(pi.Class, 'Buttons', 'ArrayProperty').Inner.Struct
            require(buttons, 'ButtonName', 'NameProperty')
            state = require(buttons, 'State', 'ByteProperty')
            require(buttons, 'LastPressedTime', 'FloatProperty')
            enum = state.Enum._as_py()
            released = [v for n, v in enum.__members__.items() if n.lower().endswith('_released')]
            if len(released) != 1:
                raise ValueError('Released button state unverified')
            self.released = int(released[0])
            handlers = require(buttons, 'InputDeviceHandlers', 'ArrayProperty').Inner.Struct
            require(handlers, 'SourceDevice', 'ObjectProperty')
            require(handlers, 'SourceIndex', 'IntProperty')
            require(handlers, 'RemappedButton', 'StructProperty')
            require(pi.Class, 'NameToButtonStatePtr', 'MapProperty')
            latent = require(pi.Class, 'LatentButtons', 'ArrayProperty')
            if str(latent.Inner.Class.Name) != 'NameProperty':
                raise ValueError('Latent button registry must contain native names')
            if override:
                self.activate_native_override()
            else:
                self.capture()
            self.ready = True
            self.issue = ''
            self.log('Verified local Buttons[].InputDeviceHandlers; physical names, native state map and shared definitions remain untouched')
        except Exception as exc:
            self.issue = f'{type(exc).__name__}: {exc}'
            self.warn('binding_target', f'Binding target unavailable: {self.issue}')

    def remember_user_native(self) -> None:
        """Snapshot native preset metadata before replacing the live input table."""
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            raise ValueError('PlayerInput unavailable for native-state snapshot')
        self.user_preset_index = int(pi.ControllerPresetIndex)
        self.user_rebindings = [copy.copy(r) for r in pi.ControllerRebindings]

    def note_external_native_change(self) -> None:
        if not self._forcing_native:
            self.native_change_pending = True

    def _force_factory_default(self) -> None:
        """Build a preset-neutral live table without changing the saved profile setting."""
        pc = self.pc() if self.pc is not None else None
        pi = self.pi() if self.pi is not None else None
        if pc is None or pi is None:
            raise ValueError('Player input unavailable for native override')
        if self.user_preset_index is None:
            raise ValueError('Saved native controller preset is unavailable')
        saved_index = self.user_preset_index
        saved_rebindings = [copy.copy(r) for r in self.user_rebindings]

        def do_default():
            result = pc.ApplyControllerPreset(PresetName='Default')
            if result is False:
                raise ValueError('BL2 rejected the Default controller preset')
            pi.ControllerRebindings = []
            pi.SetupInputDevices()
            pi.ControllerPresetIndex = saved_index
            pi.ControllerRebindings = [copy.copy(r) for r in saved_rebindings]

        self._run_native_rebuild(pc, pi, do_default)

    def _capture_after_native_reset(self) -> None:
        try:
            self.capture()
        except Exception:
            self._native_transition_pending = True
            self.paused = True
            self.warn(
                'native_override_capture',
                'Native preset reset completed but input capture failed; '
                'waiting for a fresh PlayerInput',
            )
            raise

    def activate_native_override(self) -> None:
        """Adopt the user's native state, then replace only the live table with Default."""
        if self._native_transition_pending:
            raise RuntimeError('Native preset transition still unresolved')
        if self.override_active:
            return
        self.remember_user_native()
        self._force_factory_default()
        self.override_active = True
        self._capture_after_native_reset()
        self.log(f'Native controller preset isolated while Custom Bindings is active; saved preset index={self.user_preset_index}')

    def adopt_external_native_rebuild(self, user_change=None) -> bool:
        """A native rebuild finished: reassert our clean layer without losing user intent."""
        if self._native_transition_pending or self._forcing_native:
            return False
        if user_change is None:
            user_change = self.native_change_pending or self.configuration() != self.config
        self.native_change_pending = False
        self.applied = {}
        self.latent_applied = None
        self.compat.restore()
        self.invalidate_rows()
        clear_schema_cache()
        if user_change:
            self.override_active = False
            self.remember_user_native()
        self._force_factory_default()
        self.override_active = True
        self._capture_after_native_reset()
        self.compat.lost = False
        self.compat_refresh = True
        self.stage_rebase()
        return True

    def restore_user_native(self, recapture: bool = False) -> bool:
        """Rebuild the user's selected native preset/rebindings and relinquish the live layer."""
        if self._native_transition_pending:
            self.warn('native_restore_pending', 'Native input restoration deferred: preset transition was incomplete')
            return False
        if not self.override_active:
            return True
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            self._clear_override_state()
            return False
        self.restore_owned()
        rows = self.rows()
        if self.current(rows) != self.base_fp or fingerprint(pi.LatentButtons) != self.latent_fp:
            self.warn('native_restore_external', 'Native preset restore skipped because another mod edited the live input table')
            self._clear_override_state()
            return False
        if self.user_preset_index is None:
            raise ValueError('Saved native controller preset is unavailable')
        saved_index = self.user_preset_index
        saved_rebindings = [copy.copy(r) for r in self.user_rebindings]
        pc = self.pc() if self.pc is not None else None

        def do_restore():
            pi.ControllerPresetIndex = saved_index
            pi.ControllerRebindings = [copy.copy(r) for r in saved_rebindings]
            pi.SetupInputDevices()

        self._run_native_rebuild(pc, pi, do_restore)
        self._clear_override_state()
        self.applied = {}
        self.latent_applied = None
        self.last_layout = None
        self.notify_layout_committed(None, None, False)
        if recapture:
            self.capture()
        return True

    def capture(self) -> None:
        clear_schema_cache()
        rows = self.rows()
        device = unrealsdk.find_object('InputDeviceDefinition', 'GD_Input.Devices.InputDevice_Controller')
        native: dict[str, str] = {}
        baseline: dict[str, list] = {}
        for physical, row in rows.items():
            sources = []
            for handler in row.InputDeviceHandlers:
                if same(handler.SourceDevice, device):
                    index = int(handler.SourceIndex)
                    if not 0 <= index < len(device.Buttons):
                        raise ValueError('Invalid native source index')
                    logical = canonical(device.Buttons[index].KeyName)
                    if logical not in KEY_SET:
                        raise ValueError('Live gameplay row includes a reserved native bundle')
                    sources.append(logical)
            if len(sources) != 1:
                raise ValueError(f'{SHORT[physical]} lacks exactly one native controller bundle')
            logical = sources[0]
            if logical in native:
                raise ValueError(f'Duplicate native bundle: {SHORT[logical]}')
            native[logical] = physical
            baseline[logical] = [copy.copy(h) for h in row.InputDeviceHandlers]
        if set(native) != KEY_SET:
            raise ValueError('Incomplete native action layout')
        self.compat.restore()
        self.native = native
        self.baseline = baseline
        self.baseline_fp = {logical: fingerprint(handlers) for logical, handlers in baseline.items()}
        self.base_fp = self.current(rows)
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            raise ValueError('PlayerInput unavailable for layout capture')
        self.base_latent = list(pi.LatentButtons)
        self.latent_fp = fingerprint(self.base_latent)
        self.latent_applied = None
        self.config = self.configuration()
        self.applied = {}
        self.quiet = 0
        self.paused = False
        self.last_layout = None
        self.sync_pending = False
        self.pending_keys = tuple(KEYS)
        self.generation += 1
        self.invalidate_layout()
        self.log(f'Live native layout captured: {[(SHORT[k], SHORT[native[k]]) for k in KEYS]}')

    def configuration(self):
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            return None
        return (
            int(pi.ControllerPresetIndex),
            tuple((str(r.DefaultKeyName), str(r.RemappedKeyName)) for r in pi.ControllerRebindings),
        )

    def idle(self, rows: dict[str, object], keys=None) -> bool:
        selected = KEYS if keys is None else keys
        return all(int(rows[key].State) == self.released for key in selected)

    def changed_rows(self, rows: dict[str, object], mapping: dict[str, str | None], current=None) -> tuple[str, ...]:
        """Return only physical rows whose live handler bundle must change."""
        validate(mapping)
        if current is None:
            current = self.current(rows)
        wanted = {physical: () for physical in KEYS}
        for logical in KEYS:
            physical = mapping[logical]
            if physical is not None:
                wanted[physical] = self.baseline_fp[logical]
        return tuple(key for key in KEYS if current[key] != wanted[key])

    def restore_owned(self) -> None:
        owner, generation = self.pi, self.generation
        rows = self.rows()
        inverse = {physical: logical for logical, physical in self.native.items()}
        for physical, expected in tuple(self.applied.items()):
            row = rows[physical]
            current = fingerprint(row.InputDeviceHandlers)
            logical = inverse[physical]
            baseline = self.baseline[logical]
            original = self.base_fp[physical]
            if current != original:
                if _row_matches(current, expected, original):
                    row.InputDeviceHandlers = [copy.copy(h) for h in baseline]
                    if self.pi is not owner or self.generation != generation or self._native_transition_pending:
                        raise RuntimeError('Native input changed during handler restoration')
                    if fingerprint(row.InputDeviceHandlers) != original:
                        raise ValueError('Live handler restoration failed readback')
                else:
                    self.warn('binding_external', 'External live input handler edit preserved')
            self.applied.pop(physical, None)
        self.compat.restore()
        self.last_layout = None
        pi = owner() if owner is not None else None
        expected = self.latent_applied
        if pi is not None and expected is not None:
            current = fingerprint(pi.LatentButtons)
            if current != self.latent_fp:
                if _row_matches(current, expected, self.latent_fp):
                    pi.LatentButtons = list(self.base_latent)
                    if self.pi is not owner or self.generation != generation or self._native_transition_pending:
                        raise RuntimeError('Native input changed during tap/hold restoration')
                    if fingerprint(pi.LatentButtons) != self.latent_fp:
                        raise ValueError('Tap/hold registry restoration failed readback')
                else:
                    self.warn('latent_external', 'External tap/hold registry edit preserved')
        self.latent_applied = None

    def apply(self, rows: dict[str, object], mapping: dict[str, str | None]) -> None:
        validate(mapping)
        owner, generation = self.pi, self.generation
        pi = owner() if owner is not None else None
        if pi is None:
            raise RuntimeError('PlayerInput unavailable during layout assignment')
        wanted = {physical: [] for physical in KEYS}
        for logical in KEYS:
            if mapping[logical] is not None:
                wanted[mapping[logical]] = [copy.copy(h) for h in self.baseline[logical]]
        for physical, row in rows.items():
            desired = fingerprint(wanted[physical])
            current = fingerprint(row.InputDeviceHandlers)
            original = self.base_fp[physical]
            expected = self.applied.get(physical, original)
            if not _row_matches(current, expected, original):
                raise ValueError('Live input handler changed during assignment')
            if current == desired:
                if desired == original:
                    self.applied.pop(physical, None)
                elif isinstance(expected, frozenset):
                    self.applied[physical] = desired
                continue
            self.applied[physical] = _pending_union(expected, desired, original)
            row.InputDeviceHandlers = wanted[physical]
            if self.pi is not owner or self.generation != generation or self._native_transition_pending:
                raise RuntimeError('Native input changed during handler assignment')
            if fingerprint(row.InputDeviceHandlers) != desired:
                raise ValueError('Live handler assignment failed readback')
            if desired == original:
                self.applied.pop(physical, None)
            else:
                self.applied[physical] = desired
        inverse = {physical: logical for logical, physical in self.native.items()}
        latent = []
        for name in self.base_latent:
            key = canonical(name)
            if key not in KEY_SET:
                latent.append(name)
            else:
                target = mapping[inverse[key]]
                if target is not None:
                    latent.append(str(rows[target].ButtonName))
        desired_latent = fingerprint(latent)
        expected = self.latent_applied if self.latent_applied is not None else self.latent_fp
        current = fingerprint(pi.LatentButtons)
        if not _row_matches(current, expected, self.latent_fp):
            raise ValueError('Live tap/hold registry changed during assignment')
        if current == desired_latent:
            if desired_latent == self.latent_fp:
                self.latent_applied = None
            elif isinstance(expected, frozenset):
                self.latent_applied = desired_latent
        else:
            self.latent_applied = _pending_union(expected, desired_latent, self.latent_fp)
            pi.LatentButtons = latent
            if self.pi is not owner or self.generation != generation or self._native_transition_pending:
                raise RuntimeError('Native input changed during tap/hold assignment')
            if fingerprint(pi.LatentButtons) != desired_latent:
                raise ValueError('Tap/hold registry assignment failed readback')
            self.latent_applied = desired_latent if desired_latent != self.latent_fp else None
        self.compat.apply(mapping, self.native)

    def sync(self, enabled: bool, context: str, choices: dict, blocked: bool, boundary: bool = False) -> None:
        if self._native_transition_pending or not self.ready:
            return
        request = (enabled, context, blocked, self.generation)
        activating = enabled and not self.last_enabled
        changed_request = request != self._sync_request or choices is not self._sync_choices
        if changed_request or self.refresh:
            self.quiet = 0
        if not changed_request and not self.refresh and not self.retry:
            if not self.sync_pending or not boundary:
                return
            if not self.idle(self.rows(), self.pending_keys):
                self.quiet = 0
                return
            self.quiet += 1
            if self.quiet < 2:
                return
        pi = self.pi() if self.pi is not None else None
        if pi is None:
            return
        rows = self.rows()
        current = self.current(rows)
        latent_current = fingerprint(pi.LatentButtons)
        self._sync_request = request
        self._sync_choices = choices
        if activating and self.paused:
            self.retry = True
        if enabled and not self.override_active and not self.paused and not self.retry:
            self.activate_native_override()
            self._sync_request = (enabled, context, blocked, self.generation)
            self._sync_choices = choices
            self.last_enabled = enabled
            self.stage_rebase()
            return
        if self.retry:
            keys = tuple(key for key in KEYS if key in self.applied) or tuple(KEYS)
            if self.pending_keys != keys:
                self.quiet = 0
            self.sync_pending = True
            self.pending_keys = keys
            if not boundary:
                return
            self.quiet = self.quiet + 1 if self.idle(rows, keys) else 0
            if self.quiet < 2:
                return
            self.restore_owned()
            self.capture()
            self.compat.lost = False
            self.retry = False
            self.stage_rebase()
            return
        if self.refresh:
            config_changed = self.configuration() != self.config
            rebased = not self._matches_owned(current, latent_current) or config_changed
            if rebased:
                if self.override_active:
                    self.applied = {}
                    self.latent_applied = None
                    self.compat.restore()
                    if config_changed:
                        self.remember_user_native()
                    self._force_factory_default()
                    self._capture_after_native_reset()
                    self.stage_rebase()
                else:
                    self.applied = {}
                    self.latent_applied = None
                    self.compat.restore()
                    self.capture()
                    self.stage_rebase()
                self.refresh = False
                self.compat_refresh = False
                return
            self.refresh = False
            compatible, issue = self.compat.check(native_refresh=self.compat_refresh)
            self.compat_refresh = False
        else:
            compatible, issue = self.compat.check()
        self.last_enabled = enabled
        if (not self._matches_owned(current, latent_current)
                and not enabled and not self.applied
                and self.latent_applied is None and not self.override_active):
            self.capture()
            pi = self.pi() if self.pi is not None else None
            if pi is None:
                return
            rows = self.rows()
            current = self.current(rows)
            latent_current = fingerprint(pi.LatentButtons)
        if not self._matches_owned(current, latent_current) and not self.paused:
            self._pause_external()
        if not compatible:
            self.issue = issue
            if 'externally' in issue:
                self.paused = True
        elif not self.paused:
            self.issue = ''
        if not enabled or blocked or self.paused or not compatible:
            pending = bool(
                self.applied or self.latent_applied is not None or self.compat.applied
                or (not enabled and self.override_active)
            )
            self._arm_pending(pending, tuple(key for key in KEYS if key in self.applied) or tuple(KEYS))
            if self.sync_pending and self.quiet >= 2:
                if not enabled and self.override_active:
                    self.restore_user_native(recapture=True)
                else:
                    self.restore_owned()
                self.sync_pending = False
            return
        mapping = self.resolved_layout(context, choices[context])
        signature = (context, tuple(mapping[k] for k in KEYS))
        if mapping == self.native:
            pending = bool(self.applied or self.latent_applied is not None or self.compat.applied)
            self._arm_pending(pending, tuple(key for key in KEYS if key in self.applied) or tuple(KEYS))
            if self.sync_pending and self.quiet >= 2:
                self.restore_owned()
                self.sync_pending = False
                self.last_layout = signature
                self.notify_layout_committed(context, mapping, True)
            elif not pending and self.last_layout != signature:
                self.last_layout = signature
                self.notify_layout_committed(context, mapping, True)
            return
        pending = signature != self.last_layout or self.compat.awaiting_layout
        self._arm_pending(pending, self.changed_rows(rows, mapping, current) or tuple(KEYS))
        if self.sync_pending and self.quiet >= 2:
            if not self._matches_owned(current, latent_current):
                self._pause_external()
                self.sync_pending = False
                return
            self.apply(rows, mapping)
            self.last_layout = signature
            self.sync_pending = False
            self.notify_layout_committed(context, mapping, True)
            self.log(f'Applied live {context} layout: {[(SHORT[k], SHORT.get(mapping[k], "Unbound")) for k in KEYS if mapping[k] != self.native[k]]}')

    def cancel_drain(self) -> None:
        errors = self._drain_hooks.clear()
        if errors:
            raise errors[0]
        self.draining = False

    def detach(self) -> None:
        self.cancel_drain()
        if self._native_transition_pending:
            self.warn('native_detach_pending', 'Retiring incomplete native input transition without overwriting fields')
            self.compat.restore()
        elif self.pi is not None and self.pi() is not None:
            if self.override_active:
                self.restore_user_native(recapture=False)
            elif self.applied or self.latent_applied is not None:
                self.restore_owned()
            else:
                self.compat.restore()
        else:
            self.compat.restore()
            self._clear_override_state()
        self.ready = False
        self.pc = self.pi = None
        self.applied = {}
        self._native_transition_pending = False
        self._clear_override_state()
        self.invalidate_rows()

    def disable(self) -> None:
        if self._native_transition_pending:
            self.compat.restore()
            self.cancel_drain()
            return
        if not self.applied and self.latent_applied is None and not self.override_active:
            self.compat.restore()
            self.cancel_drain()
            self.drain_failures = 0
            self.drain_stalled = False
            self.drain_issue = ''
            return
        if self._drain_hooks.ledger:
            return
        pi = self.pi() if self.pi is not None else None
        pc = self.get_pc()
        if pi is None or pc is None or not same(pc.PlayerInput, pi):
            if pi is None:
                self.applied = {}
                self.latent_applied = None
                self.compat.restore()
                self._clear_override_state()
            else:
                self._finish_restore(recapture=False)
            self.cancel_drain()
            self.drain_failures = 0
            self.drain_stalled = False
            self.drain_issue = ''
            return
        path = resolve_function_path('WillowGame.WillowPlayerInput:PlayerInput')
        self.quiet = 0
        self.drain_failures = 0
        self.drain_stalled = False
        self.drain_issue = (
            'Binding restore pending: release held gameplay buttons '
            'for two input boundaries. If no callbacks arrive, '
            'use Retry Pending Restore or restart the game.'
        )

        def drain(obj, args, ret, func):
            if self.draining or self.drain_stalled:
                return None
            self.draining = True
            try:
                old = self.pi() if self.pi is not None else None
                current = self.get_pc()
                if old is None:
                    self.applied = {}
                    self.latent_applied = None
                    self.compat.restore()
                    self._clear_override_state()
                elif current is None or not same(current.PlayerInput, old):
                    self._finish_restore(recapture=False)
                else:
                    if not same(obj, old):
                        return None
                    self.quiet = self.quiet + 1 if self.idle(self.rows()) else 0
                    if self.quiet < 2:
                        return None
                    self._finish_restore(recapture=False)
                self.cancel_drain()
                self.drain_failures = 0
                self.drain_issue = ''
                if self.issue.startswith('Binding cleanup'):
                    self.issue = ''
            except Exception as exc:
                self.quiet = 0
                self.drain_failures += 1
                if self.drain_failures >= 3:
                    self.drain_stalled = True
                    self.drain_issue = (
                        'Binding cleanup paused after three failed attempts; '
                        'ownership retained. Use Retry Pending Restore '
                        'when buttons are released, or restart the game.'
                    )
                    try:
                        self.cancel_drain()
                    except Exception as removal_exc:
                        self.warn('binding_drain_remove', f'Cleanup hook removal pending: {removal_exc}')
                else:
                    self.drain_issue = (
                        'Binding cleanup retry pending after error; '
                        'release gameplay buttons for two new boundaries.'
                    )
                self.issue = self.drain_issue
                self.warn(
                    'binding_drain',
                    f'Binding cleanup attempt {self.drain_failures}/3: '
                    f'{type(exc).__name__}: {exc}. {self.drain_issue}',
                )
            finally:
                self.draining = False
            return None

        self._drain_hooks.register(path, Type.POST_UNCONDITIONAL, 'binding-drain', drain, guarded=False)
        self.log('Layout restoration waits for held gameplay buttons to release; Start/Back remain unchanged')
