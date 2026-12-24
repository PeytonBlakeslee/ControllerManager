"""The options page: categories and rows, the dialogs they open, and what gets reported back."""
from __future__ import annotations

import hashlib
from collections.abc import Iterator

from mods_base import BaseOption, ButtonOption, GroupedOption

from .core_hooks import Reporter
from .dialogs import AssignmentDialog, ButtonCapture, ResetDialog
from .layout import KEYS, SHORT
from .runtime import Runtime
from .settings import ACTION_LABELS, CONTEXT_SENSITIVITIES, CONTEXT_TITLES, SENSITIVITY_LABELS, Settings
from .shortcuts import Action, Shortcut
from .ui_panel import PanelController, PanelRow

# Actions without a stock vehicle use are listed last.
_ROW_ORDER = {'foot': KEYS, 'vehicle': (*KEYS[:3], *KEYS[4:10], KEYS[3], *KEYS[10:])}
_KEYBOARD_HELP = 'Keyboard: Enter, Delete, Backspace'


class Menu:
    """Available whether or not the runtime is active, so settings can always be edited."""

    def __init__(self, settings: Settings, runtime: Runtime, report: Reporter) -> None:
        self.settings = settings
        self.runtime = runtime
        self.report = report
        self.capture = ButtonCapture(self._edit_binding, lambda: self.panel.redraw_current(),
                                     report.warn, report.info)
        self.shortcut_dialog = AssignmentDialog(self.set_shortcut, report.warn)
        self.reset_dialog = ResetDialog(
            settings.reset, lambda: self.panel.redraw_current(), lambda: self.panel.manager_provider(),
            lambda: self.panel.side_panel.releases, report.warn,
        )
        self.panel = PanelController(
            lambda: runtime.mod, self._revision, self._binding_note,
            (self.shortcut_dialog, self.capture, self.reset_dialog), report.warn, on_idle=settings.flush,
        )

    # -- Reporting ------------------------------------------------------------------------------

    def notify(self, title: str, message: str) -> None:
        """Log a problem and, if the player is looking at the options menu, show it to them."""
        self.report.warn(f'notice:{message}', f'{title}: {message}')
        try:
            from ui_utils import TrainingBox
            from willow2_mod_menu import options_menu
            if options_menu.data_provider_stack:
                TrainingBox(title=title, message=message).show()
        except Exception as exc:
            self.report.warn('notice', f'Unable to show a message box: {type(exc).__name__}: {exc}')

    def _revision(self) -> tuple:
        return self.settings.revision, self.runtime.baseline_stamp()

    def _binding_note(self) -> str:
        runtime, bindings = self.runtime, self.runtime.bindings
        if not runtime.active:
            return bindings.drain_issue or 'Saved; activates when Controller Manager is enabled.'
        if not runtime.layouts_on:
            return 'Saved; turn on Use Custom Bindings to apply it.'
        if bindings.paused:
            return bindings.issue
        if self.settings.baseline() is None:
            return 'Saved; activates after loading a character.'
        if bindings.sync_pending:
            waiting = ', '.join(SHORT[key] for key in bindings.pending_keys)
            return f'Saved; release {waiting} to activate.' if len(bindings.pending_keys) < len(KEYS) else \
                'Saved; release held buttons to activate.'
        return ''

    def _problem(self) -> str:
        runtime, bindings = self.runtime, self.runtime.bindings
        if runtime.stopped_reason:
            return runtime.stopped_reason
        return bindings.issue if runtime.active and runtime.layouts_on and bindings.paused else ''

    # -- Dialogs and the edits they commit ------------------------------------------------------

    def close_dialogs(self) -> None:
        for dialog in (self.capture, self.shortcut_dialog):
            dialog.stop()
        self.reset_dialog.stop(retry_hooks=True)

    def leave(self) -> None:
        """Drop all menu state, for when the world changes underneath it."""
        self.panel.teardown()

    def _open(self, start, dialog) -> None:
        try:
            start()
            self.panel.remember_modal(dialog.dialog)
        except Exception as exc:
            self.notify('Unable to open dialog', f'Nothing was changed. {type(exc).__name__}: {exc}')

    def _edit_binding(self, context: str, action: str, value: str) -> None:
        try:
            self.settings.edit(context, action, value)
        except ValueError as exc:
            self.notify('Binding not changed', str(exc))
        self.panel.redraw_current()

    def _start_capture(self, context: str, key: str) -> None:
        self._open(lambda: self.capture.start(context, key, ACTION_LABELS[context][key],
                                              self.panel.side_panel.releases), self.capture)

    def _start_shortcut(self, action: Action) -> None:
        self._open(lambda: self.shortcut_dialog.start(action.key, action.label,
                                                      self.panel.side_panel.releases), self.shortcut_dialog)

    def set_shortcut(self, key: str, shortcut: Shortcut | None) -> None:
        """Save a shortcut, and say so if that took the buttons away from another action."""
        try:
            displaced = self.settings.set_shortcut(key, shortcut)
        except ValueError as exc:
            self.notify('Shortcut not changed', str(exc))
            return
        self.panel.redraw_current()
        labels = {action.key: f'{action.mod_label} / {action.label}' for action in self.runtime.actions}
        lines = [
            f'{labels.get(other, other + " (not installed)")} '
            + (f'now uses {moved.describe()}.' if moved is not None else 'is now unassigned.')
            for other, moved in displaced.items()
        ]
        if lines:
            self.notify('Shortcut reassigned', f'{shortcut.describe()} was already in use.\n\n' + '\n'.join(lines[:5]))

    def confirm_reset(self, scope: str, title: str, message: str) -> None:
        self._open(lambda: self.reset_dialog.start(scope, title, message), self.reset_dialog)

    def _adjust(self, key: str, change) -> None:
        change(key)
        self.panel.redraw_current()

    # -- Page contents --------------------------------------------------------------------------

    def options(self) -> Iterator[BaseOption]:
        problem = self._problem()
        if problem:
            yield ButtonOption(
                identifier='status', display_name='! Controller Manager Needs Attention',
                description=problem, on_press=lambda _opt: self.notify('Controller Manager', problem),
            )
        yield self.settings.layouts_enabled
        yield self.settings.auto_swap
        if not self.runtime.active and self.runtime.bindings.has_pending_restore:
            yield ButtonOption(
                identifier='retry_pending_restore', display_name='Retry Pending Binding Restore',
                description='Your normal controller layout has not been restored yet. Press this, then release '
                            'all buttons for a moment. If nothing changes, restart the game.',
                on_press=lambda _opt: self.runtime.retry_pending_restore(),
            )
        sections: dict[str, tuple[str, list[PanelRow]]] = {}
        for context, title in CONTEXT_TITLES.items():
            sections[context] = (title, self._layout_rows(context, title))
            yield self._category(context, title, f'Edit {title} controls')

        grouped: dict[str, list[Action]] = {}
        for action in self.runtime.refresh_actions():
            grouped.setdefault(action.owner_key, []).append(action)
        categories = []
        for owner, actions in grouped.items():
            label = ' '.join(actions[0].mod_label.split())
            section = 'sdk_' + hashlib.sha1(owner.encode('utf-8')).hexdigest()[:16]
            sections[section] = (label, self._shortcut_rows(owner, label, actions))
            categories.append(self._category(section, label, f'Controller shortcuts for {label}'))
        self.panel.side_panel.set_sections(sections)
        if categories:
            yield GroupedOption(
                identifier='sdk_action_sections', display_name='Mod Shortcuts',
                description='Controller shortcuts for other mods, separate from Walking and Driving.',
                children=categories,
            )
        yield ButtonOption(
            identifier='master_reset', display_name='Reset All Controller Settings',
            description='Reset both layouts, sensitivity and every mod shortcut, and turn Use Custom Bindings Off. '
                        'Asks for confirmation. Keyboard bindings are never changed.',
            on_press=lambda _opt: self.confirm_reset(
                'all', 'Reset All Controller Settings',
                'This resets Walking, Driving, sensitivity and ALL mod shortcuts, '
                'and turns Use Custom Bindings Off.',
            ),
        )

    def _category(self, identifier: str, title: str, description: str) -> ButtonOption:
        option = ButtonOption(
            identifier='panel_' + identifier, display_name=title, description=description,
            on_press=lambda _opt: self.panel.enter(identifier),
        )
        option._cm_category = identifier
        option.mod = self.runtime.mod
        return option

    def _reset_row(self, scope: str, title: str, message: str) -> PanelRow:
        return PanelRow(
            identifier='reset', kind='reset', label=title, read=lambda: '',
            invoke=lambda: self.confirm_reset(scope, title, message), help=message + ' Asks for confirmation.',
        )

    def _layout_rows(self, context: str, title: str) -> list[PanelRow]:
        settings = self.settings
        rows = [self._reset_row(context, f'Reset {title} Settings',
                                f'Reset {title} bindings and sensitivities to their defaults.')]
        for key in CONTEXT_SENSITIVITIES[context]:
            label, description = SENSITIVITY_LABELS[key]
            rows.append(PanelRow(
                identifier=key, kind='sensitivity', label=label, help=description + ' Default 1.00.',
                read=lambda key=key: settings.sensitivity[key].value,
                adjust=lambda step, key=key: self._adjust(key, lambda k: settings.step_sensitivity(k, step)),
                restore=lambda key=key: self._adjust(key, lambda k: settings.set_sensitivity(k, 1.0)),
            ))
        for key in _ROW_ORDER[context]:
            rows.append(PanelRow(
                identifier=key, kind='binding', label=ACTION_LABELS[context][key],
                help=f'A: Change  |  X: Unbind  |  Y: Default  |  {_KEYBOARD_HELP}',
                read=lambda key=key: settings.display()[context][key],
                invoke=lambda key=key: self._start_capture(context, key),
                clear=lambda key=key: self._edit_binding(context, key, 'Unbound'),
                restore=lambda key=key: self._edit_binding(context, key, 'Default'),
            ))
        return rows

    def _shortcut_rows(self, owner: str, label: str, actions: list[Action]) -> list[PanelRow]:
        rows = [self._reset_row('sdk:' + owner, f'Reset {label} Shortcuts',
                                f'Remove every controller shortcut for {label}.')]
        for action in actions:
            rows.append(PanelRow(
                identifier=action.key, kind='shortcut', label=action.label,
                help=' '.join(action.description.split())[:160] or 'A: Change  |  X: Unbind',
                read=lambda key=action.key: self._describe_shortcut(key),
                invoke=lambda action=action: self._start_shortcut(action),
                clear=lambda key=action.key: self.set_shortcut(key, None),
            ))
        return rows

    def _describe_shortcut(self, key: str) -> str:
        shortcut = self.settings.shortcuts.for_key(key)
        return shortcut.describe() if shortcut is not None else 'None'
