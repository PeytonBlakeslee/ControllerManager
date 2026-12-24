"""Native object helpers, reflected metadata cache, owned hook groups, and log de-duplication."""
from __future__ import annotations

from typing import Any

import unrealsdk
from unrealsdk import logging
from unrealsdk.hooks import Type

PREFIX = 'Controller Manager'

_function_path_cache: dict[str, str] = {}


class Reporter:
    """Console output that never repeats itself while the mod stays enabled."""

    _MAX_INFO = 8

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._infos = 0

    def reset(self) -> None:
        self._seen.clear()
        self._infos = 0

    def info(self, message: str) -> None:
        if self._infos < self._MAX_INFO and message not in self._seen:
            self._seen.add(message)
            self._infos += 1
            logging.info(f'{PREFIX}: {message}')

    def warn(self, key: str, message: str) -> None:
        """Log a warning once per key, so a repeating fault cannot flood the console."""
        if key not in self._seen:
            self._seen.add(key)
            logging.warning(f'{PREFIX}: {message}')


def object_address(obj: Any) -> int | None:
    """Return the live UObject memory address or None if unavailable/null."""
    if obj is None:
        return None
    try:
        address = obj._get_address()
        return address if address else None
    except (AttributeError, RuntimeError, TypeError, ValueError, OverflowError):
        return None


def same_native(a: Any, b: Any) -> bool:
    """Compare two UObject references by live native address."""
    if a is None or b is None:
        return False
    if a is b:
        return object_address(a) is not None
    address = object_address(a)
    return address is not None and address == object_address(b)


def resolve_function_path(path: str) -> str:
    """Resolve and cache a UFunction path name, validating its class."""
    cached = _function_path_cache.get(path)
    if cached is not None:
        return cached
    fn = unrealsdk.find_object('Function', path)
    if fn is None or str(fn.Class.Name) != 'Function':
        raise ValueError(f'Not a reflected function: {path}')
    resolved = fn._path_name()
    if len(_function_path_cache) >= 128:
        _function_path_cache.clear()
    _function_path_cache[path] = resolved
    return resolved


def function_path(struct: Any, name: str) -> str:
    """Walk superfields to find the owning UFunction path name."""
    target = name.casefold()
    for parent in struct._superfields():
        try:
            fn = parent._find(name)
        except (AttributeError, ValueError):
            continue
        if fn is not None and str(fn.Class.Name) == 'Function' and str(fn.Name).casefold() == target:
            return fn._path_name()
    raise ValueError(f'{struct.Name}.{name}: reflected function unavailable')


def find_function(obj: Any, name: str) -> Any:
    """Resolve a reflected UFunction directly on obj.Class."""
    fn = obj.Class._find(name)
    if fn is None or str(fn.Class.Name) != 'Function':
        raise ValueError(f'{obj.Class.Name}.{name} is not a reflected function')
    return fn


def require_prop(struct: Any, name: str, kind: str) -> Any:
    """Verify that struct defines a scalar property of the expected class."""
    prop = struct._find_prop(name)
    if str(prop.Class.Name) != kind or int(prop.ArrayDim) != 1:
        raise ValueError(f'{name}: expected scalar {kind}')
    return prop


def require_obj_prop(obj: Any, name: str, kind: str) -> Any:
    """Verify that obj.Class defines a scalar property of the expected class."""
    return require_prop(obj.Class, name, kind)


def function_params(fn: Any) -> dict[str, str]:
    """Return {lowercase_param_name: property_class_name} for input parameters."""
    return {
        str(p.Name).casefold(): str(p.Class.Name)
        for p in fn._properties()
        if int(p.PropertyFlags) & 0x80 and not int(p.PropertyFlags) & 0x400
    }


