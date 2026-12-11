"""Type coercion logic for environment variable strings."""

import inspect
import logging
import re
import types
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Union, get_args, get_origin
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._constants import LOGGER_NAME, SENSITIVE_MASK
from dotenvmodel._redaction import redact_url_password

# ``unwrap_optional`` is re-exported here for callers that imported it from
# this module before it moved to ``dotenvmodel._typing``.
from dotenvmodel._typing import (
    _is_runtime_json,
    is_optional_type,
    resolve_type_aliases,
    unwrap_optional,
)
from dotenvmodel.exceptions import (
    TypeAliasResolutionError,
    TypeCoercionError,
    _has_empty_exception_chain,
    _raise_without_context,
)
from dotenvmodel.types import (
    _NOT_JSON,
    BaseDsn,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    _json_inner_type,
    contains_sensitive_type,
)

if TYPE_CHECKING:
    from dotenvmodel.fields import FieldInfo

logger = logging.getLogger(LOGGER_NAME)
_REDACTED_VALUE = SecretStr(SENSITIVE_MASK)

# Boolean spellings shared by plain ``bool`` coercion and ``Literal[True, False]``
# matching. Only the empty value differs between the two: it means ``False`` for
# a plain ``bool`` field but never selects a member inside a ``Literal``.
_BOOL_TRUE_VALUES: Final[frozenset[str]] = frozenset(("true", "1", "yes", "on", "t", "y"))
_BOOL_FALSE_VALUES: Final[frozenset[str]] = frozenset(("false", "0", "no", "off", "f", "n"))

# Built-in DSN types raise fixed, credential-free construction messages. A
# user-defined BaseDsn subclass is arbitrary code whose exception prose may
# embed the rejected value, so it gets a generic diagnostic instead.
_BUILTIN_DSN_TYPES: Final[frozenset[type[Any]]] = frozenset((HttpUrl, PostgresDsn, RedisDsn))

# Scalar types whose empty external value ("") means "unset" rather than a
# value. Exact-type membership is deliberate: an Enum/IntEnum subclass (an
# IntEnum is an int) and a custom str subclass keep their own coercion of a
# blank string.
_NON_STRING_SCALAR_TYPES: Final[frozenset[type[Any]]] = frozenset(
    (bool, int, float, Decimal, UUID, datetime, timedelta, Path)
)


def _coercion_error_value(value: Any, field_type: TypeForm[Any]) -> Any:
    """Mask ``value`` when ``field_type`` carries sensitive data."""
    if value is not None and contains_sensitive_type(field_type):
        return _REDACTED_VALUE
    return value


def _is_value_free_coercion_error(error: TypeCoercionError) -> bool:
    """Whether *error* deliberately detached its input and exception chain."""
    return error.value is None and _has_empty_exception_chain(error)


def is_string_like_type(field_type: TypeForm[Any]) -> bool:
    """Check whether a field type is string-like (eligible for ``strip``).

    Unwraps ``Optional[T]`` and checks for ``str``, ``SecretStr``, a
    ``str`` subclass (e.g. ``HttpUrl``, ``PostgresDsn``, ``RedisDsn``), or a
    ``Literal[...]`` whose every argument is ``str`` (e.g.
    ``Literal["dev", "prod"]``), so that strip is applied before coercion.
    Aliases are expanded first; a type whose aliases cannot be resolved is
    reported as non-string-like so class construction and stripping never
    crash on it.

    Args:
        field_type: The field's type annotation

    Returns:
        True if the field holds a string-like value
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    unwrapped = unwrap_optional(resolved)
    if inspect.isclass(unwrapped):
        return issubclass(unwrapped, (str, SecretStr))
    origin = get_origin(unwrapped)
    if origin is Literal:
        args = get_args(unwrapped)
        return bool(args) and all(isinstance(arg, str) for arg in args)
    return False


def is_non_string_scalar_type(field_type: TypeForm[Any]) -> bool:
    """Check whether a field type treats a blank external value as unset.

    An empty external value (``""``) already means "unset" for the scalar
    types in :data:`_NON_STRING_SCALAR_TYPES`, and for bare ``Json`` /
    ``Json[T]`` (which have no container shape to fill). Callers normalize a
    whitespace-only external value to ``""`` so it takes the same unset path
    instead of reaching coercion.

    Container ``Json[list]`` / ``Json[dict]`` are excluded so they keep their
    declared shape (embedded and optional forms included). String-like types
    retain their configured stripping, while ``Enum`` / ``IntEnum`` and
    ``Literal`` retain their existing member validation without this unset
    normalization.

    Args:
        field_type: The field's type annotation

    Returns:
        True if a blank external value is unset for this field type
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    unwrapped = unwrap_optional(resolved)
    if isinstance(unwrapped, type) and unwrapped in _NON_STRING_SCALAR_TYPES:
        return True
    inner_type = _json_inner_type(unwrapped)
    if inner_type is _NOT_JSON:
        return False
    return (get_origin(inner_type) or inner_type) not in (list, dict)


