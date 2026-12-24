"""Unified modal dialog lifecycle, parent input gating, and controller capture dialogs."""
from __future__ import annotations

import time
from typing import Any

import unrealsdk
from mods_base import EInputEvent, get_pc
from unrealsdk.hooks import Block, Type
from unrealsdk.unreal import WeakPointer

from .core_hooks import HookGroup, function_params, function_path, same_native
from .layout import KEY_SET, SHORT, canonical
from .shortcuts import CaptureState, button_name


def _menu_context():
    from willow2_mod_menu import options_menu
    stack = options_menu.data_provider_stack
    return options_menu.latest_list(), stack[-1] if stack else None


class ParentInputGate:
    """Scoped protection against capture-ending events leaking to a parent menu."""

    def __init__(self) -> None:
        self.owner = None
        self.held: set[str] = set()
        self.tail: set[str] = set()
        self.parent_releases = None
        self.capturing = False

    def begin(self, parent: Any, parent_releases=None) -> None:
        self.owner = parent
        self.held.clear()
        self.tail.clear()
        self.parent_releases = parent_releases if hasattr(parent_releases, 'discard') else None
        self.capturing = True

    def track(self, raw: Any) -> None:
        self.held.add(str(raw).casefold())

    def released(self, raw: Any) -> None:
        key = str(raw).casefold()
        self.held.discard(key)
        if self.parent_releases is not None:
            self.parent_releases.discard(key)

    def finish(self, raw: Any = None, *, released: bool = False) -> None:
        self.capturing = False
        if raw is not None:
            key = str(raw).casefold()
            if released:
                self.released(key)
                self.tail.add(key)
            else:
                self.held.add(key)

    def reset(self) -> None:
        self.owner = None
        self.held.clear()
        self.tail.clear()
        self.parent_releases = None
        self.capturing = False

    def intercept(self, movie: Any, raw: Any, event: Any) -> bool:
        if not self.capturing and not self.held and not self.tail:
            return False
        target = self.owner() if self.owner is not None else None
        if target is None or not same_native(target, movie):
            return False
        key = str(raw).casefold()
        if self.capturing:
            if event == EInputEvent.IE_Released:
                self.released(key)
            return True
        if key in self.held:
            # A fresh press on a key with a stale held entry means the release was lost.
            if event == EInputEvent.IE_Pressed:
                self.held.discard(key)
                return False
            if event == EInputEvent.IE_Released:
                self.released(key)
                self.tail.add(key)
            return True
        if key in self.tail:
            if event == EInputEvent.IE_Pressed:
                self.tail.discard(key)
                return False
            return True
        return False


