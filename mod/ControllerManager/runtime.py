"""Enable/disable lifecycle, gameplay hooks, and keeping the live input table in sync with settings."""
from __future__ import annotations

import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any

import unrealsdk
from mods_base import get_ordered_mod_list
from unrealsdk import logging
from unrealsdk.hooks import Type
from unrealsdk.unreal import WeakPointer

from .bindings import BindingRuntime, clear_schema_cache
from .core_hooks import (
    PREFIX, HookGroup, PlayerInputMux, Reporter, find_function, function_params,
    function_path, resolve_function_path, same_native,
)
from .look import LookController
from .recovery import RecoveryController
from .settings import Settings
from .shortcuts import Action, ShortcutDispatcher, discover


class Runtime:
    """Owns everything Controller Manager does during gameplay.

    `mod` and `menu` are attached by the package once they exist. The menu keeps working while the
    runtime is stopped, so saved settings can always be edited.
    """

    # A lone exception (a map transition, another mod's timing) is logged and survived. Only a
    # hook that keeps failing is worth stopping the whole mod for.
    _ERROR_LIMIT = 10
    _ERROR_WINDOW = 5.0

    def __init__(self, settings: Settings, report: Reporter) -> None:
        self.settings = settings
        self.report = report
        self.mod: Any = None
        self.menu: Any = None

        self.active = False
        self.stopped_reason = ''
        self.actions: tuple[Action, ...] = ()
        self._loaded = self._syncing = self._cleaning = False
        self._pc = self._pi = None
        self._baseline_generation = -1
        self._errors: deque[float] = deque(maxlen=self._ERROR_LIMIT)

        self.hooks = HookGroup('ControllerManager', active_check=lambda: self.active, on_error=self._on_hook_error)
        self.pi_mux = PlayerInputMux(self.hooks, active_check=lambda: self.active)
        self.dispatch = ShortcutDispatcher(report.warn)
        self.look = LookController(
            self.hooks, lambda: settings.sensitivity, lambda pc: self.recovery.active_or_context(pc),
            lambda pc, pawn: self.recovery.look_blocked(pc, pawn), report.warn,
        )
        self.bindings = BindingRuntime(
            RecoveryController.local_pc, report.info, report.warn, input_rebuilt=self.look.notify_input_rebuilt,
            layout_committed=lambda *args: self.recovery.on_layout_committed(*args),
            input_rebuild_failed=self.look.notify_input_rebuild_failed,
        )
        self.recovery = RecoveryController(
            self.pi_mux, self.bindings, lambda: self.active, lambda: self.layouts_on,
            lambda: self.menu.panel.is_modal_open(), settings.choices, self.request_sync,
            report.info, report.warn,
            on_menu_opened=self.dispatch.cancel, on_capturing_menu_closed=self.refresh_actions,
        )
        settings.on_change = self.settings_changed
        settings.live_baseline = self.live_baseline
        settings.baseline_stamp = self.baseline_stamp

    @property
    def layouts_on(self) -> bool:
        return bool(self.settings.layouts_enabled.value)

    @property
    def should_enable(self) -> bool:
        """The state to save: stopping by ourselves must not switch the mod off for good."""
        return bool(self.mod.is_enabled or self.stopped_reason)

    def live_baseline(self) -> dict[str, str] | None:
        """Return the native layout captured from the current player, while it is still accurate."""
        bindings = self.bindings
        pc = self.recovery.local_pc()
        if (pc is not None and pc.Pawn is not None and pc.PlayerInput is not None
                and bindings.ready and bindings.override_active and bindings.pi is not None
                and same_native(bindings.pi(), pc.PlayerInput) and not bindings.refresh
                and bindings.configuration() == bindings.config):
            return bindings.native
        return None

    def baseline_stamp(self) -> tuple:
        bindings = self.bindings
        return bindings.generation, bindings.ready, bindings.override_active, bindings.refresh

    # -- Enable, disable and faults -------------------------------------------------------------

    def enable(self) -> None:
        for other in get_ordered_mod_list():
            filename = getattr(other, 'settings_file', None)
            if (other is not self.mod and getattr(other, 'is_enabled', False) and filename is not None
                    and Path(filename).name.casefold() == '2controllercustomizer.json'):
                self._refuse('Controller Customizer is still enabled. Disable it, then enable Controller Manager.')
                return
        if self.bindings.drain_hook is not None or self.bindings.drain_stalled:
            self._refuse('Your previous controller layout is still being restored. Release all buttons for a '
                         'moment and try again, use Retry Pending Binding Restore, or restart the game.')
            return
        self._teardown()
        self.report.reset()
        self.stopped_reason = ''
        self._errors.clear()
        self._baseline_generation = -1
        self.look.invalidate_values()
        try:
            self._register_hooks()
            self.active = True
            self.refresh_actions()
            pc = self.recovery.local_pc()
            if pc is not None and pc.Pawn is not None and pc.PlayerInput is not None:
                self._attach_player(pc)
            self.request_sync(pc)
            self.report.info(f'enabled {self.mod.version}; custom bindings={self.layouts_on}')
        except Exception as exc:
            self.halt(exc)

    def disable(self) -> None:
        """Handle the user turning the mod off."""
        self.stopped_reason = ''
        self._teardown()

    def _refuse(self, reason: str) -> None:
        self.stopped_reason = reason
        self.mod.is_enabled = False
        self.menu.notify('Controller Manager not enabled', reason)

    def halt(self, exc: Exception) -> None:
        """Stop after an unrecoverable fault; the saved enabled state is kept for the next launch."""
        self.active = False
        self.stopped_reason = f'Stopped after an error: {type(exc).__name__}: {exc}'
        self.mod.is_enabled = False
        self.report.warn('stopped', self.stopped_reason)
        self._teardown()

    def _on_hook_error(self, tag: str, exc: Exception) -> None:
        frames = traceback.extract_tb(exc.__traceback__)
        where = f' at {Path(frames[-1].filename).name}:{frames[-1].lineno}' if frames else ''
        self.report.warn(f'hook_error:{tag}:{type(exc).__name__}', f'{tag}: {type(exc).__name__}: {exc}{where}')
        now = time.monotonic()
        self._errors.append(now)
        if len(self._errors) == self._ERROR_LIMIT and now - self._errors[0] < self._ERROR_WINDOW:
            self.halt(exc)

    def _teardown(self) -> None:
        if self._cleaning:
            return
        self._cleaning = True
        self.active = False
        errors: list[str] = []
        try:
            for label, step in (
                ('shortcuts', self.dispatch.cancel),
                ('dialogs', self.menu.close_dialogs),
                ('binding restore', self.bindings.disable),
                ('look', self.look.reset_state),
                ('player-input', self.pi_mux.clear),
            ):
                try:
                    step()
                except Exception as exc:
                    errors.append(f'{label}: {exc}')
            self.dispatch.reset_owner()
            errors.extend(f'hook: {exc}' for exc in self.hooks.clear())
            self._loaded = False
            self._pc = self._pi = None
            self.recovery.reset_all()
        finally:
            self._cleaning = False
        if errors:
            logging.warning(f'{PREFIX}: cleanup incomplete: {errors}')
        self.menu.panel.redraw_current()

    def _register_hooks(self) -> None:
        post = Type.POST_UNCONDITIONAL
        controller = 'WillowGame.WillowPlayerController:'
        self._register_optional('world', self._on_world, controller + 'WillowClientDisableLoadingMovie',
                                'WillowGame.WillowPlayerPawn:PostBeginPlay')
        if not self._register_optional('input-context', self._on_input_context,
                                       'WillowGame.WillowPlayerInput:PostChangeInputContext'):
            self.hooks.register(resolve_function_path(controller + 'UpdateInputContext'),
                                post, 'input-context-fallback', self._on_controller_context)
        if not self._register_optional('client-restart', self._on_client_restart,
                                       'Engine.PlayerController:ClientRestart', kind=Type.PRE):
            self.report.warn('restart_unavailable', 'ClientRestart unavailable; using normal lifecycle recovery')
        self._register_optional('lifecycle', self._on_possession, controller + 'Possess', controller + 'UnPossess')
        self._register_optional(
            'blocked', self._on_controller_state,
            controller + 'SetPause', controller + 'SetCinematicMode', controller + 'ClientSetCinematicMode',
            'Engine.PlayerController:IgnoreLookInput', 'Engine.PlayerController:ResetPlayerMovementInput',
        )
        self._register_optional('native-preset', self._on_native_preset, controller + 'ApplyControllerPreset')
        self._register_optional('native-rebinding', self._on_native_rebinding,
                                'WillowGame.WillowPlayerInput:SetControllerRebindings')
        self._register_optional('native-rebuild', self._on_native_rebuild, controller + 'SetupInputDevices')
        controller_class = unrealsdk.find_class('WillowPlayerController')
        self.hooks.register(function_path(controller_class, 'PreClientTravel'), Type.PRE, 'travel', self._on_travel)
        try:
            path = function_path(controller_class, 'OnControllerChanged')
        except ValueError:
            self.report.warn('controller_change', 'Controller-change event unavailable')
        else:
            self.hooks.register(path, Type.PRE, 'controller-change', self._on_controller_changed)

    def _register_optional(self, tag: str, callback: Any, *paths: str, kind: Any = Type.POST_UNCONDITIONAL) -> bool:
        """Hook whichever of these functions exist, returning whether any did."""
        found = False
        for path in paths:
            try:
                resolved = resolve_function_path(path)
            except ValueError:
                continue
            self.hooks.register(resolved, kind, f'{tag}:{path}', callback)
            found = True
        return found

    # -- Reacting to settings -------------------------------------------------------------------

    def settings_changed(self, kind: str) -> None:
        """Apply an edit. Never raises, so a runtime fault cannot also break the options menu."""
        try:
            self._apply_setting(kind)
        except Exception as exc:
            self._on_hook_error(f'settings:{kind}', exc)

    def _apply_setting(self, kind: str) -> None:
        if kind == 'look':
            self.look.invalidate_values()
            if self.active:
                self._configure_look(self.recovery.local_pc())
        elif kind == 'shortcuts':
            self.dispatch.configure(self.actions, self.settings.shortcuts)
            self._configure_input_hook()
        else:
            self.recovery.clear_context()
            self.bindings.invalidate_layout()
            if self.active and not self._syncing:
                if not self.layouts_on:
                    self.recovery.disarm_restart_recovery()
                    self.recovery.disarm_travel_resume()
                self._configure_input_hook()
                self.request_sync()

    def refresh_actions(self) -> tuple[Action, ...]:
        """Re-read which shortcut actions other mods currently offer."""
        try:
            self.actions, duplicates = discover(get_ordered_mod_list(), self.mod)
        except Exception as exc:
            self.report.warn('sdk_discovery', f'Mod shortcut discovery failed: {type(exc).__name__}: {exc}')
            return self.actions
        self.dispatch.configure(self.actions, self.settings.shortcuts)
        self._configure_input_hook()
        if duplicates:
            self.report.warn('sdk_duplicates', 'Mods share these action names, so their shortcuts are off: '
                             + ', '.join(duplicates[:3]) + (' ...' if len(duplicates) > 3 else ''))
        return self.actions

    def _configure_look(self, pc: Any) -> None:
        try:
            self.look.configure(pc)
        except Exception as exc:
            self.report.warn('look_unavailable', f'Look sensitivity unavailable: {type(exc).__name__}: {exc}')

    def _configure_input_hook(self) -> None:
        """Listen to physical buttons only while a layout or shortcut can use them.

        Never raises, since this also runs while the options page is being drawn.
        """
        try:
            if not self.active or not (self.layouts_on or self.dispatch.needs_input):
                self.hooks.remove_tags('physical-input')
            elif not self.hooks.has_tag('physical-input'):
                fn = unrealsdk.find_object('Function', 'WillowGame.WillowGameViewportClient:InputKey')
                params = function_params(fn)
                if (params.get('controllerid'), params.get('key'), params.get('eventtype')) != (
                        'IntProperty', 'NameProperty', 'ByteProperty'):
                    raise ValueError(f'InputKey signature changed: {params}')
                self.hooks.register(fn._path_name(), Type.PRE, 'physical-input', self._on_physical_input)
        except Exception as exc:
            self.report.warn('input_unavailable', f'Mod shortcuts unavailable: {type(exc).__name__}: {exc}')

    # -- Keeping the live layout in sync --------------------------------------------------------

    def _configure_binding_service(self) -> None:
        needed = self.active and self.bindings.needs_service(self.layouts_on)
        self.pi_mux.set_handler('binding-service', self._on_input_boundary if needed else None)

    def request_sync(self, pc: Any = None, defer: bool = False) -> None:
        if not self.active:
            return
        bindings = self.bindings
        dormant = not (
            self.layouts_on or bindings.last_enabled or bindings.applied or bindings.latent_applied is not None
            or bindings.compat.applied or bindings.refresh or bindings.retry or bindings.sync_pending
        )
        if not dormant and not defer:
            self.sync(pc)
        self._configure_binding_service()

    def _on_input_boundary(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self.recovery.local_pc()
        if pc is None or not same_native(obj, pc.PlayerInput):
            return
        self.sync(pc, boundary=True)
        self._configure_binding_service()

    def sync(self, pc: Any = None, boundary: bool = False) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            self._sync(pc if pc is not None else self.recovery.local_pc(), boundary)
        finally:
            self._syncing = False

    def _sync(self, pc: Any, boundary: bool) -> None:
        pi = getattr(pc, 'PlayerInput', None)
        if pi is None:
            return
        enabled, bindings = self.layouts_on, self.bindings
        if pc.Pawn is None:
            if self._loaded and bindings.ready and (not enabled or bindings.applied or bindings.override_active):
                bindings.sync(False, 'foot', self.settings.choices(), False, boundary=boundary)
            return
        if not self._loaded or not same_native(self._pc(), pc) or not same_native(self._pi(), pi):
            self.recovery.clear_menus()
            self._attach_player(pc)
        try:
            self._adopt_baseline()
            bindings.sync(
                enabled, self.recovery.context(pc) if enabled else 'foot', self.settings.choices(),
                enabled and self.recovery.ui_blocked(), boundary=boundary,
            )
            self._adopt_baseline()
        except Exception as exc:
            bindings.issue = f'Layout changes stopped: {type(exc).__name__}: {exc}'
            bindings.paused = True
            self.report.warn('binding_stopped', bindings.issue)
            try:
                bindings.disable()
            except Exception as cleanup:
                self.report.warn('binding_cleanup', f'Layout cleanup unavailable: {cleanup}')

    def _adopt_baseline(self) -> None:
        if self.bindings.ready and self._baseline_generation != self.bindings.generation:
            self.settings.adopt_baseline(self.bindings.native)
            self._baseline_generation = self.bindings.generation

    def _attach_player(self, pc: Any) -> None:
        for name, kind, tag, callback in (
            ('PlayMovie', Type.PRE, 'menu-open-pre', self.recovery.movie_pre),
            ('PlayMovie', Type.POST_UNCONDITIONAL, 'menu-open-post', self.recovery.movie_post),
            ('Movie_OnClosed', Type.POST_UNCONDITIONAL, 'menu-close', self.recovery.movie_closed),
        ):
            self.hooks.register(find_function(pc.GFxUIManager, name)._path_name(), kind, tag, callback)
        self._pc, self._pi = WeakPointer(pc), WeakPointer(pc.PlayerInput)
        self._loaded = True
        self.recovery.clear_context()
        self.recovery.clear_pawn_cache()
        self.look.reset_state()
        self.bindings.attach(pc, override=self.layouts_on)
        self.recovery.probe_vehicle_function(pc)
        self.recovery.context(pc, force=True)
        self.recovery.refresh_blocked(pc)
        self._configure_look(pc)

    # -- Gameplay events ------------------------------------------------------------------------

    def _local_pc_for(self, obj: Any) -> Any:
        """Return the local controller if `obj` is it, ignoring split-screen and remote players."""
        pc = self.recovery.local_pc()
        return pc if same_native(obj, pc) else None

    def _on_physical_input(self, obj: Any, args: Any, ret: Any, func: Any) -> Any:
        try:
            consumed = self.dispatch.handle_physical_input(obj, args, self.recovery.local_pc, self._shortcuts_ready)
        except Exception:
            self.dispatch.cancel()
            raise
        if consumed is None and self.layouts_on:
            self.recovery.button_input_sanity(obj, args)
        return consumed

    def _shortcuts_ready(self, pc: Any, pi: Any) -> bool:
        return (
            pc.Pawn is not None and pi is not None and not self.recovery.ui_blocked()
            and not getattr(pc, 'bCinematicMode', False) and not pc.IsLoadingMoviePlaying()
        )

    def _on_input_context(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self.recovery.local_pc()
        if pc is not None and same_native(obj, pc.PlayerInput):
            self.recovery.note_restart_ready()
            self._refresh_context(pc)

    def _on_controller_context(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self._local_pc_for(obj)
        if pc is not None:
            self._refresh_context(pc)

    def _refresh_context(self, pc: Any) -> None:
        if pc.Pawn is None:
            self.recovery.clear_context()
        else:
            self.recovery.context(pc, force=True)
        self._configure_look(pc)
        self.request_sync(pc)

    def _on_controller_state(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self._local_pc_for(obj)
        if pc is not None:
            self.recovery.refresh_blocked(pc)

    def _on_possession(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self._local_pc_for(obj)
        if pc is None:
            return
        self.dispatch.cancel()
        self.recovery.clear_pawn_cache()
        self._refresh_context(pc)

    def _on_client_restart(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        if self._local_pc_for(obj) is not None:
            self.recovery.arm_restart_recovery(self._loaded)

    def _on_world(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self.recovery.local_pc()
        if pc is None:
            return
        spawned = same_native(obj, pc.Pawn)
        if not spawned and not same_native(obj, pc):
            return
        self.dispatch.cancel()
        self.menu.leave()
        self.refresh_actions()
        self.recovery.clear_menus()
        self._mark_native_rebuild(pc, defer=False)
        if spawned:
            self.recovery.arm_restart_recovery(self._loaded)

    def _on_travel(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        if self._local_pc_for(obj) is not None:
            self.recovery.disarm_travel_resume()
            self.dispatch.cancel()
            self.settings.flush()

    def _on_controller_changed(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self._local_pc_for(obj)
        if pc is not None and self.recovery.matches_local_controller(pc, args.ControllerId):
            self.dispatch.cancel()
            self.menu.close_dialogs()

    # -- The game rebuilding its own input table ------------------------------------------------

    def _on_native_preset(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        if ret is not False and self.bindings.override_active and self._local_pc_for(obj) is not None:
            self.bindings.note_external_native_change()

    def _on_native_rebinding(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self.recovery.local_pc()
        if self.bindings.override_active and pc is not None and same_native(obj, pc.PlayerInput):
            self.bindings.note_external_native_change()

    def _on_native_rebuild(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self._local_pc_for(obj)
        if pc is None:
            return
        bindings = self.bindings
        try:
            if (self.layouts_on and bindings.ready and bindings.override_active and bindings.pi is not None
                    and same_native(bindings.pi(), pc.PlayerInput) and bindings.adopt_external_native_rebuild()):
                self.recovery.clear_context()
                self.recovery.clear_pawn_cache()
                self.request_sync(pc)
                return
        except Exception as exc:
            self.report.warn('native_rebuild', f'Native controller rebuild recovery failed: {exc}')
        self._mark_native_rebuild(pc, defer=True)

    def _mark_native_rebuild(self, pc: Any, *, defer: bool) -> None:
        if pc.PlayerInput is None:
            return
        self.bindings.refresh = True
        self.bindings.compat_refresh = True
        self.bindings.invalidate_rows()
        self.recovery.clear_context()
        self.recovery.clear_pawn_cache()
        clear_schema_cache()
        self.request_sync(pc, defer=defer)

    def retry_pending_restore(self) -> None:
        """Try again to hand the input table back after an interrupted disable."""
        if self.active or not self.bindings.can_retry_restore:
            return
        try:
            # The recorded hook may have stopped receiving callbacks. Replace it once
            # and wait for two fresh released-input boundaries before restoring.
            self.bindings.cancel_drain()
            self.bindings.disable()
        except Exception as exc:
            self.report.warn('binding_drain_retry', f'Binding cleanup retry unavailable: {type(exc).__name__}: {exc}')