def is_literal_or_enum_type(field_type: TypeForm[Any]) -> bool:
    """Check whether a field type is a ``Literal[...]`` or an ``Enum`` subclass.

    Both match the external string against their declared members, so a value
    they cannot match is reported as a coercion error instead of normalizing
    onto the blank-value path. Aliases are expanded first; a type whose aliases
    cannot be resolved is reported as neither.

    Args:
        field_type: The field's type annotation

    Returns:
        True for a ``Literal[...]`` or an ``Enum`` field type
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    if get_origin(resolved) is Literal:
        return True
    return inspect.isclass(resolved) and issubclass(resolved, Enum)


def matches_declared_member(field_type: TypeForm[Any], value: str) -> bool:
    """Check whether ``value`` is already one of the type's declared members.

    Member matching outranks value normalization: a value the author declared
    verbatim — including a whitespace-bearing ``Literal``/``Enum`` member — is
    that member, so ``strip`` must not rewrite it into a different value (or
    into no match at all). Uses coercion's own matching, so this answer and the
    value actually loaded cannot disagree about which spellings are members.

    Only ``Literal`` and ``Enum`` fields declare members; every other type —
    ``str``, ``SecretStr``, DSNs — has none and always normalizes.

    Args:
        field_type: The field's type annotation
        value: The raw external value, before any stripping

    Returns:
        True when ``value`` matches a declared member of the field type
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    resolved = unwrap_optional(resolved)
    if get_origin(resolved) is Literal:
        return bool(_match_literal_members(get_args(resolved), value))
    if inspect.isclass(resolved) and issubclass(resolved, Enum):
        return _match_enum_member(resolved, value) is not None
    return False


def apply_strip(value: str, mode: bool | str | re.Pattern[str]) -> str:
    """Apply a strip mode to a raw string value.

    Args:
        value: The raw string from the environment
        mode: Strip mode — ``True`` for whitespace stripping, ``False`` for no
            stripping, a non-empty ``str`` for char-set stripping
            (``value.strip(chars)``), or a compiled ``re.Pattern`` to remove
            every match (``pattern.sub("", value)``)

    Returns:
        The stripped string
    """
    if mode is False:
        return value
    if mode is True:
        return value.strip()
    if isinstance(mode, str):
        return value.strip(mode)
    return mode.sub("", value)


def _is_unusable_json(field_type: TypeForm[Any]) -> bool:
    """True for a ``Json[...]`` annotation whose payload cannot be resolved.

    ``types._json_inner_type`` answers ``_NOT_JSON`` both for a non-Json type
    and for a ``Json[...]`` whose payload alias failed to resolve; only the
    runtime class keeps the two apart. Coercion must not treat the latter as
    an ordinary empty scalar.
    """
    return _is_runtime_json(field_type) and _json_inner_type(field_type) is _NOT_JSON