class _ModalDialog:
    """Shared modal lifecycle: WeakPointers, HookGroup, ParentInputGate, and 600s timeout."""

    TIMEOUT = 600.0
    _NO_CLOSE_TAGS = frozenset(('accepted', 'cancelled', 'closed', 'accept', 'cancel'))

    def __init__(self, hook_prefix: str, warn, log=lambda _msg: None) -> None:
        self.warn = warn
        self.log = log
        self.hooks = HookGroup(hook_prefix)
        self.gate = ParentInputGate()
        self.dialog = None
        self.owner = None
        self.parent = None
        self.manager = None
        self.opening_keys: set[str] = set()
        self.started = 0.0
        self.last_key: str | None = None
        self.last_event = None
        self._running: set[str] = set()

    @property
    def is_active(self) -> bool:
        return self.dialog is not None

    def _register_hook(self, path: str, kind: Any, tag: str, callback, *,
                       validate_input: bool = False) -> None:
        fn = unrealsdk.find_object('Function', path)
        if fn is None or str(fn.Class.Name) != 'Function':
            raise ValueError(f'Not a function: {path}')
        if validate_input:
            params = function_params(fn)
            if params.get('ukey') not in ('StrProperty', 'NameProperty') or params.get('uevent') != 'ByteProperty':
                raise ValueError('Dialog key/event signature unverified')
        resolved = fn._path_name()

        def guarded(obj, args, ret, func):
            if tag in self._running:
                return None
            self._running.add(tag)
            try:
                return callback(obj, args, ret, func)
            except Exception as exc:
                self.warn('capture_failure', f'Dialog cancelled: {type(exc).__name__}: {exc}')
                self.stop(close=tag not in self._NO_CLOSE_TAGS)
                return (Block, True) if tag == 'input' else None
            finally:
                self._running.discard(tag)

        self.hooks.register(resolved, kind, tag, guarded, guarded=False)

    def is_current(self, obj: Any) -> bool:
        dialog = self.dialog() if self.dialog is not None else None
        if dialog is None:
            self.stop(close=False)
            return False
        pc = get_pc(possibly_loading=True)
        owner = self.owner() if self.owner is not None else None
        if not same_native(pc, owner) or (self.started and time.monotonic() - self.started > self.TIMEOUT):
            self.stop()
            return False
        return same_native(obj, dialog)

    def _consume_opening_key(self, raw: str, event: Any) -> bool:
        if raw in self.opening_keys:
            if event == EInputEvent.IE_Released:
                self.opening_keys.discard(raw)
                self.gate.released(raw)
            return True
        return False

    @staticmethod
    def _close_raw_movie(movie: Any, warn, label: str) -> None:
        try:
            movie.Close()
        except Exception as exc:
            warn(label, f'Dialog close unavailable: {exc}')

    def _reset_fields(self) -> None:
        self.dialog = self.parent = self.manager = self.owner = self.last_key = self.last_event = None
        self.started = 0.0
        self.opening_keys.clear()
        self._running.clear()

    def _on_movie_closed(self, movie: Any) -> None:
        if movie is None or self.dialog is None:
            return
        is_dialog = same_native(movie, self.dialog())
        is_parent = self.parent is not None and same_native(movie, self.parent())
        if is_dialog or is_parent:
            self.stop(close=not is_dialog, retain_gate=is_dialog and not is_parent)

    def stop(self, close: bool = True, retain_gate: bool = False, retry_hooks: bool = False) -> None:
        if not retain_gate:
            self.gate.reset()
        dialog = self.dialog() if self.dialog is not None else None
        self._reset_fields()
        for exc in self.hooks.clear(retry=retry_hooks):
            self.warn('capture_cleanup', f'Dialog cleanup will retry: {exc}')
        if close and dialog is not None:
            self._close_raw_movie(dialog, self.warn, 'capture_close')


