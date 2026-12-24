"""Every persisted option, the edits made to them, and the atomic settings file."""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from mods_base import BoolOption, ButtonOption, Game, GroupedOption, HiddenOption, SpinnerOption

from . import layout
from .layout import CONTEXTS, KEYS, SHORT
from .shortcuts import Assignments, Shortcut

IS_TPS = Game.get_current() == Game.TPS

_FOOT_LABELS = dict(zip(KEYS, (
    'Jump', 'Crouch', 'Reload / Use', 'Weapon Swap', 'Action Skill', 'Grenade',
    'Aim', 'Fire', 'Sprint', 'Melee', 'Weapon 1', 'Weapon 2', 'Weapon 3', 'Weapon 4',
)))
_VEHICLE_LABELS = dict(zip(KEYS, (
    'Switch Seats', 'Exit Vehicle', 'Use / Enter Seat', 'Y (Other)',
    'Vehicle Boost', 'Vehicle Handbrake', 'Weapon Alt-Fire', 'Fire Vehicle Weapon',
    'Vehicle Horn', 'Rear View', 'D-pad Up (Other)', 'D-pad Down (Other)',
    'D-pad Left (Other)', 'D-pad Right (Other)',
)))
if IS_TPS:
    _FOOT_LABELS.update(XboxTypeS_A='Jump / Air Boost', XboxTypeS_B='Crouch / Slam')
    _VEHICLE_LABELS.update(
        XboxTypeS_A='Switch Seats (Moon Buggy)', XboxTypeS_X='Enter Vehicle Seat',
        XboxTypeS_LeftShoulder='Boost / Hover Jump', XboxTypeS_RightShoulder='Handbrake / Stingray Slam',
        XboxTypeS_LeftTrigger='Secondary Fire', XboxTypeS_RightTrigger='Primary Fire',
    )
ACTION_LABELS = {'foot': _FOOT_LABELS, 'vehicle': _VEHICLE_LABELS}
CONTEXT_TITLES = {'foot': 'Walking', 'vehicle': 'Driving'}

SENSITIVITY_CHOICES = [f'{step / 20:.2f}' for step in range(101)]
SENSITIVITY_LABELS = {
    'hip_x': ('Hip Horizontal Sensitivity', 'Horizontal look speed while not aiming down sights.'),
    'hip_y': ('Hip Vertical Sensitivity', 'Vertical look speed while not aiming down sights.'),
    'ads_x': ('ADS Horizontal Sensitivity', 'Horizontal look speed while aiming down sights.'),
    'ads_y': ('ADS Vertical Sensitivity', 'Vertical look speed while aiming down sights.'),
    'vehicle_x': ('Look Horizontal Sensitivity', 'Horizontal look speed while driving.'),
    'vehicle_y': ('Look Vertical Sensitivity', 'Vertical look speed while driving.'),
}
CONTEXT_SENSITIVITIES = {'foot': ('hip_x', 'hip_y', 'ads_x', 'ads_y'), 'vehicle': ('vehicle_x', 'vehicle_y')}


def _assign(option: Any, value: Any) -> None:
    """Set an option's value without re-entering its change callback."""
    object.__setattr__(option, 'value', value)


def _sensitivity_text(value: Any) -> str | None:
    """Clamp and round to a selectable step, or None if this isn't a finite number."""
    try:
        parsed = float(str(value).removesuffix('x'))
    except ValueError:
        return None
    return SENSITIVITY_CHOICES[round(min(5.0, max(0.0, parsed)) * 20)] if math.isfinite(parsed) else None


class SensitivityOption(SpinnerOption):
    """Decimal sensitivity selector preserving the historical float JSON format."""

    def _to_json(self) -> float:
        return float(self.value)

    def _from_json(self, value: Any) -> None:
        text = _sensitivity_text(value)
        if text is not None:
            _assign(self, text)