def _empty_json_value(field_type: TypeForm[Any]) -> Any:
    """Return the value an empty external string produces for ``field_type``.

    ``Json[list]`` / ``Json[list[T]]`` yield ``[]`` and ``Json[dict]`` /
    ``Json[dict[K, V]]`` yield ``{}`` — the same empty collections the plain
    collection types produce, and never a ``None`` that violates the declared
    shape or bypasses a default. Bare ``Json`` and scalar ``Json[T]`` have no
    container shape to fill, and every non-Json type keeps the ordinary
    empty-string -> ``None`` coercion.
    """
    inner_type = _json_inner_type(field_type)
    if inner_type is _NOT_JSON:
        return None
    container = get_origin(inner_type) or inner_type
    if container is list:
        return []
    if container is dict:
        return {}
    return None


def coerce_value(
    field_name: str,
    value: str | None,
    field_type: TypeForm[Any],
    env_var_name: str,
    field_info: "FieldInfo | None" = None,
) -> Any:
    """Coerce a string value from an environment variable to the target type.

    When to use:
        - Called automatically by `DotEnvConfig.load()` — rarely called directly
        - Call directly if you need to coerce a value outside of config loading

    Supported types:
        - Basic: `str`, `int`, `float`, `bool`, `Path`
        - Collections: `list[T]`, `set[T]`, `tuple[T, ...]`, `dict[K, V]`
        - Advanced: `UUID`, `Decimal`, `datetime`, `timedelta`
        - Special: `SecretStr`, `BaseDsn` subclasses (including `HttpUrl`,
          `PostgresDsn`, and `RedisDsn`), `Json[T]`
        - Optional: `T | None`, `Optional[T]`
        - Literal: `Literal["a", "b"]` plus non-string members matched by
          exact type (`Literal[1, 2]`, `Literal[True, False]`,
          `Literal[MyEnum.A]`, `Literal[b"x"]`)
        - Aliases: `type Port = int` (and `typing_extensions.TypeAliasType`)
          behave exactly like the annotation they stand for, including inside
          collections, unions, and `Json[...]` payloads

    Args:
        field_name: Name of the field being coerced (for error messages)
        value: String value from environment variable (or None)
        field_type: Target type to coerce to
        env_var_name: Name of the environment variable (for error messages)
        field_info: Optional field metadata (used for separator, url_unquote, etc.)

    Returns:
        Coerced value of the target type. An empty value yields `""` for `str`,
        `False` for `bool`, `None` for Optional and other scalar types, and an
        empty collection for collection types (including `Json[list]` / `Json[dict]`).
        Enum rejects an empty value that matches no member (a declared `""`
        member still matches); Literal accepts one only when `""` is an
        allowed member.

    Raises:
        TypeCoercionError: If coercion fails (with helpful error message)
        TypeError: For unsupported non-optional Union types

    See Also:
        - [`FieldInfo`][dotenvmodel.fields.FieldInfo]: Provides separator and other options.
        - [`TypeCoercionError`][dotenvmodel.exceptions.TypeCoercionError]: Exception on failure.
    """
    # Handle None/Optional types
    try:
        field_type = resolve_type_aliases(field_type)
    except TypeAliasResolutionError as exc:
        raise TypeCoercionError(
            field_name=field_name,
            value=_coercion_error_value(value, field_type),
            error_msg=str(exc),
            field_type=field_type,
            env_var_name=env_var_name,
        ) from exc
    origin = get_origin(field_type)

    # Handle Literal types first
    if origin is Literal:
        return _coerce_literal(field_name, value, field_type, env_var_name)

    # Handle non-optional Enum types directly
    # Note: Optional[Enum] is handled by Union handler first, which then recursively calls this
    if inspect.isclass(field_type) and issubclass(field_type, Enum):
        return _coerce_enum(field_name, value, field_type, env_var_name)

    # Handle Union types (including Optional[T] and str | None)
    # types.UnionType is for `str | None` syntax, typing.Union is for `Union[str, None]`
    if origin is types.UnionType or origin is Union:
        args = get_args(field_type)
        # Filter out NoneType to get non-None types
        non_none_types = [arg for arg in args if arg is not type(None)]

        if len(non_none_types) == len(args):
            # No None in args - this is a non-Optional Union (e.g., Union[str, int])
            type_names = ", ".join(
                str(arg.__name__ if hasattr(arg, "__name__") else arg) for arg in args
            )
            raise TypeCoercionError(
                field_name=field_name,
                value=_coercion_error_value(value, field_type),
                error_msg=f"Union types with multiple non-None types are not supported. "
                f"Use Optional[T] or T | None for nullable fields. Got: Union[{type_names}]",
                field_type=field_type,
                env_var_name=env_var_name,
            )

        if len(non_none_types) != 1:
            # Multiple non-None types (e.g., Union[str, int, None])
            type_names = ", ".join(
                str(arg.__name__ if hasattr(arg, "__name__") else arg) for arg in non_none_types
            )
            raise TypeCoercionError(
                field_name=field_name,
                value=_coercion_error_value(value, field_type),
                error_msg=f"Union types with multiple non-None types are not supported. "
                f"Got non-None types: {type_names}",
                field_type=field_type,
                env_var_name=env_var_name,
            )

        # This is Optional[T] or T | None. A blank value still reaches an
        # unusable Json payload so its declaration error cannot be bypassed.
        actual_type = non_none_types[0]
        if value is None or (value == "" and not _is_unusable_json(actual_type)):
            return None
        return coerce_value(field_name, value, actual_type, env_var_name, field_info)

    # Handle other generic types (list, dict, set, tuple)
    if origin is not None and origin not in (Literal,):
        # This is a generic type like list[str], dict[str, str], etc.
        separator = field_info.separator if field_info else ","
        return _coerce_generic(
            field_name, value, field_type, origin, env_var_name, separator, field_info
        )

    # If value is None, return None (empty string handling depends on type)
    if value is None:
        return None

    # Handle bool type (empty string is falsy for bool)
    if field_type is bool:
        return _coerce_bool(field_name, value, env_var_name)

    # Handle str type explicitly - preserve empty strings
    if field_type is str:
        return value  # Allow empty strings for str fields

    # For other non-collection types (not str, not bool), an empty string is
    # treated as None, which makes a required field fail and lets a defaulted
    # non-Optional field resolve its default. The Json container shapes are
    # the exception: they fill their empty collection instead. A ``Json[...]``
    # whose payload cannot be resolved is no exception: it falls through to the
    # masked unsupported-type error instead of silently loading a default for a
    # declaration that can never coerce.
    if value == "" and not _is_unusable_json(field_type):
        return _empty_json_value(field_type)

    # Import types module here to avoid circular imports
    from dotenvmodel import types as dotenv_types

    # Handle basic and special types using match/case
    match field_type:
        case type() if field_type is int:
            try:
                return int(value)
            except (ValueError, TypeError) as e:
                raise TypeCoercionError(
                    field_name=field_name,
                    value=value,
                    error_msg=str(e),
                    field_type=int,
                    env_var_name=env_var_name,
                ) from e

        case type() if field_type is float:
            try:
                return float(value)
            except (ValueError, TypeError) as e:
                raise TypeCoercionError(
                    field_name=field_name,
                    value=value,
                    error_msg=str(e),
                    field_type=float,
                    env_var_name=env_var_name,
                ) from e

        case type() if field_type is Path:
            path = Path(value)
            if field_info and field_info.resolve_path:
                try:
                    path = path.expanduser().resolve()
                except (OSError, RuntimeError) as e:
                    sensitive = field_info is not None and field_info.sensitive
                    logger.warning(
                        "Failed to resolve path for field '%s' (value=%s): %s. Using raw path.",
                        field_name,
                        SENSITIVE_MASK if sensitive else value,
                        type(e).__name__ if sensitive else e,
                    )
            if field_info and field_info.require_exists and not path.exists():
                raise TypeCoercionError(
                    field_name=field_name,
                    value=value,
                    error_msg=f"Path does not exist: {path}",
                    field_type=Path,
                    env_var_name=env_var_name,
                )
            return path

        case type() if field_type is UUID:
            return dotenv_types.coerce_uuid(value, field_name, env_var_name)

        case type() if field_type is Decimal:
            return dotenv_types.coerce_decimal(value, field_name, env_var_name)

        case type() if field_type is datetime:
            return dotenv_types.coerce_datetime(value, field_name, env_var_name)

        case type() if field_type is timedelta:
            return dotenv_types.coerce_timedelta(value, field_name, env_var_name)

        case type() if field_type is dotenv_types.SecretStr:
            # Apply URL unquoting if requested (default: True)
            if field_info and field_info.url_unquote:
                from urllib.parse import unquote

                value = unquote(value)
            return dotenv_types.SecretStr(value)

        case type() if issubclass(field_type, BaseDsn):
            # A DSN is a connection string, so it may carry a password in the
            # userinfo or even in the port position. A construction failure
            # (`ValueError`, BaseDsn's contract) is reported with the value
            # masked and raised outside the `except` block, so neither the raw
            # value nor the original exception is attached to the caller's
            # error.
            error_msg = f"Invalid {field_type.__name__} value"
            try:
                return field_type(value)
            except ValueError as e:
                if field_type in _BUILTIN_DSN_TYPES:
                    # Built-ins never quote the value; redaction is defence in
                    # depth for their scheme/host diagnostics.
                    error_msg = redact_url_password(str(e))
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=_REDACTED_VALUE,
                    error_msg=error_msg,
                    field_type=field_type,
                    env_var_name=env_var_name,
                )
            )

        case type() if (json_inner := _json_inner_type(field_type)) is not _NOT_JSON:
            # Handle Json[T] type
            return dotenv_types.coerce_json(value, field_name, env_var_name, json_inner)

        case _:
            # If we get here, the type is not supported
            raise TypeCoercionError(
                field_name=field_name,
                value=_coercion_error_value(value, field_type),
                error_msg=f"Unsupported type: {field_type}",
                field_type=field_type,
                env_var_name=env_var_name,
            )