class ButtonCapture(_ModalDialog):
    """Object-scoped native button binding capture dialog."""

    def __init__(self, commit, refresh, warn, log=lambda _msg: None) -> None:
        super().__init__('ControllerManager:capture', warn, log)
        self.commit = commit
        self.refresh = refresh
        self.reported = False
        self.pawn = None
        self.context = None
        self.action = None
        self.mode = ''
        self.pressed: set[str] = set()
        self.opening = False
        self.action_back = False

    def _reset_fields(self) -> None:
        super()._reset_fields()
        self.pawn = None
        self.mode = ''
        self.pressed.clear()
        self.action_back = False

    def start(self, context: str, action: str, label: str, opening_keys=()) -> None:
        self.stop()
        if self.hooks.ledger:
            raise RuntimeError('Previous binding capture hook cleanup is pending')
        pc = get_pc(possibly_loading=True)
        if pc is None:
            raise ValueError('Local menu player controller unavailable')
        self.owner = WeakPointer(pc)
        self.manager = WeakPointer(pc.GFxUIManager)
        self.context = context
        self.action = action
        self.pressed.clear()
        pawn = getattr(pc, 'Pawn', None)
        self.pawn = WeakPointer(pawn) if pawn is not None else None
        self.mode = 'capture'
        self.started = time.monotonic()
        self.opening = True
        self.opening_keys = set(opening_keys)
        raw_dialog = None
        try:
            the_list, _ = _menu_context()
            self.parent = WeakPointer(the_list.MyOwnerMovie) if the_list is not None else None
            self.gate.begin(self.parent, opening_keys)
            loading = function_path(pc.Class, 'WillowClientDisableLoadingMovie')
            try:
                pawn_class = pawn.Class if pawn is not None else unrealsdk.find_class('WillowPlayerPawn')
                lifecycle = function_path(pawn_class, 'PostBeginPlay')
                lifecycle_tag = 'spawned'
                lifecycle_cb = self.world
            except (AttributeError, ValueError):
                pi = getattr(pc, 'PlayerInput', None)
                if pi is None:
                    raise ValueError('Local PlayerInput unavailable for capture lifecycle watch')
                lifecycle = function_path(pi.Class, 'PlayerInput')
                lifecycle_tag = 'owner-input'
                lifecycle_cb = self.owner_input
            for path, kind, tag, cb, validate in (
                ('WillowGame.WillowGFxDialogBox:HandleInputKey', Type.PRE, 'input', self.input, True),
                ('WillowGame.WillowGFxDialogBox:Accepted', Type.PRE, 'accepted', self.accepted, False),
                ('WillowGame.WillowGFxDialogBox:Cancelled', Type.PRE, 'cancelled', self.cancelled, False),
                ('WillowGame.WillowGFxUIManager:Movie_OnClosed', Type.POST_UNCONDITIONAL, 'closed', self.closed, False),
                (loading, Type.POST_UNCONDITIONAL, 'loaded', self.world, False),
                (lifecycle, Type.POST_UNCONDITIONAL, lifecycle_tag, lifecycle_cb, False),
            ):
                self._register_hook(path, kind, tag, cb, validate_input=validate)
            if not self.reported:
                self.log(f'Capture cleanup reflected: loading={loading}; {lifecycle_tag}={lifecycle}')
                self.reported = True
            raw_dialog = pc.GFxUIManager.ShowDialog()
            self.dialog = WeakPointer(raw_dialog)
            dialog = raw_dialog
            raw_dialog = None
            dialog.SetText('Bind ' + label, f'Press a controller button for {label}. Release to save.')
            dialog.SetTooltips('Back: Actions | Escape: Cancel')
            dialog.ApplyLayout()
        except Exception:
            self.stop(close=raw_dialog is None)
            if raw_dialog is not None:
                self._close_raw_movie(raw_dialog, self.warn, 'capture_close')
            raise
        finally:
            self.opening = False

    def input(self, obj, args, ret, func):
        if not self.is_current(obj):
            return None
        raw = str(args.ukey).casefold()
        event = args.uevent
        if self._consume_opening_key(raw, event):
            return (Block, True)
        if self.opening:
            return (Block, True)
        self.last_key = raw
        self.last_event = event
        key = canonical(args.ukey)
        if raw in ('escape', 'xboxtypes_start'):
            self.gate.finish(raw, released=event == EInputEvent.IE_Released)
            self.stop(retain_gate=True)
            self.refresh()
            return (Block, True)
        back = raw == 'xboxtypes_back'
        if self.mode == 'actions':
            if self.action_back:
                if back and event == EInputEvent.IE_Released:
                    self.action_back = False
                return (Block, True)
            if event == EInputEvent.IE_Pressed:
                self.gate.track(raw)
            elif event == EInputEvent.IE_Released:
                self.gate.released(raw)
            return None
        if back:
            if event == EInputEvent.IE_Pressed:
                self.gate.track(raw)
                self.actions(obj)
            return (Block, True)
        if key not in KEY_SET:
            return (Block, True)
        if event == EInputEvent.IE_Pressed:
            self.pressed.add(key)
            self.gate.track(raw)
        elif event == EInputEvent.IE_Released and key in self.pressed:
            self.pressed.discard(key)
            self.finish(key)
        return (Block, True)

    def actions(self, dialog) -> None:
        self.mode = 'actions'
        self.pressed.clear()
        self.action_back = True
        dialog.SetText('Binding Actions', 'Select Unbind, Restore Default or Cancel.')
        dialog.SetTooltips('<StringAliasMap:GFx_Accept> Select     <StringAliasMap:GFx_Cancel> Cancel')
        for tag, label in (('unbind', 'Unbind'), ('default', 'Restore Default'), ('cancel', 'Cancel')):
            dialog.AppendButton('ControllerManager:' + tag, label, '')
        dialog.SetDefaultButton('ControllerManager:unbind', True)
        dialog.ApplyLayout()

    def accepted(self, obj, args, ret, func):
        if not self.is_current(obj) or self.mode != 'actions':
            return None
        options = ('Unbound', 'Default', None)
        sel = int(obj.CurrentSelection)
        value = options[sel] if 0 <= sel < len(options) else None
        if value is None:
            self.gate.finish(self.last_key, released=self.last_event == EInputEvent.IE_Released)
            self.stop(close=False, retain_gate=True)
            self.refresh()
        else:
            self.finish(value, close=False)
        return None

    def cancelled(self, obj, args, ret, func):
        if self.dialog is not None and same_native(obj, self.dialog()):
            self.gate.finish(self.last_key, released=self.last_event == EInputEvent.IE_Released)
            self.stop(close=False, retain_gate=True)
            self.refresh()

    def closed(self, obj, args, ret, func):
        if self.manager is not None and same_native(obj, self.manager()):
            self._on_movie_closed(getattr(args, 'Movie', None))

    def world(self, obj, args, ret, func):
        pc = get_pc(possibly_loading=True)
        if pc is None or not same_native(pc, self.owner()) or same_native(obj, pc) or same_native(obj, getattr(pc, 'Pawn', None)):
            self.stop()

    def owner_input(self, obj, args, ret, func):
        pc = get_pc(possibly_loading=True)
        if self.owner is None:
            return
        if pc is None or not same_native(pc, self.owner()):
            self.stop()
            return
        if not same_native(obj, pc.PlayerInput):
            return
        pawn = getattr(pc, 'Pawn', None)
        old = self.pawn() if self.pawn is not None else None
        if (pawn is None) != (old is None) or (pawn is not None and not same_native(pawn, old)):
            self.stop()

    def finish(self, value: str, close: bool = True) -> None:
        selection = SHORT.get(value, value)
        context, action = self.context, self.action
        self.commit(context, action, selection)
        self.gate.finish(self.last_key, released=self.last_event == EInputEvent.IE_Released)
        self.stop(close=close, retain_gate=True)
        self.refresh()