class BindingOption(ButtonOption):
    """One action's saved button. Never drawn directly: the panel's rows display it."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.value = 'Default'

    def _to_json(self) -> str:
        return self.value

    def _from_json(self, value: Any) -> None:
        self.value = value if value in layout.VALUES else 'Default'


def write_text_atomic(path: Path, text: str) -> None:
    """Replace a file in one step, so a crash can never leave a truncated settings file."""
    with tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp', delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(3):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                # Antivirus and cloud-sync tools briefly lock files they have just noticed.
                if attempt == 2:
                    raise
                time.sleep(0.02)
    finally:
        temporary.unlink(missing_ok=True)


def migrate_settings(settings_dir: str | Path, warn) -> None:
    """Copy 2ControllerManagerBeta.json forward once, without overwriting ControllerManager.json."""
    old = Path(settings_dir) / '2ControllerManagerBeta.json'
    new = Path(settings_dir) / 'ControllerManager.json'
    if new.exists() or not old.is_file():
        return
    try:
        write_text_atomic(new, old.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError) as exc:
        warn('settings_migration', f'Beta settings migration skipped: {exc}')


class Settings:
    """Single owner of the saved configuration.

    Edits take effect in memory immediately, notify `on_change(kind)` with 'layout', 'look' or
    'shortcuts', then save. A failed save keeps the edit, and is retried by the next save or flush.
    """

    def __init__(self, warn) -> None:
        self.warn = warn
        self.on_change = lambda kind: None
        # Supplied by the runtime: the verified in-game button layout, or None if not known yet.
        self.live_baseline = lambda: None
        # Changes whenever `live_baseline` might return something else.
        self.baseline_stamp = lambda: None

        self.shortcuts = Assignments()
        self.revision = 0
        self._loading = False
        self._dirty = False
        self._path: Path | None = None
        self._written: str | None = None
        self._read_enabled = lambda: None
        self._choices_cache: dict[str, dict[str, str]] | None = None
        self._display_cache: tuple | None = None

        self.layouts_enabled = BoolOption(
            identifier='layouts_enabled', value=False, display_name='Use Custom Bindings',
            description='Use separate Walking and Driving layouts. Menu controls stay unchanged; '
                        'changes wait for held buttons to release.',
            on_change_anytime=self._toggled,
        )
        self.auto_swap = BoolOption(
            identifier='auto_swap', value=True, display_name='Auto-Swap Conflicts',
            description='When two actions share a button, move the displaced action to the previous button. '
                        'Otherwise leave it Unbound.',
            on_change_anytime=self._toggled,
        )
        self.bindings = {
            context: {
                key: BindingOption(identifier=key, display_name=label, is_hidden=True)
                for key, label in ACTION_LABELS[context].items()
            }
            for context in CONTEXTS
        }
        self.sensitivity = {
            key: SensitivityOption(
                identifier=key, value='1.00', choices=SENSITIVITY_CHOICES, wrap_enabled=False,
                display_name=label, description=description, is_hidden=True,
            )
            for key, (label, description) in SENSITIVITY_LABELS.items()
        }
        self.layout_state = HiddenOption(identifier='layout_state', value={})
        self.shortcut_state = HiddenOption(identifier='sdk_assignments', value=self.shortcuts.json())
        self.options = [
            GroupedOption(identifier='capabilities', display_name='Controls',
                          children=[self.layouts_enabled, self.auto_swap]),
            *(
                GroupedOption(identifier=context, display_name=CONTEXT_TITLES[context], children=[
                    *(self.sensitivity[key] for key in CONTEXT_SENSITIVITIES[context]),
                    *self.bindings[context].values(),
                ])
                for context in CONTEXTS
            ),
            self.layout_state, self.shortcut_state,
        ]

    # -- Loading and saving ---------------------------------------------------------------------

    def load(self, path: Path, read_enabled) -> bool:
        """Load the settings file, returning whether the mod was saved as enabled."""
        self._path = path
        self._read_enabled = read_enabled
        self._loading = True
        try:
            data = self._read(path)
            imported = data is None and self._import_customizer(path.parent)
            if data is not None:
                self._load_options(data.get('options'))
            self._load_shortcuts()
        finally:
            self._loading = False
        for kind in ('layout', 'look', 'shortcuts'):
            self._changed(kind, save=False)
        if imported:
            self.save()
        return bool(data and data.get('enabled', False))

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            text = path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return None
        except OSError as exc:
            # Possibly only locked for a moment: never overwrite settings we could not look at.
            self._path = None
            self.warn('settings_locked', f'Settings could not be opened ({exc}); using defaults, and '
                                         'nothing will be saved until the game restarts')
            return {}
        except UnicodeDecodeError as exc:
            problem = str(exc)
        else:
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    self._written = text
                    return data
                problem = 'not a settings object'
            except ValueError as exc:
                problem = str(exc)
        backup = path.with_name(path.name + '.corrupt')
        try:
            os.replace(path, backup)
            self.warn('settings_corrupt', f'Settings were unreadable ({problem}); defaults loaded, '
                                          f'original kept as {backup.name}')
        except OSError as exc:
            self.warn('settings_corrupt', f'Settings are unreadable ({problem}) and could not be set aside: {exc}')
        return {}

    def _load_options(self, saved: Any) -> None:
        from mods_base.settings import load_options_dict
        try:
            load_options_dict(self.options, saved if isinstance(saved, dict) else {})
        except (TypeError, ValueError, AttributeError) as exc:
            self.warn('settings_partial', f'Some saved options were invalid and use defaults: {exc}')

    def _import_customizer(self, folder: Path) -> bool:
        source = folder / '2ControllerCustomizer.json'
        if not source.is_file():
            return False
        try:
            options = json.loads(source.read_text(encoding='utf-8'))['options']
            if not all(group in options for group in ('foot', 'vehicle', 'capabilities')):
                raise ValueError('settings are incomplete')
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.warn('native_import', f'Existing Controller Customizer settings not imported: {exc}')
            return False
        self._load_options(options)
        return True

    def _load_shortcuts(self) -> None:
        try:
            self.shortcuts = Assignments(self.shortcut_state.value)
        except (ValueError, TypeError) as exc:
            self.warn('sdk_settings', f'Invalid saved shortcuts ignored: {exc}')
            self.shortcuts = Assignments()
        else:
            if self.shortcuts.rejected:
                self.warn('sdk_settings', f'Ignored {self.shortcuts.rejected} invalid shortcuts; others kept')
        try:
            layout.state(self.layout_state.value)
        except (ValueError, TypeError) as exc:
            self.warn('layout_state', f'Invalid saved layout details ignored: {exc}')
            self.layout_state.value = {}

    def save(self) -> bool:
        """Write the settings file if its contents changed. Never raises: this runs in SDK menu hooks."""
        if self._loading or self._path is None:
            return False
        from mods_base.settings import create_options_dict
        self._dirty = True
        try:
            data: dict[str, Any] = {'options': create_options_dict(self.options)}
            enabled = self._read_enabled()
            if enabled is not None:
                data['enabled'] = enabled
            text = json.dumps(data, indent=4) + '\n'
            if text != self._written or not self._path.is_file():
                write_text_atomic(self._path, text)
                self._written = text
        except (OSError, TypeError, ValueError) as exc:
            self.warn('settings_save', 'Settings could not be saved; changes stay active and '
                                       f'saving will be retried: {exc}')
            return False
        self._dirty = False
        return True

    def flush(self) -> None:
        """Write edits whose save was deferred or failed."""
        if self._dirty:
            self.save()

    def _changed(self, kind: str, *, save: bool = True) -> None:
        self.revision += 1
        if kind == 'layout':
            self._choices_cache = self._display_cache = None
        self.on_change(kind)
        if save:
            self.save()

    def _toggled(self, option: Any, value: Any) -> None:
        # Must not raise: mods_base would then stop reporting any later change to this option.
        if not self._loading:
            _assign(option, bool(value))
            self._changed('layout')

    # -- Layout edits ---------------------------------------------------------------------------

    def choices(self) -> dict[str, dict[str, str]]:
        """Return {context: {action: saved button}}; the same object until something changes."""
        if self._choices_cache is None:
            self._choices_cache = {
                context: {key: option.value for key, option in group.items()}
                for context, group in self.bindings.items()
            }
        return self._choices_cache

    def baseline(self) -> dict[str, str] | None:
        """Return the native button layout edits are resolved against, if one was ever verified."""
        live = self.live_baseline()
        if live is not None:
            return live
        saved = self.layout_state.value
        return (saved.get('baseline') or None) if saved.get('version') == 3 else None

    def _store_layout(self, choices: dict[str, dict[str, str]], state: dict[str, Any]) -> None:
        for context, group in self.bindings.items():
            for key, option in group.items():
                option.value = choices[context][key]
        self.layout_state.value = state

    def adopt_baseline(self, baseline: dict[str, str]) -> None:
        """Re-express the saved layouts against a newly verified native layout."""
        saved = self.layout_state.value
        if saved.get('version') == 3 and saved.get('baseline') == baseline and not saved.get('pending'):
            return
        self._store_layout(*layout.finalize(self.choices(), saved, baseline))
        self._changed('layout')

    def _apply_edits(self, edits) -> None:
        """Apply (context, action, value, swap) edits now, or queue them until a baseline is known."""
        choices, state, baseline = self.choices(), self.layout_state.value, self.baseline()
        if baseline is not None:
            choices, state = layout.finalize(choices, state, baseline)
        for context, action, value, swap in edits:
            if baseline is None:
                state = layout.queue(state, context, action, value, swap)
            else:
                choices = layout.apply_edit(choices, baseline, context, action, value, swap)
        self._store_layout(choices, state)

    def edit(self, context: str, action: str, value: str) -> None:
        self._apply_edits([(context, action, value, bool(self.auto_swap.value))])
        self._changed('layout')

    def display(self) -> dict[str, dict[str, str]]:
        """Return {context: {action: button name}} as it will look once every edit has applied."""
        stamp = self.baseline_stamp()
        if self._display_cache is None or self._display_cache[0] != stamp:
            preview = self.baseline() or dict(zip(KEYS, KEYS))
            choices, _ = layout.finalize(self.choices(), self.layout_state.value, preview)
            self._display_cache = (stamp, {
                context: {
                    key: 'Unbound' if physical is None else SHORT[physical]
                    for key, physical in layout.solve(preview, choices[context]).items()
                }
                for context in CONTEXTS
            })
        return self._display_cache[1]

    # -- Sensitivity, shortcuts and resets ------------------------------------------------------

    def set_sensitivity(self, key: str, value: Any) -> None:
        """Change a sensitivity now, leaving the disk write to `flush` so a held D-pad stays smooth."""
        text = _sensitivity_text(value)
        if text is None:
            raise ValueError(f'Invalid sensitivity: {value!r}')
        if text != self.sensitivity[key].value:
            _assign(self.sensitivity[key], text)
            self._dirty = True
            self._changed('look', save=False)

    def step_sensitivity(self, key: str, direction: int) -> None:
        self.set_sensitivity(key, float(self.sensitivity[key].value) + direction / 20)

    def set_shortcut(self, key: str, shortcut: Shortcut | None) -> dict[str, Shortcut | None]:
        """Assign or clear a shortcut, returning any actions it displaced and what they now use."""
        displaced = self.shortcuts.assign(key, shortcut, bool(self.auto_swap.value))
        self.shortcut_state.value = self.shortcuts.json()
        self._changed('shortcuts')
        return displaced

    def reset(self, scope: str) -> None:
        """Reset 'foot', 'vehicle', 'all', or one mod's shortcuts through 'sdk:<owner key>'."""
        everything = scope == 'all'
        contexts = CONTEXTS if everything else (scope,) if scope in CONTEXTS else ()
        if not contexts and not scope.startswith('sdk:'):
            raise ValueError(f'Invalid reset scope: {scope}')
        if contexts:
            self._apply_edits([(context, 'reset', 'Default', False) for context in contexts])
            for context in contexts:
                for key in CONTEXT_SENSITIVITIES[context]:
                    _assign(self.sensitivity[key], '1.00')
        if everything:
            _assign(self.layouts_enabled, False)
            _assign(self.auto_swap, True)
            self.shortcuts.clear()
        elif not contexts:
            self.shortcuts.clear(scope.removeprefix('sdk:'))
        self.shortcut_state.value = self.shortcuts.json()
        kinds = (*(('layout', 'look') if contexts else ()), *(() if contexts and not everything else ('shortcuts',)))
        for kind in kinds:
            self._changed(kind, save=False)
        self.save()