def _match_enum_member(enum_cls: type[Enum], value: str) -> Enum | None:
    """Return the ``enum_cls`` member matching ``value``, or ``None``.

    Matching order is the numeric value (exact, including combined flags), the
    string form of each member value, then the member name case-insensitively
    with aliases included. Shared with ``Literal`` matching so an ``Enum``
    member accepts exactly the spellings its own enum field accepts.
    """
    # Try matching by value first (exact match, including combined flags)
    try:
        return enum_cls(int(value))
    except (ValueError, KeyError, TypeError):
        pass

    # Try matching by string representation of value
    for member in enum_cls:
        if str(member.value) == value:
            return member

    # Try matching by name (case-insensitive, including aliases)
    value_upper = value.upper()
    for name, member in enum_cls.__members__.items():
        if name.upper() == value_upper:
            return member
    return None


def _coerce_enum(
    field_name: str,
    value: str | None,
    field_type: type[Enum],
    env_var_name: str,
) -> Enum:
    """
    Coerce a string value to an Enum member.

    Uses :func:`_match_enum_member`, which matches by enum value first and
    then by member name.

    Args:
        field_name: Name of the field
        value: String value from environment variable
        field_type: Enum class to coerce to
        env_var_name: Environment variable name

    Returns:
        Enum member instance

    Raises:
        TypeCoercionError: If value doesn't match any enum member
    """
    if value is not None:
        # Match members before rejecting a blank value, so an enum that
        # declares ``""`` (or a whitespace-only value) stays reachable from the
        # environment.
        matched = _match_enum_member(field_type, value)
        if matched is not None:
            return matched

    if value is None or value == "":
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg="Value cannot be None or empty for Enum type",
            field_type=field_type,
            env_var_name=env_var_name,
        )

    # No match found - provide helpful error (redacting sensitive member values)
    has_sensitive_member = contains_sensitive_type(field_type)
    valid_values = [
        redact_url_password(str.__str__(m.value)) if isinstance(m.value, BaseDsn) else str(m.value)
        for m in field_type
    ]
    valid_names = [m.name for m in field_type]

    raise TypeCoercionError(
        field_name=field_name,
        value=_REDACTED_VALUE if has_sensitive_member else value,
        error_msg=(
            f"Invalid {field_type.__name__} value. "
            f"Must be one of: {', '.join(valid_values)} "
            f"(or by name: {', '.join(valid_names)})"
        ),
        field_type=field_type,
        env_var_name=env_var_name,
    )