class AssignmentDialog(_ModalDialog):
    """Object-scoped two-stage SDK shortcut assignment dialog."""

    def __init__(self, save, warn) -> None:
        super().__init__('ControllerManager:SDKCapture', warn)
        self.save = save
        self.key = None
        self.label = ''
        self.state: CaptureState | None = None
        self.pressed: set[str] = set()

    def _reset_fields(self) -> None:
        super()._reset_fields()
        self.key = None
        self.state = None
        self.pressed.clear()

    def start(self, key: str, label: str, opening_keys=()) -> None:
        self.stop()
        if self.hooks.ledger:
            raise RuntimeError('Previous shortcut capture hook cleanup is pending')
        pc = get_pc(possibly_loading=True)
        if pc is None:
            raise RuntimeError('No local player to own dialog')
        self.owner = WeakPointer(pc)
        self.manager = WeakPointer(pc.GFxUIManager)
        self.key = key
        self.label = label
        self.state = CaptureState()
        self.started = time.monotonic()
        self.pressed.clear()
        self.opening_keys = set(opening_keys)
        raw_dialog = None
        try:
            list_obj, _ = _menu_context()
            if list_obj is None or list_obj.MyOwnerMovie is None:
                raise RuntimeError('SDK capture requires the manager options page')
            self.parent = WeakPointer(list_obj.MyOwnerMovie)
            self.gate.begin(self.parent, opening_keys)
            loading = function_path(pc.Class, 'WillowClientDisableLoadingMovie')
            self._register_hook('WillowGame.WillowGFxDialogBox:HandleInputKey', Type.PRE, 'input', self.input)
            self._register_hook('WillowGame.WillowGFxUIManager:Movie_OnClosed', Type.POST_UNCONDITIONAL, 'closed', self.closed)
            self._register_hook(loading, Type.POST_UNCONDITIONAL, 'travel', self.travel)
            raw_dialog = pc.GFxUIManager.ShowDialog()
            self.dialog = WeakPointer(raw_dialog)
            raw_dialog = None
            self.prompt()
        except Exception:
            self.stop(close=raw_dialog is None)
            if raw_dialog is not None:
                self._close_raw_movie(raw_dialog, self.warn, 'sdk_dialog_close')
            raise

    def prompt(self) -> None:
        dialog = self.dialog() if self.dialog else None
        if dialog is None or self.state is None:
            return
        if self.state.stage == 'modifier':
            dialog.SetText(
                'Bind ' + self.label,
                'Choose a modifier:\n\n'
                '  • START: Press Start\n'
                '  • BACK: Press Back\n'
                '  • X: No modifier\n'
                '  • Y: Clear binding\n\n'
                'Other buttons: Cancel\n\n'
                'During gameplay, HOLD Start or Back and press your bound button.',
            )
        else:
            dialog.SetText(
                'Bind ' + self.label,
                'Press one controller button for ' + self.label + '.\n\n'
                '  • A, B, X, Y\n'
                '  • LB, RB, LS, RS\n'
                '  • Triggers or D-pad\n\n'
                'Escape: Cancel',
            )
        dialog.SetTooltips('Escape: Cancel')
        dialog.ApplyLayout()

    def input(self, obj, args, ret, func):
        if not self.is_current(obj):
            return None
        raw = str(args.ukey)
        lowered = raw.casefold()
        event = args.uevent
        if self._consume_opening_key(lowered, event):
            return (Block, True)
        physical = 'Escape' if lowered == 'escape' else button_name(raw)
        if physical is None:
            return (Block, True)
        if event == EInputEvent.IE_Pressed:
            if physical in self.pressed:
                return (Block, True)
            self.pressed.add(physical)
            result = self.state.press(physical)
            if result == 'next':
                self.gate.track(raw)
                self.prompt()
            elif result in ('clear', 'save'):
                value = self.state.value if result == 'save' else None
                key = self.key
                self.gate.finish(raw)
                self.stop(retain_gate=True)
                self.save(key, value)
            elif result == 'cancel':
                self.gate.finish(raw)
                self.stop(retain_gate=True)
        elif event == EInputEvent.IE_Released:
            self.pressed.discard(physical)
            self.gate.released(raw)
        return (Block, True)

    def closed(self, obj, args, ret, func):
        self._on_movie_closed(getattr(args, 'Movie', None))
        return None

    def travel(self, obj, args, ret, func):
        if self.owner is not None and same_native(obj, self.owner()):
            self.stop()
        return None


