"""Travel/ClientRestart recovery, menu capture tracking, and stale-edge sanity."""
from __future__ import annotations

import time
from typing import Any

import unrealsdk
from mods_base import EInputEvent, get_pc
from unrealsdk.unreal import WeakPointer

from .core_hooks import PlayerInputMux, find_function, object_address, require_obj_prop, same_native
from .layout import FROM_SHORT, KEY_SET, SHORT, canonical


class RecoveryController:
    """Tracks context/blocking state, UI capture blocks, travel pulses, and restart recovery."""

    _CAPTURING_NAMES = (
        'frontend', 'pause', 'option', 'bank', 'stash', 'storage',
        'customization', 'vending', 'vehiclespawn', 'dialog',
        'inventory', 'statusmenu', 'training',
    )

    def __init__(self, pi_mux: PlayerInputMux, bindings, get_active, get_layouts_enabled,
                 is_panel_modal, get_context_choices, request_sync, log, warn,
                 on_menu_opened=None, on_capturing_menu_closed=None) -> None:
        self.pi_mux = pi_mux
        self.bindings = bindings
        self._get_active = get_active
        self._get_layouts_enabled = get_layouts_enabled
        self._is_panel_modal = is_panel_modal
        self._get_context_choices = get_context_choices
        self._request_sync = request_sync
        self.log = log
        self.warn = warn
        self._on_menu_opened = on_menu_opened
        self._on_capturing_menu_closed = on_capturing_menu_closed

        self._menus: dict[int, WeakPointer] = {}
        self._opening_managers: list[WeakPointer] = []
        self._menu_cleanup_due = 0.0
        self._menu_cleanup_interval = 1.0
        self._context_cache = None
        self._active_context: str | None = None
        self._blocked_cache: bool | None = None
        self._pawn_classes: dict[int, tuple[WeakPointer, bool, bool]] = {}
        self._vehicle_name: str | None = None
        self._vehicle_kwargs: dict[str, bool] = {}

        self.restart_rebind_armed = False
        self.restart_rebind_ready = 0
        self.restart_rebind_started = 0.0
        self.travel_resume_armed = False
        self.travel_resume_pending = False
        self.travel_resume_running = False

    def reset_all(self) -> None:
        self._menus.clear()
        self._opening_managers.clear()
        self._menu_cleanup_due = 0.0
        self.clear_context()
        self._pawn_classes.clear()
        self._vehicle_name = None
        self._vehicle_kwargs = {}
        self.disarm_restart_recovery()
        self.disarm_travel_resume()

    @staticmethod
    def local_pc() -> Any:
        try:
            return get_pc(possibly_loading=True)
        except (IndexError, AttributeError):
            return None  # The engine has no local player yet, as during startup.

    @staticmethod
    def matches_local_controller(pc: Any, event_id: Any) -> bool:
        if event_id is None:
            return True
        getter = getattr(pc, 'GetMyControllerId', None)
        if callable(getter):
            try:
                return int(event_id) == int(getter())
            except (TypeError, ValueError):
                return False
        local_id = getattr(getattr(pc, 'Player', None), 'ControllerId', None)
        if local_id is None:
            return True
        return int(event_id) == int(local_id)

    @staticmethod
    def native_pause_or_loading(pc: Any) -> bool:
        return (
            pc.IsLoadingMoviePlaying()
            or getattr(getattr(pc, 'WorldInfo', None), 'Pauser', None) is not None
        )

    def clear_context(self) -> None:
        self._context_cache = None
        self._blocked_cache = None
        self._active_context = None

    def clear_pawn_cache(self) -> None:
        self._pawn_classes.clear()

    def probe_vehicle_function(self, pc: Any) -> None:
        self._vehicle_name = None
        self._vehicle_kwargs = {}
        try:
            fn = find_function(pc, 'IsUsingVehicle')
            result = next(p for p in fn._properties() if int(p.PropertyFlags) & 0x400)
            required = [
                p for p in fn._properties()
                if (int(p.PropertyFlags) & 0x80) and not (int(p.PropertyFlags) & 0x400)
                and not (int(p.PropertyFlags) & 0x10)
            ]
            if (str(result.Class.Name) == 'BoolProperty'
                    and all(str(p.Name) == 'IncludeAttachedRiders' and str(p.Class.Name) == 'BoolProperty' for p in required)):
                self._vehicle_name = str(fn.Name)
                self._vehicle_kwargs = {str(p.Name): True for p in required}
        except (AttributeError, ValueError, StopIteration):
            pass

    def context(self, pc: Any, force: bool = False) -> str:
        pawn = pc.Pawn
        key = (pc._get_address(), pawn._get_address() if pawn is not None else None)
        if not force and self._context_cache is not None and self._context_cache[0] == key:
            self._active_context = self._context_cache[1]
            return self._active_context
        value = self._context_raw(pc, pawn)
        self._context_cache = (key, value)
        self._active_context = value
        return value

    def active_or_context(self, pc: Any) -> str:
        if self._active_context in ('foot', 'vehicle'):
            return self._active_context
        return self.context(pc)

    def _context_raw(self, pc: Any, pawn: Any) -> str:
        if pawn is None:
            return 'foot'
        cls = pawn.Class
        address = cls._get_address()
        cached = self._pawn_classes.get(address)
        if cached is None or cached[0]() is None:
            vehicle = any('Vehicle' in str(parent.Name) for parent in cls._superfields())
            try:
                require_obj_prop(pawn, 'DrivenVehicle', 'ObjectProperty')
                driven = True
            except (AttributeError, ValueError):
                driven = False
            if len(self._pawn_classes) >= 32:
                self._pawn_classes.clear()
            cached = (WeakPointer(cls), vehicle, driven)
            self._pawn_classes[address] = cached
        if cached[1]:
            return 'vehicle'
        if cached[2] and pawn.DrivenVehicle is not None:
            return 'vehicle'
        if self._vehicle_name is not None:
            with unrealsdk.hooks.prevent_hooking_direct_calls():
                if bool(getattr(pc, self._vehicle_name)(**self._vehicle_kwargs)):
                    return 'vehicle'
        return 'foot'

    def refresh_blocked(self, pc: Any) -> bool:
        self._blocked_cache = (
            bool(getattr(pc, 'bCinematicMode', False))
            or bool(getattr(pc, 'bIgnoreLookInput', False))
            or getattr(getattr(pc, 'WorldInfo', None), 'Pauser', None) is not None
        )
        return self._blocked_cache

    def look_blocked(self, pc: Any, pawn: Any = None) -> bool:
        if self.ui_blocked() or pawn is None:
            return True
        if self._blocked_cache is None:
            self.refresh_blocked(pc)
        return bool(self._blocked_cache)

    def is_capturing_movie(self, movie: Any) -> bool:
        name = str(movie.Class.Name).lower()
        if any(s in name for s in self._CAPTURING_NAMES):
            return True
        try:
            require_obj_prop(movie, 'bCaptureInput', 'BoolProperty')
            return bool(movie.bCaptureInput)
        except (AttributeError, ValueError):
            return False

    def ui_blocked(self) -> bool:
        if self._opening_managers:
            return True
        if self._menus:
            now = time.monotonic()
            if now >= self._menu_cleanup_due:
                for address, pointer in tuple(self._menus.items()):
                    if pointer() is None:
                        self._menus.pop(address, None)
                self._menu_cleanup_due = now + self._menu_cleanup_interval
            if self._menus:
                return True
        return False

    def clear_menus(self) -> None:
        self._menus.clear()

    def movie_pre(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self.local_pc()
        if self._get_active() and pc is not None and same_native(obj, pc.GFxUIManager):
            self._opening_managers.append(WeakPointer(obj))
            self._request_sync(pc)

    def movie_post(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        popped = False
        for idx in range(len(self._opening_managers) - 1, -1, -1):
            mgr = self._opening_managers[idx]()
            if mgr is None or same_native(mgr, obj):
                self._opening_managers.pop(idx)
                popped = True
                break
        if not popped and self._opening_managers:
            self._opening_managers.pop()

        pc = self.local_pc()
        if not self._get_active() or pc is None or not same_native(obj, pc.GFxUIManager):
            return
        addr = object_address(ret)
        if addr is not None and self.is_capturing_movie(ret):
            self._menus[addr] = WeakPointer(ret)
            if self._on_menu_opened is not None:
                self._on_menu_opened()
            if not self._get_active() or not same_native(pc, self.local_pc()):
                return
        self._request_sync(pc)

    def movie_closed(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        pc = self.local_pc()
        if not self._get_active() or pc is None or not same_native(obj, pc.GFxUIManager):
            return
        movie = getattr(args, 'Movie', None)
        addr = object_address(movie)
        if addr is not None:
            self._menus.pop(addr, None)
        if movie is not None and self.is_capturing_movie(movie) and self._on_capturing_menu_closed is not None:
            self._on_capturing_menu_closed()
        self._request_sync(pc)

    def arm_travel_resume(self) -> None:
        if self.travel_resume_armed or self.travel_resume_pending or self.travel_resume_running:
            return
        self.travel_resume_armed = True

    def disarm_travel_resume(self) -> None:
        self.travel_resume_armed = False
        self.travel_resume_pending = False

    def on_layout_committed(self, context, mapping, enabled: bool) -> None:
        if not enabled:
            self.disarm_travel_resume()
            return
        if not self.travel_resume_armed:
            return
        self.travel_resume_armed = False
        self.travel_resume_pending = True

    def apply_travel_resume_pulse(self, pc: Any) -> None:
        """Replay pause/menu close state without opening or rendering a menu."""
        if not self.travel_resume_pending or self.travel_resume_running:
            return
        self.travel_resume_pending = False
        self.travel_resume_running = True
        failures: list[str] = []
        try:
            try:
                pc.SetGFxPauseMenuOpenState(True)
            except Exception as exc:
                failures.append(f'pause-open:{type(exc).__name__}')
            finally:
                try:
                    pc.SetGFxPauseMenuOpenState(False)
                except Exception as exc:
                    failures.append(f'pause-close:{type(exc).__name__}')

            def observed_menu_count():
                try:
                    return int(pc.PlayerReplicationInfo.bGFxMenuOpen)
                except Exception:
                    return None

            count_before = observed_menu_count()
            open_completed = False
            try:
                pc.GFxMenuOpened()
                open_completed = True
            except Exception as exc:
                failures.append(f'gfx-open:{type(exc).__name__}')
            finally:
                count_after = observed_menu_count() if not open_completed else None
                increment_seen = (
                    count_before is not None and count_after is not None and count_after > count_before
                )
                if open_completed or increment_seen:
                    try:
                        pc.GFxMenuClosed()
                    except Exception as exc:
                        failures.append(f'gfx-close:{type(exc).__name__}')
                else:
                    failures.append('gfx-open-unverified; no synthetic close issued')

            ui = getattr(pc, 'GFxUIManager', None)
            if ui is not None:
                try:
                    ui.UpdateFocus()
                except Exception as exc:
                    failures.append(f'focus:{type(exc).__name__}')
                try:
                    ui.UpdatePause()
                except Exception as exc:
                    failures.append(f'pause-update:{type(exc).__name__}')

            if failures:
                self.warn('travel_resume_partial',
                          'Post-travel controller resume pulse was partial: ' + ', '.join(failures))
        finally:
            self.travel_resume_running = False

    def configure_restart_recovery(self) -> None:
        cb = self.restart_recovery_boundary if (self._get_active() and self.restart_rebind_armed) else None
        self.pi_mux.set_handler('restart-recovery', cb)

    def disarm_restart_recovery(self) -> None:
        self.restart_rebind_armed = False
        self.restart_rebind_ready = 0
        self.restart_rebind_started = 0.0
        self.configure_restart_recovery()

    def arm_restart_recovery(self, loaded: bool) -> None:
        if not self._get_active() or not self._get_layouts_enabled() or not loaded:
            return
        if self.restart_rebind_armed:
            return
        self.restart_rebind_armed = True
        self.restart_rebind_ready = 0
        self.restart_rebind_started = time.monotonic()
        self.configure_restart_recovery()

    def note_restart_ready(self) -> None:
        if self.restart_rebind_armed:
            self.restart_rebind_ready = max(self.restart_rebind_ready, 1)

    def post_context_input_cleanup(self, pc: Any) -> None:
        if not self._get_layouts_enabled():
            return
        pi = getattr(pc, 'PlayerInput', None)
        if pi is None:
            return
        try:
            pi.ReleasePressedButtons()
            current_context = getattr(pi, 'CurrentInputContextName', None)
            if current_context is not None and str(current_context).casefold() not in ('', 'none'):
                pi.SetInputContext(current_context, True)
            pi.ResetButtonState('ActionSkill')
            pi.ReleasePressedButtons()
            repaired = []
            if (self.bindings.ready and self.bindings.pi is not None
                    and same_native(self.bindings.pi(), pi) and self.bindings.released is not None):
                for key, row in self.bindings.rows().items():
                    if int(row.State) != self.bindings.released:
                        row.State = self.bindings.released
                        row.LastPressedTime = -1.0
                        repaired.append(SHORT[key])
            if repaired:
                self.log('Restart-context input cleanup repaired managed rows: ' + ', '.join(repaired))
            else:
                self.log('Restart-context native pressed/latent input state cleared')
        except Exception as exc:
            self.warn('post_context_input_cleanup',
                      f'Post-context input cleanup unavailable: {type(exc).__name__}: {exc}')

    def restart_recovery_boundary(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        if not self.restart_rebind_armed:
            self.configure_restart_recovery()
            return
        if not self._get_active() or not self._get_layouts_enabled():
            self.disarm_restart_recovery()
            return
        pc = self.local_pc()
        pi = getattr(pc, 'PlayerInput', None)
        if pi is None or not same_native(obj, pi):
            return
        pawn = getattr(pc, 'Pawn', None)
        if pawn is None or self._is_panel_modal() or self.ui_blocked() or self.native_pause_or_loading(pc):
            self.restart_rebind_ready = 0
            return
        driven = None
        try:
            require_obj_prop(pawn, 'DrivenVehicle', 'ObjectProperty')
            driven = getattr(pawn, 'DrivenVehicle', None)
        except (AttributeError, ValueError):
            pass
        timed_out = (time.monotonic() - self.restart_rebind_started) >= 1.0
        if driven is not None and not timed_out:
            self.restart_rebind_ready = 0
            return
        self.restart_rebind_ready += 1
        if self.restart_rebind_ready < 2:
            return
        try:
            if not self.bindings.ready or self.bindings.pi is None or not same_native(self.bindings.pi(), pi):
                self.restart_rebind_ready = 0
                return
            if not self.bindings.idle(self.bindings.rows()):
                self.restart_rebind_ready = 0
                return
            if (not self._get_active() or not self.restart_rebind_armed or not self._get_layouts_enabled()
                    or not same_native(pi, getattr(pc, 'PlayerInput', None))
                    or not same_native(self.bindings.pi() if self.bindings.pi is not None else None, pi)):
                self.restart_rebind_ready = 0
                return
            self.restart_rebind_armed = False
            self.restart_rebind_ready = 0
            self.restart_rebind_started = 0.0
            if not self.bindings.rebuild_native_override():
                return
            if (self._get_active() and self._get_layouts_enabled() and self.bindings.ready
                    and self.bindings.pi is not None
                    and same_native(pi, getattr(pc, 'PlayerInput', None))
                    and same_native(self.bindings.pi(), pi)):
                self.arm_travel_resume()
                self.post_context_input_cleanup(pc)
                self._request_sync(pc)
        except Exception as exc:
            self.restart_rebind_armed = False
            self.restart_rebind_ready = 0
            self.restart_rebind_started = 0.0
            self.warn('restart_recovery_failed',
                      f'Restart input recovery stopped: {type(exc).__name__}: {exc}')
        finally:
            if not self.restart_rebind_armed:
                self.configure_restart_recovery()

    def button_input_sanity(self, obj: Any, args: Any) -> None:
        """Repair stale native button state immediately before a fresh physical press."""
        if not self._get_active() or getattr(args, 'EventType', None) != EInputEvent.IE_Pressed:
            return
        key = canonical(getattr(args, 'Key', ''))
        if key not in KEY_SET:
            return
        pc = self.local_pc()
        pi = getattr(pc, 'PlayerInput', None)
        if pi is None:
            return
        player = getattr(pc, 'Player', None)
        if not same_native(obj, getattr(player, 'ViewportClient', None)):
            return
        if not self.matches_local_controller(pc, getattr(args, 'ControllerId', None)):
            return
        if self._is_panel_modal() or self.ui_blocked():
            return
        if not self.bindings.ready or self.bindings.pi is None or not same_native(self.bindings.pi(), pi):
            return
        if not self.bindings.override_active or self.bindings.paused or self.bindings._native_transition_pending:
            return
        if self.travel_resume_pending:
            if self.native_pause_or_loading(pc):
                return
            self.apply_travel_resume_pulse(pc)
            if (not self._get_active() or not self._get_layouts_enabled()
                    or self._is_panel_modal() or self.ui_blocked()
                    or not same_native(pi, getattr(pc, 'PlayerInput', None))
                    or not self.bindings.ready or not self.bindings.override_active
                    or self.bindings.paused or self.bindings._native_transition_pending
                    or self.bindings.pi is None or not same_native(self.bindings.pi(), pi)):
                return
        old_state = self.bindings.recover_stale_press(key)
        if old_state is not None:
            self.log(f'Recovered stale native button state: {SHORT[key]} ({old_state} -> Released)')
        try:
            ctx = self.context(pc)
            mapping = self.bindings.resolved_layout(ctx, self._get_context_choices()[ctx])
            if mapping.get(FROM_SHORT['LB']) == key:
                pi.ResetButtonState('ActionSkill')
        except Exception as exc:
            self.warn('action_skill_edge_reset',
                      f'Action-skill input edge reset unavailable: {type(exc).__name__}: {exc}')