def _parse_bool_value(value: str, *, allow_empty: bool) -> bool | None:
    """Map a string to a boolean, or ``None`` when it is not a boolean spelling.

    ``allow_empty`` keeps the plain ``bool`` contract (``""`` and whitespace-only
    input are ``False``); ``Literal`` matching disables it so a blank value never
    selects a ``False`` member.
    """
    normalized = value.lower().strip()
    if normalized in _BOOL_TRUE_VALUES:
        return True
    if normalized in _BOOL_FALSE_VALUES:
        return False
    if allow_empty and not normalized:
        return False
    return None


def _coerce_bool(field_name: str, value: str, env_var_name: str) -> bool:
    """Coerce a string to a boolean."""
    parsed = _parse_bool_value(value, allow_empty=True)
    if parsed is not None:
        return parsed

    raise TypeCoercionError(
        field_name=field_name,
        value=value,
        error_msg="Invalid boolean value. Expected one of: true, false, 1, 0, yes, no, on, off, t, f, y, n (case-insensitive)",
        field_type=bool,
        env_var_name=env_var_name,
    )


def _match_non_string_literal_members(allowed_values: tuple[Any, ...], value: str) -> list[Any]:
    """Return every distinct non-string ``Literal`` member ``value`` matches.

    Each category is compared on its own exact type, so ``1`` (``int``) and
    ``True`` (``bool``) stay distinct matches for the same input while a
    ``bool`` member is never selected by ``type(m) is int`` and an ``IntEnum``
    member is never selected by the ``int`` pass. Matches are deduplicated by
    ``(type, member)`` so repeated declarations cannot manufacture a false
    ambiguity. Every category is collected before the caller resolves, which
    makes the outcome independent of member declaration order.

    Args:
        allowed_values: The ``Literal`` arguments, in declaration order
        value: The raw external string

    Returns:
        The distinct members that match, in declaration order
    """
    try:
        integer_value: int | None = int(value.strip())
    except ValueError:
        integer_value = None
    boolean_value = _parse_bool_value(value, allow_empty=False)
    try:
        encoded_value: bytes | None = value.encode("utf-8")
    except UnicodeEncodeError:
        # ``os.environ`` decodes undecodable bytes with ``surrogateescape``, so
        # a lone surrogate is a real external value. It has no UTF-8 spelling
        # to compare, and treating it as a non-match keeps the failure a
        # TypeCoercionError instead of an encoding crash.
        encoded_value = None

    matches: dict[tuple[type[Any], Any], Any] = {}
    for member in allowed_values:
        if type(member) is int:
            matched = integer_value is not None and member == integer_value
        elif type(member) is bool:
            matched = boolean_value is not None and member is boolean_value
        elif isinstance(member, Enum):
            matched = _match_enum_member(type(member), value) is member
        elif type(member) is bytes:
            matched = encoded_value is not None and member == encoded_value
        else:
            matched = False
        if matched:
            matches.setdefault((type(member), member), member)
    return list(matches.values())


