"""Reload staging clones, nested override cloning, and detached-clone cleanup.

`reload()` must never leave a half-loaded config behind, and `with_overrides()`
must never mutate its source. Both stage their work on a shallow clone
allocated without running ``__init__``. This module owns that machinery:

- `_iter_slot_names()` is the authoritative record of copyable instance
  attribute names: the member descriptors declared in ``__slots__`` across an
  instance's MRO.
- `_clone_staging_instance()` allocates the staging clone; `_commit_staged_state()`
  lands a fully staged state on the live instance; `_clear_staging_instance()`
  detaches every borrowed attribute before a clone is finalized, so a subclass
  ``__del__`` cannot release or close resources the caller's instance still owns.
- `_bound_field_value()` and `_clone_nested_sections()` build the independent
  per-section copy `with_overrides()` returns; `_NON_TRAVERSED_REFERENT_TYPES`
  bounds the `gc.get_referents` walk `_clear_detached_section_clones()` uses to
  clear only the clones a successful override hook actually detached.

`DotEnvConfig` is imported only under ``TYPE_CHECKING``; this module never
imports `dotenvmodel.config` at runtime. `_clone_nested_sections()` takes the
live config base as its ``config_base`` argument, so exact-subtype section
checks work without importing the class that defines it.
"""

from __future__ import annotations

import gc
from contextlib import suppress
from types import (
    CodeType,
    FrameType,
    FunctionType,
    MemberDescriptorType,
    ModuleType,
    TracebackType,
)
from typing import TYPE_CHECKING

from dotenvmodel._schema import resolve_nested_section
from dotenvmodel.fields import smart_deepcopy

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig


def _iter_slot_names(cls: type) -> list[str]:
    """Instance attribute names declared in ``__slots__`` across *cls*'s MRO.

    The member descriptors created by ``type`` are the authoritative record:
    their keys already include private name mangling, and they remain available
    when ``__slots__`` was a one-shot iterable consumed during class creation.
    ``__dict__`` / ``__weakref__`` are storage plumbing rather than copyable
    values, and a name declared by more than one class in the hierarchy names
    one attribute — the most-derived declaration wins.
    """
    names: dict[str, None] = {}
    for klass in cls.__mro__:
        for name, descriptor in klass.__dict__.items():
            if name not in ("__dict__", "__weakref__") and isinstance(
                descriptor, MemberDescriptorType
            ):
                names.setdefault(name, None)
    return list(names)


def _clone_staging_instance(instance: DotEnvConfig) -> DotEnvConfig:
    """Allocate an isolated shallow clone of *instance* to stage work on.

    Used by `reload()` to stage a load before committing it, and by
    `with_overrides()` to build its result copy (`_clone_nested_sections()`
    adds the per-section isolation that copy needs).

    ``object.__new__`` allocates without running ``__init__``, so a subclass
    with required constructor arguments reloads like any other. The clone is
    never built through ``copy``, so a subclass's custom ``__copy__`` cannot
    change or reject reload semantics. Instance state is copied shallowly:
    ``__dict__`` (field values plus custom attributes a ``post_load()`` hook
    may read) and every populated MRO slot. The values themselves stay
    shared, exactly as a direct reload would observe them.
    """
    staging = object.__new__(type(instance))
    object.__setattr__(staging, "__dict__", instance.__dict__.copy())
    for name in _iter_slot_names(type(instance)):
        try:
            value = object.__getattribute__(instance, name)
        except AttributeError:
            continue  # Slot declared but never populated on the source instance.
        object.__setattr__(staging, name, value)
    return staging


def _commit_staged_state(target: DotEnvConfig, staging: DotEnvConfig) -> None:
    """Commit a fully staged reload state onto *target*, with bindings replaced together.

    ``__dict__`` is replaced wholesale, so field assignments, hook mutations,
    and attributes a ``post_load()`` hook deleted all land together. Each MRO
    slot is then set or deleted to match the staged bindings. Only call this
    after every load, validation, and ``post_load()`` step has succeeded.
    """
    object.__setattr__(target, "__dict__", staging.__dict__.copy())
    for name in _iter_slot_names(type(target)):
        try:
            staged_value = object.__getattribute__(staging, name)
        except AttributeError:
            # A slot unset on staging may already be unset on the target too.
            with suppress(AttributeError):
                object.__delattr__(target, name)
        else:
            object.__setattr__(target, name, staged_value)


def _clear_staging_instance(staging: DotEnvConfig) -> None:
    """Detach all borrowed attributes from *staging* before finalization.

    A subclass implementing ``__del__`` could otherwise release or close
    resources borrowed during the shallow clone when *staging* is garbage
    collected. Clearing ``__dict__`` and every MRO slot leaves the caller's
    live instance as the sole owner of those attributes on both successful
    and failed reloads.
    """
    object.__getattribute__(staging, "__dict__").clear()
    for name in _iter_slot_names(type(staging)):
        with suppress(AttributeError):
            object.__delattr__(staging, name)