class ResetDialog(_ModalDialog):
    """Reusable confirmation-only dialog for every reset scope."""

    def __init__(self, commit_reset, redraw, get_provider, get_releases, warn) -> None:
        super().__init__('ControllerManager:reset', warn)
        self.commit_reset = commit_reset
        self.redraw = redraw
        self.get_provider = get_provider
        self.get_releases = get_releases
        self.scope: str | None = None

    def _reset_fields(self) -> None:
        super()._reset_fields()
        self.scope = None

    def start(self, scope: str, heading: str, message: str) -> None:
        self.stop()
        if self.hooks.ledger:
            raise RuntimeError('Previous reset hook cleanup is still pending')
        pc = get_pc(possibly_loading=True)
        if pc is None:
            raise RuntimeError('No local menu player')
        raw_movie = None
        try:
            self.scope = scope
            self.owner = WeakPointer(pc)
            self.started = time.monotonic()
            provider = self.get_provider()
            releases = self.get_releases()
            self.gate.begin(provider.movie if provider is not None else None, releases)
            self.opening_keys = set(releases)
            for path, kind, tag, cb in (
                ('WillowGame.WillowGFxDialogBox:HandleInputKey', Type.PRE, 'input', self.input),
                ('WillowGame.WillowGFxDialogBox:Accepted', Type.PRE, 'accept', self.accept),
                ('WillowGame.WillowGFxDialogBox:Cancelled', Type.PRE, 'cancel', self.cancel),
                ('WillowGame.WillowGFxUIManager:Movie_OnClosed', Type.POST_UNCONDITIONAL, 'closed', self.closed),
            ):
                self._register_hook(path, kind, tag, cb)
            raw_movie = pc.GFxUIManager.ShowDialog()
            self.dialog = WeakPointer(raw_movie)
            raw_movie = None
            d = self.dialog()
            d.SetText(heading, 'Are you sure?\n' + message)
            d.AppendButton('CM:confirm', 'Confirm', '')
            d.AppendButton('CM:cancel', 'Cancel', '')
            d.SetDefaultButton('CM:cancel', True)
            d.ApplyLayout()
        except Exception:
            self.stop(close=raw_movie is None, retry_hooks=True)
            if raw_movie is not None:
                self._close_raw_movie(raw_movie, self.warn, 'reset_close')
            raise

    def input(self, obj, args, ret, func):
        if not self.is_current(obj):
            return None
        raw = str(args.ukey).casefold()
        event = args.uevent
        if self._consume_opening_key(raw, event):
            return (Block, True)
        self.last_key = raw
        self.last_event = event
        if event == EInputEvent.IE_Pressed:
            self.gate.track(raw)
        elif event == EInputEvent.IE_Released:
            self.gate.released(raw)
        return None

    def accept(self, obj, args, ret, func):
        if self.dialog is not None and same_native(obj, self.dialog()):
            scope = self.scope
            if int(obj.CurrentSelection) == 0:
                try:
                    self.commit_reset(scope)
                except Exception as exc:
                    self.warn('reset_error', f'Reset failed: {exc}')
            self.gate.finish(self.last_key, released=self.last_event == EInputEvent.IE_Released)
            self.stop(close=False, retain_gate=True)
            self.redraw()
        return None

    def cancel(self, obj, args, ret, func):
        if self.dialog is not None and same_native(obj, self.dialog()):
            self.gate.finish(self.last_key, released=self.last_event == EInputEvent.IE_Released)
            self.stop(close=False, retain_gate=True)
            self.redraw()
        return None

    def closed(self, obj, args, ret, func):
        if self.dialog is not None and same_native(getattr(args, 'Movie', None), self.dialog()):
            self.stop(close=False, retain_gate=True)
        return None