def _match_literal_members(allowed_values: tuple[Any, ...], value: str) -> list[Any]:
    """Return every distinct declared ``Literal`` member ``value`` matches.

    An exact plain ``str`` member wins outright, so ``Literal[1, "1"]`` with
    ``"1"`` matches only ``"1"``. Otherwise the non-string members are matched
    by their own exact type (see :func:`_match_non_string_literal_members`).

    Args:
        allowed_values: The ``Literal`` arguments, in declaration order
        value: The raw external string

    Returns:
        The matching members, in declaration order
    """
    for member in allowed_values:
        if type(member) is str and member == value:
            return [member]
    return _match_non_string_literal_members(allowed_values, value)


def _coerce_literal(
    field_name: str, value: str | None, field_type: TypeForm[Any], env_var_name: str
) -> Any:
    """Coerce a value to a ``Literal`` type.

    An exact plain ``str`` member wins first, so ``Literal[1, "1"]`` with
    ``"1"`` returns ``"1"``. Non-string members are then matched by their own
    exact type (see :func:`_match_literal_members`); more than one distinct
    match is ambiguous and fails closed rather than picking by declaration
    order. ``Literal[None]`` has no external spelling, so a blank value never
    becomes ``None`` here.
    """
    if value is None:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg="Value cannot be None for Literal type",
            field_type=field_type,
            env_var_name=env_var_name,
        )

    allowed_values = get_args(field_type)
    matches = _match_literal_members(allowed_values, value)
    if len(matches) == 1:
        return matches[0]

    sensitive = contains_sensitive_type(field_type)
    if matches:
        # Type names are not secret; member values are never rendered here.
        matched_types = ", ".join(sorted({type(member).__name__ for member in matches}))
        error_msg = (
            f"Ambiguous value: it matches members of type {matched_types}. "
            "The external value must match exactly one Literal member type"
        )
    else:
        error_msg = (
            "Value must be one of the allowed sensitive values"
            if sensitive
            else f"Value must be one of: {allowed_values}"
        )
    raise TypeCoercionError(
        field_name=field_name,
        value=_REDACTED_VALUE if sensitive else value,
        error_msg=error_msg,
        field_type=field_type,
        env_var_name=env_var_name,
    )


