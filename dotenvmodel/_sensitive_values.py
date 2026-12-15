"""Plaintext extraction of the sensitive values a loaded config holds.

`DotEnvConfig.iter_sensitive_values()` yields the actual secret material an
instance carries, so a caller can seed a log scrubber or a redaction filter
from one supported surface instead of hand-rolling a recursive walk.

This module owns the value-level walk behind that method. It is deliberately
side-effect free: no logging (every yielded string is plaintext, so nothing
here may write it anywhere), no I/O, and no type coercion. The walk is driven
by the field's declared annotation rather than by the runtime container, so a
secret inside a typed collection is still found when the value itself is a
plain `str` at runtime — a `dict[SecretStr, str]` key, for example.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from enum import Enum
from typing import Annotated, Any, get_args, get_origin

from dotenvmodel._redaction import iter_url_component_secrets
from dotenvmodel._typing import unwrap_optional
from dotenvmodel.types import BaseDsn, SecretStr, contains_sensitive_type

# The container types whose declared item annotations describe their contents.
_CONTAINER_TYPES = (Mapping, list, tuple, set, frozenset)


def iter_secret_strings(
    value: object,
    node_type: object,
    *,
    in_sensitive_field: bool,
    include_dsn_credentials: bool,
) -> Iterator[str]:
    """Yield the non-empty plaintext secret strings held by *value*.

    Args:
        value: A loaded field value, possibly a container of values.
        node_type: The field's declared annotation, which decides whether a
            plain string is secret and what a container's items are. Type
            aliases inside it are expanded as the walk reaches each container.
        in_sensitive_field: Whether the owning field is effectively sensitive
            (declared `sensitive=True` or inherited from an enclosing sensitive
            section), which makes its plain strings and whole DSN URLs secret.
        include_dsn_credentials: Whether credential substrings of runtime
            `BaseDsn` values (userinfo password, `;`-params, query, fragment)
            are extracted. With `False`, a DSN contributes only its whole URL
            when the owning field is effectively sensitive (declared
            `sensitive=True` or inherited from an enclosing sensitive section).

    Yields:
        Secret strings in traversal order. The same value can be yielded more
        than once (a DSN password that needed no decoding is its own raw and
        decoded form, for instance), so callers own deduplication.
    """
    yield from _walk(
        value,
        node_type,
        in_sensitive_field=in_sensitive_field,
        include_dsn_credentials=include_dsn_credentials,
        active_containers=set(),
    )


def _walk(
    value: object,
    node_type: Any,
    *,
    in_sensitive_field: bool,
    include_dsn_credentials: bool,
    active_containers: set[int],
) -> Iterator[str]:
    """Walk one value, yielding the plaintext secrets it holds."""
    if value is None:
        return

    if isinstance(value, SecretStr):
        secret = value.get_secret_value()
        if secret:
            yield secret
        return

    if isinstance(value, BaseDsn):
        yield from _dsn_secrets(
            value,
            in_sensitive_field=in_sensitive_field,
            include_dsn_credentials=include_dsn_credentials,
        )
        return

    # Before `str`: a `str`-mixin enum member is also a `str`, and its value —
    # not its member name or string form — is what may be secret.
    if isinstance(value, Enum):
        yield from _walk(
            value.value,
            node_type,
            in_sensitive_field=in_sensitive_field,
            include_dsn_credentials=include_dsn_credentials,
            active_containers=active_containers,
        )
        return

    if isinstance(value, str):
        # `str.__str__` rather than `str(value)` so a string subclass cannot
        # substitute a masked or otherwise altered rendering for the value.
        if in_sensitive_field or contains_sensitive_type(node_type):
            plaintext = str.__str__(value)
            if plaintext:
                yield plaintext
        return

    if isinstance(value, _CONTAINER_TYPES):
        yield from _walk_container(
            value,
            node_type,
            in_sensitive_field=in_sensitive_field,
            include_dsn_credentials=include_dsn_credentials,
            active_containers=active_containers,
        )
        return

    # Every other scalar (int, float, bool, bytes, Path, UUID, datetime, ...)
    # is outside this string-extraction contract, and a generic `str()` would
    # fill a caller's scrubber with ordinary values.


def _walk_container(
    value: Mapping[Any, Any] | list[Any] | tuple[Any, ...] | set[Any] | frozenset[Any],
    node_type: Any,
    *,
    in_sensitive_field: bool,
    include_dsn_credentials: bool,
    active_containers: set[int],
) -> Iterator[str]:
    """Walk a container's items, skipping a container already being walked.

    A container already on the current path is a cycle: the enclosing frame is
    walking exactly those items, so returning here terminates self-referential
    values. The marker is removed on exit, so the same object reached again
    through another branch of the same value is still inspected under that
    branch's annotation.
    """
    marker = id(value)
    if marker in active_containers:
        return
    active_containers.add(marker)
    try:
        if isinstance(value, Mapping):
            key_type, item_type = _mapping_annotations(node_type)
            for key, item in value.items():
                # Keys are secret only when the key type is. A
                # `dict[str, str] = Field(sensitive=True)` payload must not
                # leak its ordinary key names into a scrubber, while a
                # `dict[SecretStr, str]` key is itself secret material.
                yield from _walk(
                    key,
                    key_type,
                    in_sensitive_field=False,
                    include_dsn_credentials=include_dsn_credentials,
                    active_containers=active_containers,
                )
                yield from _walk(
                    item,
                    item_type,
                    in_sensitive_field=in_sensitive_field,
                    include_dsn_credentials=include_dsn_credentials,
                    active_containers=active_containers,
                )
            return

        positional_types, repeated_type = _sequence_item_annotations(node_type)
        for index, item in enumerate(value):
            item_type = positional_types[index] if index < len(positional_types) else repeated_type
            yield from _walk(
                item,
                item_type,
                in_sensitive_field=in_sensitive_field,
                include_dsn_credentials=include_dsn_credentials,
                active_containers=active_containers,
            )
    finally:
        active_containers.discard(marker)


def _dsn_secrets(
    dsn: BaseDsn,
    *,
    in_sensitive_field: bool,
    include_dsn_credentials: bool,
) -> Iterator[str]:
    """Yield a DSN value's secret material: whole URL (when sensitive) and credentials.

    A `sensitive=True` DSN is secret as a whole — fail closed, because a
    credential can sit outside the parsed credential positions (for example a
    webhook token in the path). A DSN-typed field that is not declared
    sensitive yields only its credential components — userinfo password plus
    any sensitive `;`-params, query, or fragment values — in both raw and
    URL-decoded forms, matching the credentials `redact_url_password()` masks.
    With `include_dsn_credentials=False` the credential components are skipped
    for every runtime `BaseDsn` instance, so a sensitive DSN yields only its
    whole URL. The flag governs runtime `BaseDsn` values only: it never touches
    `SecretStr` or plain `sensitive=True` strings.
    """
    if in_sensitive_field:
        url = str.__str__(dsn)
        if url:
            yield url
    if not include_dsn_credentials:
        return
    parsed = dsn.parsed
    for password in (parsed.password, dsn.password):
        if password:
            yield password
    yield from iter_url_component_secrets(parsed)


def _mapping_annotations(node_type: Any) -> tuple[Any, Any]:
    """Return the declared key and item annotations of a mapping field."""
    args = get_args(_unwrap_container_annotation(node_type))
    if len(args) == 2:
        return args[0], args[1]
    # A bare `dict`, a `Mapping` without arguments, or a `Json[dict]` payload
    # has no declared element type to mark plain strings secret. Runtime
    # wrappers (SecretStr, DSN, Enum) and `in_sensitive_field` still apply.
    return Any, Any


def _sequence_item_annotations(node_type: Any) -> tuple[tuple[Any, ...], Any]:
    """Return a sequence field's positional annotations and its repeated one."""
    annotation = _unwrap_container_annotation(node_type)
    args = get_args(annotation)
    if get_origin(annotation) is tuple and args and args[-1] is not Ellipsis:
        # A fixed-length tuple annotates each position in turn.
        return args, Any
    # A variadic tuple, list, set, or frozenset annotates every item alike.
    return (), args[0] if args else Any


def _unwrap_container_annotation(node_type: Any) -> Any:
    """Strip `Annotated[...]` and `Optional[...]` wrappers from an annotation."""
    while True:
        if get_origin(node_type) is Annotated:
            node_type = get_args(node_type)[0]
            continue
        unwrapped = unwrap_optional(node_type)
        if unwrapped is node_type:
            return node_type
        node_type = unwrapped