class HookGroup:
    """Owned hook ledger with SDK 3.2.0 preflight/postflight verification."""

    def __init__(self, prefix: str = '', registry: Any = None,
                 active_check: Any = None, on_error: Any = None) -> None:
        self.prefix = prefix
        self._explicit_registry = registry
        self.active_check = active_check
        self.on_error = on_error
        self.ledger: list[tuple[str, Any, str]] = []
        self._running: set[str] = set()

    def _registry(self) -> Any:
        return self._explicit_registry if self._explicit_registry is not None else unrealsdk.hooks

    def ident(self, tag: str) -> str:
        return f'{self.prefix}:{tag}' if self.prefix else tag

    def _tag_from_ident(self, identifier: str) -> str:
        prefix = f'{self.prefix}:' if self.prefix else ''
        return identifier.removeprefix(prefix) if prefix else identifier

    def has_tag(self, tag: str) -> bool:
        identifier = self.ident(tag)
        return any(existing == identifier for _, _, existing in self.ledger)

    def register(self, path: str, kind: Any, tag: str, callback: Any, *,
                 guarded: bool = True, replace: bool = False) -> tuple[str, Any, str]:
        """Install an owned hook after verifying preflight absence and postflight presence.

        Args:
            guarded: Skip while inactive or re-entered, and route exceptions to `on_error(tag, exc)`.
            replace: Take over a stale hook with our identifier, left behind by a module reload.
        """
        reg = self._registry()
        identifier = self.ident(tag)
        entry = (path, kind, identifier)
        if entry in self.ledger:
            if reg.has_hook(*entry):
                return entry
            self.ledger.remove(entry)
        if replace and reg.has_hook(*entry):
            reg.remove_hook(*entry)
        if reg.has_hook(*entry):
            raise RuntimeError(f'Hook already registered: {identifier}')

        if guarded:
            def handler(obj, args, ret, func):
                if (self.active_check is not None and not self.active_check()) or tag in self._running:
                    return None
                self._running.add(tag)
                try:
                    return callback(obj, args, ret, func)
                except Exception as exc:
                    if self.on_error is not None:
                        self.on_error(tag, exc)
                        return None
                    raise
                finally:
                    self._running.discard(tag)
        else:
            handler = callback

        self.ledger.append(entry)
        try:
            reg.add_hook(*entry, handler)
        except Exception:
            try:
                if not reg.has_hook(*entry) and entry in self.ledger:
                    self.ledger.remove(entry)
            except Exception:
                pass
            raise

        if not reg.has_hook(*entry):
            self.ledger.remove(entry)
            raise RuntimeError(f'Hook registration failed: {identifier}')
        return entry

    def remove_entry(self, entry: tuple[str, Any, str]) -> None:
        """Remove one owned hook entry, keeping the ledger honest on SDK faults."""
        reg = self._registry()
        if reg.has_hook(*entry):
            removal_error = None
            try:
                reg.remove_hook(*entry)
            except Exception as exc:
                removal_error = exc
            if reg.has_hook(*entry):
                if removal_error is not None:
                    raise removal_error
                raise RuntimeError(f'Hook still registered: {entry[2]}')
        if entry in self.ledger:
            self.ledger.remove(entry)
        self._running.discard(self._tag_from_ident(entry[2]))

    def remove_tags(self, *tags: str) -> None:
        """Remove any ledger entries matching the given tags."""
        identifiers = {self.ident(tag) for tag in tags}
        for entry in tuple(self.ledger):
            if entry[2] in identifiers:
                self.remove_entry(entry)

    def clear(self, *, retry: bool = False) -> list[Exception]:
        """Attempt to remove all owned hooks, returning any errors without aborting."""
        errors: list[Exception] = []
        for entry in tuple(self.ledger):
            try:
                self.remove_entry(entry)
            except Exception as exc:
                errors.append(exc)
        if retry and self.ledger:
            errors.clear()
            for entry in tuple(self.ledger):
                try:
                    self.remove_entry(entry)
                except Exception as exc:
                    errors.append(exc)
        self._running.clear()
        return errors


class PlayerInputMux:
    """Multiplexes on-demand WillowPlayerInput:PlayerInput listeners into one hook."""

    _ORDER = ('binding-service', 'restart-recovery')
    _TAG = 'player-input'
    _FN_PATH = 'WillowGame.WillowPlayerInput:PlayerInput'

    def __init__(self, hooks: HookGroup, active_check: Any = None) -> None:
        self._hooks = hooks
        self._active_check = active_check
        self._handlers: dict[str, Any] = {}

    def set_handler(self, name: str, callback: Any | None) -> None:
        """Enable or disable a named PlayerInput listener, managing the single hook."""
        if callback is None:
            self._handlers.pop(name, None)
            if not self._handlers:
                self._hooks.remove_tags(self._TAG)
            return
        was_present = name in self._handlers
        previous = self._handlers.get(name)
        self._handlers[name] = callback
        if not self._hooks.has_tag(self._TAG):
            try:
                path = resolve_function_path(self._FN_PATH)
                self._hooks.register(path, Type.POST_UNCONDITIONAL, self._TAG, self._dispatch)
            except Exception:
                if was_present:
                    self._handlers[name] = previous
                else:
                    self._handlers.pop(name, None)
                raise

    def clear(self) -> None:
        """Clear all multiplexed handlers and remove the shared hook."""
        self._handlers.clear()
        self._hooks.remove_tags(self._TAG)

    def _dispatch(self, obj: Any, args: Any, ret: Any, func: Any) -> None:
        for name in self._ORDER:
            if self._active_check is not None and not self._active_check():
                break
            cb = self._handlers.get(name)
            if cb is not None:
                cb(obj, args, ret, func)