def _coerce_generic(
    field_name: str,
    value: str | None,
    field_type: TypeForm[Any],
    origin: Any,
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
) -> Any:
    """Coerce a value to a generic type (list, dict, set, tuple)."""
    if value is None or value == "":
        # Return empty collection for generic types
        if origin is list:
            return []
        if origin is set:
            return set()
        if origin is tuple:
            return ()
        if origin is dict:
            return {}
        return None

    # Get the type arguments
    args = get_args(field_type)

    if origin is list:
        return _coerce_list(field_name, value, args, env_var_name, separator, field_info)

    if origin is set:
        return _coerce_set(field_name, value, args, env_var_name, separator, field_info)

    if origin is tuple:
        return _coerce_tuple(field_name, value, args, env_var_name, separator, field_info)

    if origin is dict:
        return _coerce_dict(field_name, value, args, env_var_name, separator, field_info)

    raise TypeCoercionError(
        field_name=field_name,
        value=_coercion_error_value(value, field_type),
        error_msg=f"Unsupported generic type: {origin}",
        field_type=field_type,
        env_var_name=env_var_name,
    )


def _coerce_list(
    field_name: str,
    value: str,
    args: tuple[type, ...],
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
    *,
    container_type: type[Any] = list,
) -> list[Any]:
    """Coerce a separated string to a list."""
    if not value:
        return []

    items = [item.strip() for item in value.split(separator)]

    # If no type argument, return list of strings
    if not args:
        return items

    # Coerce each item to the element type
    element_type = args[0]
    sensitive = contains_sensitive_type(element_type)
    result = []
    for index, item in enumerate(items):
        value_free_error_msg: str | None = None
        try:
            coerced = coerce_value(field_name, item, element_type, env_var_name, field_info)
            # Skip None values for non-optional types (empty items in non-str lists)
            # For list[str], empty items are preserved as ""
            # For list[int], empty items are skipped entirely
            if coerced is None and element_type is not str and not is_optional_type(element_type):
                continue
            result.append(coerced)
        except TypeCoercionError as e:
            if _is_value_free_coercion_error(e):
                # JSON failures own no input; keep only a payload-free index
                # locator and raise via _raise_without_context below so no
                # payload or exception chain attaches.
                value_free_error_msg = e.error_msg
            else:
                reported_item = SENSITIVE_MASK if sensitive else item
                raise TypeCoercionError(
                    field_name=field_name,
                    value=_REDACTED_VALUE if sensitive else value,
                    error_msg=(
                        f"Failed to coerce {container_type.__name__} element "
                        f"'{reported_item}': {e.error_msg}"
                    ),
                    field_type=container_type,
                    env_var_name=env_var_name,
                ) from e
        if value_free_error_msg is not None:
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=None,
                    error_msg=(
                        f"Failed to coerce {container_type.__name__} element at index "
                        f"{index}: {value_free_error_msg}"
                    ),
                    field_type=container_type,
                    env_var_name=env_var_name,
                )
            )

    return result


