"""Schema-driven override-tree validation, snapshotting, and merging.

This module owns the instance-free override-tree machinery shared by
`DotEnvConfig.load(..., overrides=...)`, `DotEnvConfig.reload(..., overrides=...)`,
and `DotEnvConfig.with_overrides(...)`:

- combining positional and keyword override arguments (`merge_override_updates`),
- validating and partitioning nested override mappings against a config schema
  ahead of any dotfile I/O (`partition_override_mapping`, `validated_overrides`),
- snapshotting, merging, and rendering value-free field paths for secret-safe
  override replay across reloads (`merge_recorded_overrides`, `record_overrides`,
  `_RecordedOverrides`).

Dependencies are strictly one-way (`_overrides` -> `_schema`, `_typing`,
`exceptions`, `fields`; `DotEnvConfig` is imported only under `TYPE_CHECKING`).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn, cast

from dotenvmodel._schema import is_nested_config_type
from dotenvmodel._typing import resolve_type_aliases
from dotenvmodel.exceptions import _raise_without_context
from dotenvmodel.fields import smart_deepcopy

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig


def merge_override_updates(
    overrides: Mapping[str, object] | None,
    updates: Mapping[str, object],
) -> dict[str, object]:
    """Combine `with_overrides()`'s positional mapping with its keyword updates.

    Args:
        overrides: The positional-only override mapping, or None when absent.
        updates: The keyword updates collected by `**updates`.

    Returns:
        One mapping of field name to override value.

    Raises:
        TypeError: If *overrides* is not a mapping, or a field is named both
            positionally and as a keyword argument (an ambiguity the caller
            must resolve rather than one silently winning).
    """
    if overrides is None:
        return dict(updates)
    if not isinstance(overrides, Mapping):
        raise TypeError(
            "with_overrides() takes a mapping of field names as its positional "
            f"argument, got {type(overrides).__name__}"
        )
    duplicates = overrides.keys() & updates.keys()
    if duplicates:
        raise TypeError(
            "override field(s) given both positionally and as keyword arguments: "
            f"{', '.join(sorted(duplicates))}"
        )
    return {**overrides, **updates}


def _unknown_override_key_message(cls: type[DotEnvConfig], key: object) -> str:
    """Diagnostic for an override key that names no field of *cls*.

    Keys are Python field names. An environment variable name is resolved
    from the environment rather than stated as an override, and a dotted path
    (``"db.port"``) is not a field, so both are rejected with the accepted
    spelling. The field list keeps the message actionable without echoing any
    override value.
    """
    dotted_hint = (
        "; nest a mapping keyed by field name instead of a dotted path"
        if isinstance(key, str) and "." in key
        else ""
    )
    available = ", ".join(sorted(cls._fields)) or "none"
    return (
        f"unknown override field {key!r} for {cls.__name__}{dotted_hint}; "
        f"override keys are Python field names: {available}"
    )


def _non_mapping_section_message(cls: type[DotEnvConfig], key: object, value: object) -> str:
    """Diagnostic for a nested section overridden with a non-mapping value."""
    return (
        f"override for nested section {key!r} on {cls.__name__} must be "
        f"a mapping of field names, got {type(value).__name__}"
    )


def nested_section_class(field_type: object) -> type[DotEnvConfig] | None:
    """The section class a nested-section annotation names, else None.

    `is_nested_config_type()` already expands type aliases to decide whether a
    field is a section. Expanding again here hands the override walk a class to
    read `_fields` from, rather than the alias object the annotation holds.
    """
    if not is_nested_config_type(field_type):
        return None
    return cast("type[DotEnvConfig]", resolve_type_aliases(field_type))


def partition_override_mapping(
    cls: type[DotEnvConfig], overrides: Mapping[str, object]
) -> tuple[list[str], dict[str, Mapping[str, object]]]:
    """Validate one section's override keys and split leaves from sections.

    The single classification step shared by `with_overrides()` (which then
    applies the values) and by `load()` / `reload()` (which only validate the
    tree before reading any dotfile).

    Args:
        cls: The class the mapping's keys must belong to.
        overrides: Field name to override value for this section.

    Returns:
        The leaf field names in mapping order, and the nested section field
        names mapped to their own override mappings.

    Raises:
        ValueError: If a key names no field of *cls*.
        TypeError: If a nested section is overridden with a non-mapping
            (including a whole `DotEnvConfig` instance).
    """
    leaf_keys: list[str] = []
    nested: dict[str, Mapping[str, object]] = {}
    for key, value in overrides.items():
        if key not in cls._fields:
            raise ValueError(_unknown_override_key_message(cls, key))
        if nested_section_class(cls._fields[key][0]) is not None:
            if not isinstance(value, Mapping):
                raise TypeError(_non_mapping_section_message(cls, key, value))
            nested[key] = value
        else:
            leaf_keys.append(key)
    return leaf_keys, nested


def _validate_override_tree(cls: type[DotEnvConfig], overrides: Mapping[str, object]) -> bool:
    """Reject an invalid override tree and report whether it names any leaves.

    Walks the mapping against the class schema recursively, so an unknown key,
    a dotted path, an environment variable name, or a non-mapping nested value
    surfaces as `ValueError` / `TypeError` even when the load would otherwise
    fail on an unreadable directory or a missing file. Values themselves are
    not adopted here: coercion needs the loaded layers for a blank-value
    default fallback. Empty nested mappings are valid no-ops and do not count
    as overrides to record.
    """
    leaf_keys, nested = partition_override_mapping(cls, overrides)
    has_overrides = bool(leaf_keys)
    for key, child_overrides in nested.items():
        # Partitioning only routes a key here when the annotation is a section.
        child_cls = cast("type[DotEnvConfig]", nested_section_class(cls._fields[key][0]))
        if _validate_override_tree(child_cls, child_overrides):
            has_overrides = True
    return has_overrides


def validated_overrides(
    cls: type[DotEnvConfig],
    overrides: Mapping[str, object] | None,
    *,
    subject: str,
) -> Mapping[str, object] | None:
    """Validate `load()` / `reload()` overrides ahead of any dotfile I/O.

    Args:
        cls: The class the overrides will be layered onto.
        overrides: The caller's mapping, or None when the call passed none.
        subject: The public call being made, used in the container diagnostic.

    Returns:
        None for absent or empty overrides, including nested mappings that name
        no leaf fields, so an override-free load records no snapshot and stays
        pickleable.

    Raises:
        TypeError: If *overrides* is not a mapping, or a nested section is
            overridden with a non-mapping.
        ValueError: If a key names no field of the section it applies to.
    """
    if overrides is None:
        return None
    if not isinstance(overrides, Mapping):
        raise TypeError(
            f"{subject} overrides must be a mapping of field names, got {type(overrides).__name__}"
        )
    if not overrides:
        return None
    if not _validate_override_tree(cls, overrides):
        return None
    return overrides


def _snapshot_override_value(
    value: object,
    memo: dict[int, Any],
) -> object:
    """Copy one override value so later caller mutation cannot reach a snapshot.

    Mappings become plain dicts — including a read-only `MappingProxyType`,
    which `copy.deepcopy` cannot handle — which is the shape the nested-section
    contract validates against. Everything else uses `smart_deepcopy`, so
    lists, sets, tuples, and custom containers are isolated while exact-type
    immutable values (`SecretStr`, DSNs, scalars) are shared unchanged. A
    shared memo breaks self-referential container cycles instead of raising
    `RecursionError`.
    """
    value_id = id(value)
    if value_id in memo:
        return memo[value_id]
    if isinstance(value, Mapping):
        copied: dict[object, object] = {}
        memo[value_id] = copied
        for key, item in value.items():
            copied[key] = _snapshot_override_value(item, memo)
        return copied
    return smart_deepcopy(value, memo)


def _override_leaf_paths(
    cls: type[DotEnvConfig],
    overrides: Mapping[str, object],
    prefix: str = "",
) -> tuple[str, ...]:
    """Dotted leaf field paths of an override tree, for a value-free diagnostic.

    The schema distinguishes a nested section from a container-typed leaf, so a
    ``dict``-valued override renders as its own field name (``labels``) instead
    of leaking its keys as if they were nested fields. Every key belongs to a
    validated tree, so it names a field of the class being walked.
    """
    paths: list[str] = []
    for key, value in overrides.items():
        path = f"{prefix}{key}"
        child_cls = nested_section_class(cls._fields[key][0])
        if child_cls is not None and isinstance(value, Mapping):
            paths.extend(_override_leaf_paths(child_cls, value, f"{path}."))
        else:
            paths.append(path)
    return tuple(paths)


def _has_override_leaves(
    cls: type[DotEnvConfig],
    overrides: Mapping[str, object],
) -> bool:
    """Whether a validated override mapping names at least one leaf field."""
    for key, value in overrides.items():
        child_cls = nested_section_class(cls._fields[key][0])
        if child_cls is not None and isinstance(value, Mapping):
            if _has_override_leaves(child_cls, value):
                return True
        else:
            return True
    return False


def merge_recorded_overrides(
    cls: type[DotEnvConfig],
    recorded: Mapping[str, object],
    applied: Mapping[str, object],
) -> dict[str, object]:
    """Layer newly applied overrides over an existing recorded snapshot.

    Only a nested section merges recursively; a container-typed leaf such as a
    ``dict`` field replaces its recorded value wholesale, exactly as
    `with_overrides()` applied it. Both mappings were validated against the
    same schema, so every key is a field of *cls*.
    """
    merged = dict(recorded)
    for key, value in applied.items():
        existing = recorded.get(key)
        child_cls = nested_section_class(cls._fields[key][0])
        if child_cls is not None and isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged[key] = merge_recorded_overrides(child_cls, existing, value)
        else:
            merged[key] = value
    return merged


def record_overrides(
    cls: type[DotEnvConfig],
    overrides: Mapping[str, object] | None,
) -> _RecordedOverrides | None:
    """Build a `_RecordedOverrides` snapshot when *overrides* names at least one leaf.

    Returns ``None`` for absent or leaf-free mappings (including empty nested
    subtrees), so sections with no effective overrides stay picklable.
    """
    if not overrides or not _has_override_leaves(cls, overrides):
        return None
    return _RecordedOverrides(cls, overrides)


class _RecordedOverrides:
    """Value-free snapshot of the override tree a load applied.

    `load(..., overrides=...)` and `reload(..., overrides=...)` record the
    overrides they applied, so a later bare `reload()` replays them instead of
    silently dropping back to the environment cascade. `with_overrides()`
    layers its applied overrides onto the same snapshot, so a `reload()` on its
    copy keeps them.

    Override values are caller-supplied and retained in their original Python
    form rather than a schema-masked representation (a plain ``str`` passed for
    a ``sensitive=True`` field, for example). The snapshot is therefore
    secret-safe by construction:

    - it stores a defensive copy of the tree, so mutating the mapping or a
      nested container the caller passed cannot change what a `reload()` replays;
    - `__repr__` renders field paths only, so rendering the snapshot in debug
      output or a log line never prints its retained values (the containing
      instance's own fields still hold the applied values);
    - `__reduce__` refuses to pickle, so a config carrying recorded overrides
      is never silently serialized into a cache, a task queue, or a log. Call
      `reload(overrides={})` to clear the snapshot and restore pickleability.

    There are no mutators: the only consumers read the tree for a replay or
    merge it into a new snapshot.
    """

    __slots__ = ("_field_paths", "_values")

    def __init__(self, cls: type[DotEnvConfig], overrides: Mapping[str, object]) -> None:
        memo: dict[int, Any] = {}
        self._values: Mapping[str, object] = MappingProxyType(
            {key: _snapshot_override_value(value, memo) for key, value in overrides.items()}
        )
        self._field_paths = _override_leaf_paths(cls, self._values)

    def values(self) -> Mapping[str, object]:
        """The recorded override tree, for read-only replay."""
        return self._values

    def __repr__(self) -> str:
        return f"{type(self).__name__}({', '.join(self._field_paths)})"

    def __reduce__(self) -> NoReturn:
        _raise_without_context(
            TypeError(
                "a config instance with recorded overrides cannot be pickled: override "
                "values can hold secrets and pickling would serialize them unmasked. "
                "Call reload(overrides={}) to clear the recorded overrides first."
            )
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> _RecordedOverrides:
        # Immutable in use, so a deep copy of the owning config can share it.
        return self
