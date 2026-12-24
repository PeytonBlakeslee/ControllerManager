"""Native InputBindingsClip view, CLIK list provider adapter, and dual-pane controller."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

import unrealsdk
from mods_base import EInputEvent, get_pc
from unrealsdk.hooks import Block, Type
from unrealsdk.unreal import WeakPointer

from .core_hooks import HookGroup, resolve_function_path, same_native

_PANEL_BUTTON_MAP: dict[str, str] = {
    'xboxtypes_dpad_up': 'up', 'xboxtypes_dpad_down': 'down',
    'xboxtypes_dpad_right': 'right', 'xboxtypes_dpad_left': 'left',
    'xboxtypes_a': 'accept', 'xboxtypes_b': 'back',
    'xboxtypes_x': 'unbind', 'xboxtypes_y': 'restore',
    'gamepad_leftstick_up': 'up', 'gamepad_leftstick_down': 'down',
    'gamepad_leftstick_right': 'right', 'gamepad_leftstick_left': 'left',
    'up': 'up', 'down': 'down', 'right': 'right', 'left': 'left',
    'return': 'accept', 'enter': 'accept', 'escape': 'back',
    'delete': 'unbind', 'backspace': 'restore',
}
_UNBIND_KEYS = frozenset(key for key, action in _PANEL_BUTTON_MAP.items() if action == 'unbind')


def as_value(value: Any) -> Any:
    """Wrap a bool, number or string for Flash."""
    if isinstance(value, bool):
        return unrealsdk.make_struct('ASValue', Type=4, B=value)
    if isinstance(value, (int, float)):
        return unrealsdk.make_struct('ASValue', Type=2, N=float(value))
    return unrealsdk.make_struct('ASValue', Type=3, S=str(value))


@dataclass
class PanelRow:
    label: str
    read: Callable[[], str]
    identifier: str = ''
    kind: str = 'binding'
    invoke: Callable[[], None] | None = None
    adjust: Callable[[int], None] | None = None
    help: str = ''
    clear: Callable[[], None] | None = None
    restore: Callable[[], None] | None = None


class SidePanel:
    """Session selection for the right-hand binding list; Flash owns scrolling."""

    def __init__(self) -> None:
        self.sections: dict[str, tuple[str, list[PanelRow]]] = {}
        self.indexes: dict[str, int] = {}
        self.section: str | None = None
        self.focus = 'left'
        self.releases: set[str] = set()

    def set_sections(self, sections) -> None:
        self.sections = dict(sections)
        if self.section not in self.sections or not self.sections[self.section][1]:
            if self.section not in self.sections:
                self.section = None
            self.focus = 'left'
        self.indexes = {
            key: max(0, min(self.indexes.get(key, 0), len(rows) - 1)) if rows else 0
            for key, (_, rows) in self.sections.items()
        }

    def reset_focus(self) -> None:
        self.focus = 'left'
        self.section = None
        self.indexes.clear()
        self.releases.clear()

    def choose(self, key: str | None, enter: bool = False) -> bool:
        if key not in self.sections:
            self.focus = 'left'
            self.section = None
            return False
        self.section = key
        self.indexes.setdefault(key, 0)
        if enter:
            self.focus = 'right' if self.sections[key][1] else 'left'
        return True

    def selected(self) -> PanelRow | None:
        if self.section not in self.sections:
            return None
        rows = self.sections[self.section][1]
        if not rows:
            return None
        index = self.indexes.get(self.section, 0)
        if not 0 <= index < len(rows):
            index = max(0, min(index, len(rows) - 1))
            self.indexes[self.section] = index
        return rows[index]

    def activate(self) -> bool:
        row = self.selected()
        if row is None:
            return False
        if row.adjust is None and row.invoke is not None:
            row.invoke()
        return True

    def adjust(self, direction: int) -> bool:
        row = self.selected()
        if self.focus != 'right' or row is None or row.adjust is None:
            return False
        row.adjust(direction)
        return True


def _make_provider_class():
    from willow2_mod_menu.data_providers import OPTION_EVENT_ID_OFFSET
    from willow2_mod_menu.data_providers.mod_options import ModOptionsDataProvider

    class ManagerOptionsProvider(ModOptionsDataProvider):
        def configure_manager(self, native, the_list, show_page, populate_keys) -> None:
            self.native = WeakPointer(native)
            self.movie = WeakPointer(the_list.MyOwnerMovie)
            self.show_page = show_page
            self.populate_manager_keys = populate_keys

        def populate(self, native, the_list) -> None:
            native.KeyBinds = []
            native.CurrentKeyBindSelection = -1
            native.bNeedsToSaveKeyBinds = False
            self.drawn_keybinds.clear()
            super().populate(native, the_list)

        def category(self, event_id) -> str | None:
            index = int(event_id) - OPTION_EVENT_ID_OFFSET
            if 0 <= index < len(self.drawn_options):
                return getattr(self.drawn_options[index], '_cm_category', None)
            return None

        def handle_click(self, event_id, the_list) -> bool:
            category = self.category(event_id)
            if category is not None:
                self.show_page(the_list.MyOwnerMovie, category)
                return True
            return super().handle_click(event_id, the_list)

        def populate_keybind_keys(self, native) -> None:
            self.populate_manager_keys(native)

        def handle_key_rebind(self, native, key) -> None:
            return None

        def handle_reset_keybinds(self) -> None:
            return None

    return ManagerOptionsProvider


_provider_cls = None


def _get_provider_class():
    global _provider_cls
    if _provider_cls is None:
        _provider_cls = _make_provider_class()
    return _provider_cls


def adapt_provider(provider, native, the_list, show_page, populate_keys):
    cls = _get_provider_class()
    if not isinstance(provider, cls):
        provider.__class__ = cls
    provider.configure_manager(native, the_list, show_page, populate_keys)
    return provider


class NativeBindingView:
    """Drives the native InputBindingsClip and its stage-placed CLIK list."""

    _STYLE_TAG = 'section-spacing'

    def __init__(self, warning) -> None:
        self.warn = warning
        self._movie = self._provider = self._section = self._structure = None
        self._style_signature = self._restore_focus = self._tip = self._description = None
        self._values: dict[str, str] = {}
        self._tags: dict[str, int] = {}
        self._renderer_positions: dict[int, float] = {}
        self._row_kinds: tuple[str, ...] = ()
        self._row_gaps: tuple[int, ...] = ()
        self._style_hooks = HookGroup('ControllerManager:UI')
        self._style_frames = self._style_request = 0
        self._drawing = self._styling = False

    def belongs_to(self, movie: Any) -> bool:
        owner = self._movie() if self._movie else None
        return same_native(owner, movie)

    def active_clip(self) -> Any:
        native = self._provider() if self._provider else None
        return native.ControllerMappingClip if native is not None else None

    def belongs_to_provider(self, native: Any) -> bool:
        owner = self._provider() if self._provider else None
        return same_native(owner, native)

    def owns_view(self, movie: Any, native: Any) -> bool:
        return native is not None and self.belongs_to(movie) and self.belongs_to_provider(native)

    def ensure(self, movie: Any, provider: Any) -> Any:
        native = provider.native()
        if self.owns_view(movie, native):
            clip = native.ControllerMappingClip
            if clip is not None:
                return clip
        self.close()
        native = provider.native()
        clip = native.ControllerMappingClip if native is not None else None
        if clip is None:
            raise RuntimeError('Native controller binding clip is not initialized')
        self._movie = WeakPointer(movie)
        self._provider = WeakPointer(native)
        return clip

    def index_for_tag(self, tag: Any) -> int | None:
        return self._tags.get(str(tag))

    def find_receiver(self) -> Any:
        clip = self.active_clip()
        component = clip.GetObject('keyBindingList') if clip is not None else None
        if component is None:
            return None
        selected = component.Invoke('__get__selectedIndex', [])
        if int(getattr(selected, 'Type', 0)) != 2 or component.GetObject('renderers') is None:
            return None
        return component

    def focus_left(self, movie: Any) -> None:
        self._restore_focus = None
        drawing = self._drawing
        self._drawing = True
        try:
            receiver = self.find_receiver()
            if receiver is not None:
                receiver.Invoke('__set__focused', [as_value(0)])
                receiver.Invoke('__set__displayFocus', [as_value(False)])
            movie.TheList.SetFocused(1)
            movie.TheList.SetBool('displayFocus', True)
        finally:
            self._drawing = drawing

    def focus_right(self, movie: Any, index: int) -> None:
        receiver = self.find_receiver()
        if receiver is None:
            self.focus_left(movie)
            raise RuntimeError('Right list is not ready; select the category again')
        drawing = self._drawing
        self._drawing = True
        try:
            movie.TheList.SetFocused(0)
            movie.TheList.SetBool('displayFocus', False)
            receiver.Invoke('__set__focused', [as_value(1)])
            receiver.Invoke('__set__displayFocus', [as_value(True)])
            if int(receiver.Invoke('__get__selectedIndex', []).N) != index:
                receiver.Invoke('__set__selectedIndex', [as_value(index)])
        finally:
            self._drawing = drawing

    def restore_after_refresh(self, movie: Any, index: int, on_restored=None) -> None:
        if not self.belongs_to(movie):
            return
        self._restore_focus = (WeakPointer(movie), self._section, index, on_restored)
        self._description = self._tip = None
        self._schedule_style()

    def selection_changed(self, index: int) -> None:
        receiver = self.find_receiver()
        if receiver is None:
            return
        scroll_val = receiver.Invoke('__get__scrollPosition', [])
        if int(getattr(scroll_val, 'Type', 0)) != 2:
            return
        start = int(scroll_val.N)
        count = int(receiver.GetObject('renderers').GetFloat('length'))
        if self._style_signature is None or start != self._style_signature[0] or index <= start + 1 or index >= start + count - 2:
            self._schedule_style()

    def describe(self, movie: Any, text: str) -> None:
        if text != self._description:
            movie.OptionsObj.SetDescription(text)
            self._description = text

    def _space_sections(self) -> None:
        if not self._row_kinds:
            return
        clip = self.active_clip()
        receiver = clip.GetObject('keyBindingList') if clip is not None else None
        renderers = receiver.GetObject('renderers') if receiver is not None else None
        if renderers is None:
            return
        scroll_val = receiver.Invoke('__get__scrollPosition', [])
        if int(getattr(scroll_val, 'Type', 0)) != 2:
            return
        start = int(scroll_val.N)
        length = int(renderers.GetFloat('length'))
        signature = (start, self._row_kinds, length)
        if signature == self._style_signature:
            return
        gaps = self._row_gaps
        for slot in range(length):
            renderer = renderers.GetObject(str(slot))
            if renderer is None:
                continue
            current = renderer.GetFloat('_y')
            base = self._renderer_positions.setdefault(slot, current)
            index = start + slot
            offset = 4 * sum(start < boundary <= index for boundary in gaps)
            if abs(current - base - offset) > 0.01:
                renderer.SetFloat('_y', base + offset)
        self._style_signature = signature

    def _schedule_style(self) -> None:
        if self._style_frames:
            self._style_request += 1
            self._style_frames = 2
            return
        self._cancel_style()
        if self._style_hooks.ledger:
            self._restore_focus = None
            return
        try:
            path = resolve_function_path('WillowGame.WillowUIInteraction:TickImp')
        except Exception as exc:
            self._restore_focus = None
            self.warn(f'GFx style registration: {exc}')
            return

        def finish(obj, args, ret, func):
            if not self._style_hooks.has_tag(self._STYLE_TAG) or not self._style_frames or self._styling:
                return
            request = self._style_request
            self._styling = True
            try:
                self._space_sections()
            except Exception as exc:
                self._restore_focus = None
                self.warn(f'GFx style update: {type(exc).__name__}: {exc}')
                self._cancel_style()
                return
            finally:
                self._styling = False
            if (self._style_hooks.has_tag(self._STYLE_TAG) and self._style_frames
                    and self._style_request == request):
                self._style_frames -= 1
                if not self._style_frames:
                    try:
                        self._finish_style()
                    except Exception as exc:
                        self._restore_focus = None
                        self.warn(f'GFx style finish: {type(exc).__name__}: {exc}')
                        self._cancel_style()

        try:
            self._style_hooks.register(path, Type.POST_UNCONDITIONAL, self._STYLE_TAG, finish, guarded=False)
        except Exception as exc:
            self._restore_focus = None
            self.warn(f'GFx style registration: {exc}')
            return
        self._style_request += 1
        self._style_frames = 2

    def _finish_style(self) -> None:
        restore, self._restore_focus = self._restore_focus, None
        owner = self._movie
        request = self._style_request
        self._cancel_style()
        if restore is None:
            return
        pointer, section, index, on_restored = restore
        movie = pointer()
        if movie is None or not self.belongs_to(movie) or section != self._section:
            return
        self.focus_right(movie, index)
        if (on_restored is not None and owner is self._movie and section == self._section
                and request == self._style_request):
            on_restored(movie)

    def _cancel_style(self) -> None:
        self._style_frames = 0
        for exc in self._style_hooks.clear():
            self.warn(f'GFx style cleanup: {exc}')

    def hide(self) -> None:
        self._cancel_style()
        self._restore_focus = None
        self._row_kinds = ()
        self._row_gaps = ()
        clip = self.active_clip()
        if clip is not None:
            clip.Hide()
        self._section = self._structure = None
        self._values.clear()
        self._tags.clear()
        self._tip = self._description = None

    def close(self) -> None:
        self._cancel_style()
        movie = self._movie() if self._movie is not None else None
        if movie is not None:
            try:
                self.focus_left(movie)
            except (ReferenceError, RuntimeError, AttributeError):
                pass
        try:
            self.hide()
        except (ReferenceError, RuntimeError, AttributeError):
            pass
        self._movie = self._provider = self._section = self._structure = None
        self._style_signature = self._restore_focus = self._tip = self._description = None
        self._values, self._tags, self._renderer_positions = {}, {}, {}
        self._row_kinds = self._row_gaps = ()

    def render(self, movie: Any, side: SidePanel, provider: Any) -> None:
        if self._drawing:
            return
        if side.section not in side.sections:
            self.hide()
            return
        title, rows = side.sections[side.section]
        clip = self.ensure(movie, provider)
        self._row_kinds = tuple(row.kind for row in rows)
        self._row_gaps = tuple(
            i for i in range(1, len(self._row_kinds)) if self._row_kinds[i] != self._row_kinds[i - 1]
        )
        native = provider.native()
        structure = (side.section, tuple((r.identifier, r.label, r.kind) for r in rows))
        self._drawing = True
        try:
            rebuilt = structure != self._structure or len(native.KeyBinds) != len(rows)
            if rebuilt:
                native.KeyBinds = []
                native.CurrentKeyBindSelection = -1
                native.bNeedsToSaveKeyBinds = False
                clip.EmptyKeyData()
                self._tags = {}
                self._values = {}
                for index, row in enumerate(rows):
                    tag = f'CM:{index}'
                    idx = int(native.AddKeyBindEntry(tag, 'DUMMY', row.label))
                    value = str(row.read())
                    native.KeyBinds[idx].Object = clip.AddKeyData(tag, row.label, value)
                    self._tags[tag] = index
                    self._values[tag] = value
                ctrl = clip.GetObject('controller')
                if ctrl is not None:
                    ctrl.SetText(title)
                self._structure = structure
                native.CurrentKeyBindSelection = side.indexes.get(side.section, 0)
                clip.InvalidateKeyData()
                self._style_signature = None
                self._schedule_style()
            else:
                changed: dict[int, str] = {}
                for index, (key, row) in enumerate(zip(native.KeyBinds, rows)):
                    tag = str(key.Tag)
                    value = str(row.read())
                    if self._values.get(tag) != value:
                        if getattr(key, 'Object', None) is not None:
                            key.Object.SetString('value', value)
                        self._values[tag] = value
                        changed[index] = value
                if changed:
                    receiver = clip.GetObject('keyBindingList')
                    renderers = receiver.GetObject('renderers') if receiver is not None else None
                    if renderers is not None:
                        for slot in range(int(renderers.GetFloat('length'))):
                            renderer = renderers.GetObject(str(slot))
                            if renderer is None:
                                continue
                            index = int(renderer.GetFloat('index'))
                            if index in changed:
                                renderer.Invoke('setValues', [as_value(rows[index].label), as_value(changed[index])])
            if not clip.bIsShown:
                clip.Show()
            self._section = side.section
            if rebuilt:
                if side.focus == 'left':
                    try:
                        self.find_receiver()
                    except (AttributeError, RuntimeError, ValueError):
                        pass
                    self.focus_left(movie)
                else:
                    self.focus_right(movie, side.indexes.get(side.section, 0))
            self.update_tip(side)
        finally:
            self._drawing = False

    def update_tip(self, side: SidePanel) -> None:
        clip = self.active_clip()
        if clip is None:
            return
        row = side.selected()
        tip = (
            '' if side.focus == 'left' else
            'Left / Right: Adjust  |  Y: Reset to 1.00  |  B: Categories' if row and row.adjust else
            'A: Change  |  X: Unbind  |  Y: Default  |  B: Categories' if row and row.kind == 'binding' else
            'A: Change  |  X: Unbind  |  B: Categories' if row and row.kind == 'shortcut' else
            'A: Select  |  B: Categories'
        )
        if tip != self._tip:
            clip.SetCustomizeTip(tip)
            self._tip = tip

    def repopulate(self, movie: Any, side: SidePanel, provider: Any) -> None:
        if self._drawing:
            return
        self._structure = None
        self._renderer_positions.clear()
        self.render(movie, side, provider)


class PanelController:
    """Coordinates the dual-pane options UI independently of the gameplay mod toggle."""

    _UI_HOOK_SPECS = (
        ('WillowGame.WillowScrollingList:PushDataProvider', Type.PRE, 'provider-adapter'),
        ('WillowGame.WillowScrollingListDataProviderKeyboardMouseOptions:OnPop', Type.PRE, 'provider-pop'),
        ('WillowGame.WillowScrollingListDataProviderKeyboardMouseOptions:extOnKeyClicked', Type.PRE, 'flash-click'),
        ('WillowGame.WillowScrollingListDataProviderKeyboardMouseOptions:DoBind', Type.PRE, 'prevent-native-bind'),
        ('WillowGame.WillowScrollingListDataProviderKeyboardMouseOptions:extOnKeySelectionChange', Type.POST_UNCONDITIONAL, 'flash-select'),
        ('WillowGame.WillowScrollingListDataProviderKeyboardMouseOptions:HandleSelectionChange', Type.PRE, 'category-select'),
        ('WillowGame.WillowScrollingListDataProviderKeyboardMouseOptions:HandleSelectionRollover', Type.PRE, 'category-hover'),
        ('WillowGame.OptionsGFxMovie:HandleInputKey', Type.PRE, 'panel-input'),
        ('WillowGame.WillowScrollingList:OnClikEvent', Type.PRE, 'panel-mouse'),
        ('WillowGame.OptionsGFxMovie:OnScollingListSelectedIndexChanged', Type.POST_UNCONDITIONAL, 'panel-selection'),
        ('WillowGame.OptionsGFxMovie:OnClose', Type.POST_UNCONDITIONAL, 'panel-close'),
        ('WillowGame.WillowGFxUIManager:Movie_OnClosed', Type.POST_UNCONDITIONAL, 'modal-close'),
    )

    def __init__(self, get_mod, get_revision, get_binding_note, dialogs, warn, on_idle=lambda: None) -> None:
        """
        Args:
            get_revision: Returns a value which changes whenever displayed settings do.
            get_binding_note: Returns why a saved binding isn't active in game yet, or ''.
            dialogs: Every modal dialog our rows can open.
            on_idle: Run when an adjustment ends or the panel closes, to save deferred edits.
        """
        self._get_mod, self._get_revision, self._get_binding_note = get_mod, get_revision, get_binding_note
        self.dialogs = tuple(dialogs)
        self.warn = warn
        self._on_idle = on_idle
        self.side_panel = SidePanel()
        self.native_view = NativeBindingView(lambda message: self.warn('panel_flash', message))
        self.ui_hooks = HookGroup('ControllerManager:UI')
        self._last_repeat = 0.0
        self._value_stamp = self._modal_return = self._options_menu = self._mod_options_provider_cls = None
        self._updating = self._unbinding = False

    def _menu_mod(self):
        if self._options_menu is None:
            from willow2_mod_menu import options_menu
            self._options_menu = options_menu
        return self._options_menu

    def _base_provider_cls(self):
        if self._mod_options_provider_cls is None:
            from willow2_mod_menu.data_providers.mod_options import ModOptionsDataProvider
            self._mod_options_provider_cls = ModOptionsDataProvider
        return self._mod_options_provider_cls

    def is_modal_open(self) -> bool:
        return any(dialog.is_active for dialog in self.dialogs)

    def remember_modal(self, dialog: Any) -> None:
        provider = self.manager_provider()
        target = dialog() if dialog is not None else None
        if provider is not None and target is not None:
            self.native_view._restore_focus = None
            self._modal_return = (
                target._get_address(),
                provider.movie,
                self.side_panel.section,
                self.side_panel.indexes.get(self.side_panel.section, 0),
            )

    def manager_provider(self, movie: Any = None):
        options_menu = self._menu_mod()
        if not options_menu.data_provider_stack:
            return None
        provider = options_menu.data_provider_stack[-1]
        if not isinstance(provider, _get_provider_class()) or provider.mod is not self._get_mod():
            return None
        owner = provider.movie()
        if owner is None or (movie is not None and not same_native(owner, movie)):
            return None
        pc = get_pc(possibly_loading=True)
        return provider if pc is not None and same_native(pc, owner.WPCOwner) else None

    def our_panel_movie(self, movie: Any) -> bool:
        return movie is not None and self.manager_provider(movie) is not None

    def _flash_owned(self, native: Any):
        provider = self.manager_provider()
        if provider is None or not same_native(native, provider.native()):
            return None
        return provider.movie()

    def _selected_category(self, movie: Any) -> str | None:
        provider = self.manager_provider(movie)
        if provider is None:
            return None
        index = int(movie.TheList.GetSelectedIndex())
        if 0 <= index < len(provider.drawn_options):
            return getattr(provider.drawn_options[index], '_cm_category', None)
        return None

    def _anchor_category(self, movie: Any) -> None:
        provider = self.manager_provider(movie)
        if provider is None:
            return
        for index, option in enumerate(provider.drawn_options):
            if getattr(option, '_cm_category', None) == self.side_panel.section:
                if int(movie.TheList.GetSelectedIndex()) != index:
                    movie.TheList.SetSelectedIndex(index)
                break

    def describe(self, movie: Any) -> None:
        if movie.OptionsObj is None:
            return
        self.native_view.update_tip(self.side_panel)
        if self.side_panel.focus == 'left':
            if self.side_panel.section in self.side_panel.sections:
                title = self.side_panel.sections[self.side_panel.section][0]
                text = ('Edit ' + title + ' controls.' if self.side_panel.section in ('foot', 'vehicle')
                        else 'Controller shortcuts for ' + title + '.')
                self.native_view.describe(movie, text)
            return
        row = self.side_panel.selected()
        if row is None:
            return
        message = row.help or row.label
        note = self._get_binding_note() if row.kind == 'binding' else ''
        if note:
            message += ' | ' + note
        self.native_view.describe(movie, message)

    def draw(self, movie: Any, preview: str | None = None) -> None:
        if self._updating:
            return
        provider = self.manager_provider(movie)
        if provider is None:
            return
        if self.side_panel.focus == 'left':
            self.side_panel.choose(preview if preview is not None else self._selected_category(movie))
        self._updating = True
        try:
            stamp = self._get_revision()
            if (self.side_panel.section != self.native_view._section
                    or stamp != self._value_stamp
                    or (self.side_panel.section in self.side_panel.sections
                        and not self.native_view.owns_view(movie, provider.native()))):
                self.native_view.render(movie, self.side_panel, provider)
                self._value_stamp = stamp
            self.describe(movie)
        except Exception as exc:
            self.warn('panel_draw', f'Binding panel: {type(exc).__name__}: {exc}')
            if movie.OptionsObj is not None:
                movie.OptionsObj.SetDescription('Binding panel: ' + str(exc))
        finally:
            self._updating = False

    def _active_movie(self):
        provider = self.manager_provider()
        return provider.movie() if provider is not None else None

    def redraw_current(self) -> None:
        movie = self._active_movie()
        if movie is not None:
            self.draw(movie)

    def preview(self, movie: Any, category: str) -> None:
        if (self.side_panel.focus != 'left' or self._unbinding or self._updating
                or self.native_view._drawing or self.is_modal_open()
                or self.native_view._restore_focus is not None):
            return
        self.native_view.focus_left(movie)
        self.draw(movie, category)

    def enter(self, section: str) -> None:
        provider = self.manager_provider()
        if provider is None:
            return
        movie = provider.movie()
        self.side_panel.focus = 'left'
        self.side_panel.choose(section)
        self.draw(movie, section)
        self._anchor_category(movie)
        try:
            self.native_view.focus_right(movie, self.side_panel.indexes.get(section, 0))
            self.side_panel.choose(section, enter=True)
            self.describe(movie)
        except Exception as exc:
            self.side_panel.focus = 'left'
            self.native_view.focus_left(movie)
            self.warn('panel_focus', str(exc))
            movie.OptionsObj.SetDescription(str(exc))

    def teardown(self) -> None:
        self._modal_return = None
        for label, cleanup in (
            ('native view', self.native_view.close),
            ('panel focus', self.side_panel.reset_focus),
            *((type(dialog).__name__, dialog.stop) for dialog in self.dialogs),
            ('save', self._on_idle),
        ):
            try:
                cleanup()
            except Exception as exc:
                self.warn(f'panel_cleanup:{label}', f'Panel {label} cleanup: {exc}')

    def _populate_keys(self, native: Any) -> None:
        movie = self._flash_owned(native)
        if movie is not None:
            self.native_view.repopulate(movie, self.side_panel, self.manager_provider(movie))

    def _unbind_row(self, movie: Any, row: PanelRow) -> None:
        section = self.side_panel.section
        index = self.side_panel.indexes.get(section, 0)
        previous = self._unbinding
        self._unbinding = True
        try:
            row.clear()
        finally:
            try:
                if self.our_panel_movie(movie) and self.side_panel.section == section and not self.is_modal_open():
                    self.side_panel.focus = 'right'
                    self.side_panel.indexes[section] = index
                    self.native_view.focus_right(movie, index)
            finally:
                self._unbinding = previous

    def on_provider_push(self, obj, args, ret, func):
        options_menu = self._menu_mod()
        if not options_menu.data_provider_stack:
            return None
        provider = options_menu.data_provider_stack[-1]
        if not isinstance(provider, self._base_provider_cls()) or provider.mod is not self._get_mod():
            return None
        if getattr(obj, 'MyOwnerMovie', None) is None:
            return None
        native = args.DataProvider
        if native is None or str(native.Class.Name) != 'WillowScrollingListDataProviderKeyboardMouseOptions':
            return None
        adapt_provider(provider, native, obj, self.preview, self._populate_keys)
        self.native_view.close()
        self.side_panel.reset_focus()
        return None

    def on_provider_pop(self, obj, args, ret, func):
        if self.native_view.belongs_to_provider(obj):
            self.teardown()

    def on_flash_click(self, obj, args, ret, func):
        movie = self._flash_owned(obj)
        if movie is None:
            return None
        if self.is_modal_open():
            return Block
        index = self.native_view.index_for_tag(args.Tag)
        if index is None:
            return Block
        self._anchor_category(movie)
        self.side_panel.indexes[self.side_panel.section] = index
        self.side_panel.focus = 'right'
        self.native_view.find_receiver()
        self.draw(movie)
        self.side_panel.activate()
        return Block

    def on_native_do_bind(self, obj, args, ret, func):
        if self._flash_owned(obj) is not None:
            return Block
        return None

    def on_flash_selection(self, obj, args, ret, func):
        movie = self._flash_owned(obj)
        if movie is None or self._updating or self.native_view._drawing or self.is_modal_open():
            return
        index = self.native_view.index_for_tag(args.Tag)
        if index is not None:
            if self.side_panel.focus != 'right':
                pc = get_pc(possibly_loading=True)
                if pc is None or pc.PlayerInput is None or pc.PlayerInput.bUsingGamepad:
                    return
                self._anchor_category(movie)
                self.side_panel.focus = 'right'
                try:
                    self.native_view.focus_right(movie, index)
                except Exception as exc:
                    self.side_panel.focus = 'left'
                    self.native_view.focus_left(movie)
                    self.warn('panel_mouse_focus', str(exc))
                    return
            self.side_panel.indexes[self.side_panel.section] = index
            self.native_view.selection_changed(index)
            self.describe(movie)

    def on_category_selection(self, obj, args, ret, func):
        movie = self._flash_owned(obj)
        if movie is None:
            return None
        if self._unbinding or self._updating or self.native_view._drawing or self.is_modal_open():
            return (Block, True)
        if self.side_panel.focus == 'right':
            return (Block, True)
        provider = self.manager_provider(movie)
        category = provider.category(args.EventID) if provider is not None else None
        if category is not None:
            self.draw(movie, category)
            return (Block, True)
        self.side_panel.choose(None)
        self.native_view.hide()
        return None

    def on_input(self, obj, args, ret, func):
        if not self.our_panel_movie(obj):
            return None
        pc = get_pc(possibly_loading=True)
        if pc is None or int(args.ControllerId) != int(pc.GetMyControllerId()):
            return None
        raw = str(args.ukey).casefold()
        event = args.uevent
        if any(dialog.gate.intercept(obj, raw, event) for dialog in self.dialogs):
            return (Block, True)
        if self.is_modal_open():
            return None
        if raw in self.side_panel.releases:
            if event == EInputEvent.IE_Released:
                self.side_panel.releases.discard(raw)
                row = self.side_panel.selected() if self.side_panel.focus == 'right' else None
                if row is not None and row.adjust is not None:
                    self._on_idle()
                if raw in _UNBIND_KEYS:
                    if row is not None and row.clear is not None:
                        self.native_view.restore_after_refresh(
                            obj, self.side_panel.indexes.get(self.side_panel.section, 0), self.describe,
                        )
            if event != EInputEvent.IE_Repeat:
                return (Block, True)
        if event not in (EInputEvent.IE_Pressed, EInputEvent.IE_Repeat):
            return None
        button = _PANEL_BUTTON_MAP.get(raw)
        if button is None:
            return None
        if self.side_panel.focus == 'left':
            section = self._selected_category(obj)
            if section is None or button not in ('accept', 'right'):
                return None
            if event == EInputEvent.IE_Pressed:
                self.side_panel.releases.add(raw)
                self.enter(section)
            return (Block, True)
        if button in ('up', 'down'):
            return None
        row = self.side_panel.selected()
        if event == EInputEvent.IE_Pressed:
            self.side_panel.releases.add(raw)
        if button in ('left', 'right') and row is not None and row.adjust is not None:
            now = time.monotonic()
            if event != EInputEvent.IE_Repeat or now - self._last_repeat >= 0.13:
                self._last_repeat = now
                self.side_panel.adjust(-1 if button == 'left' else 1)
        elif event == EInputEvent.IE_Pressed:
            if button in ('back', 'left'):
                self.side_panel.focus = 'left'
                self.native_view.focus_left(obj)
            elif button == 'accept':
                self.side_panel.activate()
            elif button == 'unbind' and row is not None and row.clear is not None:
                self._unbind_row(obj, row)
            elif button == 'restore' and row is not None and row.restore is not None:
                row.restore()
        if not self.is_modal_open():
            self.describe(obj)
        return (Block, True)

    def on_mouse_left(self, obj, args, ret, func):
        movie = getattr(obj, 'MyOwnerMovie', None)
        if movie is None or not self.our_panel_movie(movie) or not same_native(obj, movie.TheList):
            return None
        event = str(getattr(args.Data, 'Type', ''))
        if event not in ('itemClick', 'itemRollOver'):
            return None
        if (self._unbinding or self._updating or self.native_view._drawing or self.is_modal_open()
                or self.native_view._restore_focus is not None
                or (self.side_panel.focus == 'right' and self.side_panel.releases & _UNBIND_KEYS)):
            return Block
        pc = get_pc(possibly_loading=True)
        if pc is not None and pc.PlayerInput is not None and not pc.PlayerInput.bUsingGamepad:
            self.side_panel.focus = 'left'
            self.native_view.focus_left(movie)
        return None

    def on_selection(self, obj, args, ret, func):
        if self.our_panel_movie(obj) and self.side_panel.focus == 'left':
            self.draw(obj)

    def on_closed(self, obj, args, ret, func):
        if self.native_view.belongs_to(obj):
            self.teardown()

    def on_modal_closed(self, obj, args, ret, func):
        pending = self._modal_return
        closed = getattr(args, 'Movie', None)
        if pending is None or closed is None or closed._get_address() != pending[0]:
            return
        self._modal_return = None
        movie = self._active_movie()
        if movie is None or not same_native(obj, movie.WPCOwner.GFxUIManager) or self.is_modal_open():
            return
        self.redraw_current()
        if self._modal_return is not None or self.is_modal_open():
            return
        movie = self._active_movie()
        if (movie is not None and same_native(pending[1](), movie)
                and self.side_panel.focus == 'right' and self.side_panel.section == pending[2]):
            self.native_view.restore_after_refresh(movie, pending[3], self.describe)

    def install_ui_hooks(self) -> None:
        """Preflight all UI functions symmetrically before registering any UI hooks."""
        callbacks = {
            'provider-adapter': self.on_provider_push,
            'provider-pop': self.on_provider_pop,
            'flash-click': self.on_flash_click,
            'prevent-native-bind': self.on_native_do_bind,
            'flash-select': self.on_flash_selection,
            'category-select': self.on_category_selection,
            'category-hover': self.on_category_selection,
            'panel-input': self.on_input,
            'panel-mouse': self.on_mouse_left,
            'panel-selection': self.on_selection,
            'panel-close': self.on_closed,
            'modal-close': self.on_modal_closed,
        }
        resolved: dict[str, str] = {}
        for path, _, tag in self._UI_HOOK_SPECS:
            try:
                resolved[path] = resolve_function_path(path)
            except (ValueError, AttributeError):
                if self.ui_hooks.ledger:
                    raise RuntimeError('UI function unavailable after hook registration: ' + tag)
                self.warn('ui_missing:' + tag, f'Controller panel unavailable: missing UI function {tag}')
                return

        def make_guarded(cb):
            def guarded(obj, args, ret, func):
                try:
                    return cb(obj, args, ret, func)
                except Exception as exc:
                    self.warn('ui_hook_error', f'UI hook error: {type(exc).__name__}: {exc}')
                    return None
            return guarded

        for path, kind, tag in self._UI_HOOK_SPECS:
            self.ui_hooks.register(resolved[path], kind, tag, make_guarded(callbacks[tag]),
                                   guarded=False, replace=True)