def _coerce_set(
    field_name: str,
    value: str,
    args: tuple[type, ...],
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
) -> set[Any]:
    """Coerce a separated string to a set."""
    list_result = _coerce_list(
        field_name, value, args, env_var_name, separator, field_info, container_type=set
    )
    return set(list_result)


def _coerce_tuple(
    field_name: str,
    value: str,
    args: tuple[type, ...],
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
) -> tuple[Any, ...]:
    """Coerce a separated string to a tuple."""
    list_result = _coerce_list(
        field_name, value, args, env_var_name, separator, field_info, container_type=tuple
    )
    return tuple(list_result)


def _coerce_dict(
    field_name: str,
    value: str,
    args: tuple[type, ...],
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
) -> dict[Any, Any]:
    """Coerce a separated string of key=value pairs to a dict."""
    if not value:
        return {}

    result = {}
    pairs = [pair.strip() for pair in value.split(separator)]

    key_type = args[0] if len(args) >= 1 else str
    value_type = args[1] if len(args) >= 2 else str
    sensitive = contains_sensitive_type(key_type) or contains_sensitive_type(value_type)

    for entry_index, pair in enumerate(pairs):
        if "=" not in pair:
            reported_pair = SENSITIVE_MASK if sensitive else pair
            raise TypeCoercionError(
                field_name=field_name,
                value=_REDACTED_VALUE if sensitive else value,
                error_msg=f"Invalid dict format. Expected 'key=value', got: {reported_pair}",
                field_type=dict,
                env_var_name=env_var_name,
            )

        key_str, val_str = pair.split("=", 1)
        key_str = key_str.strip()
        val_str = val_str.strip()

        value_free_failure: tuple[str, str] | None = None
        part = "key"
        try:
            coerced_key = coerce_value(field_name, key_str, key_type, env_var_name, field_info)
            part = "value"
            coerced_val = coerce_value(field_name, val_str, value_type, env_var_name, field_info)

            # Skip None keys (empty keys for non-str types) - this would be invalid
            if coerced_key is None and key_type is not str and not is_optional_type(key_type):
                continue  # Skip this pair

            # For values, we allow None if value_type is Optional
            result[coerced_key] = coerced_val
        except TypeCoercionError as e:
            if _is_value_free_coercion_error(e):
                # Keep only a payload-free entry locator (never raw key/value
                # text) and raise via _raise_without_context below.
                value_free_failure = (part, e.error_msg)
            else:
                reported_pair = SENSITIVE_MASK if sensitive else pair
                raise TypeCoercionError(
                    field_name=field_name,
                    value=_REDACTED_VALUE if sensitive else value,
                    error_msg=f"Failed to coerce dict pair '{reported_pair}': {e.error_msg}",
                    field_type=dict,
                    env_var_name=env_var_name,
                ) from e

        if value_free_failure is not None:
            failed_part, child_error_msg = value_free_failure
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=None,
                    error_msg=(
                        f"Failed to coerce dict {failed_part} at entry {entry_index}: "
                        f"{child_error_msg}"
                    ),
                    field_type=dict,
                    env_var_name=env_var_name,
                )
            )

    return result