# Objects that never hold instance-owned references to a cloned nested section
# (or whose referents belong to global interpreter/module state rather than the
# returned copy).
_NON_TRAVERSED_REFERENT_TYPES = (
    type,
    ModuleType,
    FrameType,
    CodeType,
    TracebackType,
    str,
    bytes,
    bytearray,
    int,
    float,
    complex,
    bool,
    type(None),
)


def _bound_field_value(instance: DotEnvConfig, field_name: str) -> object:
    """Read *field_name* from *instance* without triggering a custom ``__getattr__``."""
    try:
        return object.__getattribute__(instance, field_name)
    except AttributeError:
        return None


def _clone_nested_sections(
    instance: DotEnvConfig,
    clones: list[DotEnvConfig],
    cloned_bindings: list[tuple[DotEnvConfig, str, DotEnvConfig]],
    *,
    config_base: type[DotEnvConfig],
) -> None:
    """Detach every declared field value and nested section from its source.

    `_clone_staging_instance()` copies attribute bindings shallowly. Override
    hooks may mutate field containers in place as well as assign to sections,
    so leaf values use the same smart deep copy as per-load defaults and every
    nested section is cloned in turn. *clones* records each allocation for
    failure cleanup without relying on attributes a hook may have changed, and
    *cloned_bindings* records each ``(parent, field_name, child_clone)`` edge
    in preorder so the success path can verify untouched trees without walking
    the object graph.

    *config_base* is the live config base class the caller owns, so the
    section check stays an exact `DotEnvConfig` subtype test without importing
    the module that defines it at runtime.
    """
    for field_name, (field_type, _field_info) in type(instance)._fields.items():
        if resolve_nested_section(field_type) is None:
            try:
                value = object.__getattribute__(instance, field_name)
            except AttributeError:
                continue
            copied = smart_deepcopy(value)
            if copied is not value:
                setattr(instance, field_name, copied)
            continue
        section = _bound_field_value(instance, field_name)
        if not isinstance(section, config_base):
            # An inactive Optional[NestedConfig] is None (or a hook may have
            # deleted or replaced the attribute); there is no section state to
            # clone.
            continue
        clone = _clone_staging_instance(section)
        clones.append(clone)
        cloned_bindings.append((instance, field_name, clone))
        _clone_nested_sections(clone, clones, cloned_bindings, config_base=config_base)
        setattr(instance, field_name, clone)


def _clear_detached_section_clones(
    instance: DotEnvConfig,
    clones: list[DotEnvConfig],
    cloned_bindings: list[tuple[DotEnvConfig, str, DotEnvConfig]],
) -> None:
    """Clear nested clones a successful override hook detached from the result.

    A clone still reachable from *instance* — through its declared fields,
    custom attributes, slots, closures, bound methods, built-in containers, or
    arbitrary wrapper objects (such as `SimpleNamespace` or slotted classes) —
    stays completely intact. Only a clone no longer reachable from *instance*
    is cleared, so its finalizer cannot release resources borrowed from the
    source config when the dropped clone is garbage collected.
    """
    if len(clones) <= 1:
        return

    # Fast path: when every cloned section is still bound to its original
    # parent field, no hook detached a section and no graph walk is needed.
    attached: set[int] = {id(instance)}
    for parent, field_name, child in cloned_bindings:
        if id(parent) in attached and _bound_field_value(parent, field_name) is child:
            attached.add(id(child))
    if len(attached) == len(clones):
        return

    # A hook deleted or replaced at least one section attribute. Walk outgoing
    # runtime references via `gc.get_referents` (CPython's `tp_traverse`, which
    # descends through any object's __dict__, __slots__, containers, closures,
    # and C-extension wrappers without invoking user properties or __getattr__),
    # skipping types, modules, frames/code, primitives, and function __globals__.
    target_ids = {id(staged) for staged in clones[1:]}
    seen: set[int] = set()
    retained: set[int] = set()
    pending: list[object] = [instance]
    while pending and len(retained) < len(target_ids):
        current = pending.pop()
        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)
        if current_id in target_ids:
            retained.add(current_id)
        if isinstance(current, _NON_TRAVERSED_REFERENT_TYPES):
            continue
        if isinstance(current, FunctionType):
            if current.__closure__ is not None:
                pending.extend(current.__closure__)
            if current.__defaults__ is not None:
                pending.append(current.__defaults__)
            if current.__kwdefaults__ is not None:
                pending.append(current.__kwdefaults__)
            if current.__dict__:
                pending.append(current.__dict__)
            continue
        pending.extend(gc.get_referents(current))

    for staged in reversed(clones[1:]):
        if id(staged) not in retained:
            _clear_staging_instance(staged)
