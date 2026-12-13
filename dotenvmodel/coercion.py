"""Type coercion logic for environment variable strings."""

import inspect
import logging
import re
import types
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path, PurePath
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    NoReturn,
    Union,
    cast,
    get_args,
    get_origin,
)
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._casefold import canonical_spelling, plain_str_members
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
from dotenvmodel.fields import smart_deepcopy
from dotenvmodel.types import (
    _NOT_JSON,
    BaseDsn,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    _json_inner_type,
    coerce_date,
    coerce_datetime,
    coerce_decimal,
    coerce_json,
    coerce_timedelta,
    coerce_uuid,
    contains_sensitive_type,
    is_field_sensitive,
    is_sensitive_type,
    is_sensitive_value,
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
    (bool, int, float, Decimal, UUID, datetime, date, timedelta, Path)
)


def _coercion_error_value(value: Any, field_type: TypeForm[Any]) -> Any:
    """Mask ``value`` when ``field_type`` carries sensitive data."""
    if value is not None and contains_sensitive_type(field_type):
        return _REDACTED_VALUE
    return value


def _is_value_free_coercion_error(error: TypeCoercionError) -> bool:
    """Whether *error* deliberately detached its input and exception chain."""
    return (
        error.value is None or error.value == SENSITIVE_MASK or is_sensitive_value(error.value)
    ) and _has_empty_exception_chain(error)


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


def is_date_type(field_type: TypeForm[Any]) -> bool:
    """Check whether a field type is exactly ``datetime.date``.

    ``datetime`` is a ``date`` subclass, so the check is by exact type: a
    ``datetime`` field must keep its own coercion and must not be treated as a
    calendar date. Optional forms are unwrapped and aliases expanded first; a
    type whose aliases cannot be resolved is reported as not a date.

    Args:
        field_type: The field's type annotation

    Returns:
        True for a ``date`` field type (and never for ``datetime``)
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    return unwrap_optional(resolved) is date


def is_non_finite_capable_type(field_type: TypeForm[Any]) -> bool:
    """Check whether a field type can hold a non-finite numeric value.

    Only ``float`` and ``Decimal`` values can be ``NaN`` or a signed infinity;
    ``int``, ``bool``, and every non-numeric type cannot. The finiteness policy
    therefore applies to exactly these annotations, including the ``Optional``
    forms and unions whose every non-``None`` member is one of them. Aliases are
    expanded first; a type whose aliases cannot be resolved is reported as not
    finiteness-capable so class definition and describe never crash on it.

    Args:
        field_type: The field's type annotation

    Returns:
        True for a ``float``/``Decimal`` field type or an optional form of one
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    origin = get_origin(resolved)
    if origin is types.UnionType or origin is Union:
        members = [member for member in get_args(resolved) if member is not type(None)]
    else:
        members = [resolved]
    return bool(members) and all(member in (float, Decimal) for member in members)


def is_literal_or_enum_type(field_type: TypeForm[Any]) -> bool:
    """Check whether a field type is a ``Literal[...]`` or an ``Enum`` subclass.

    Both match the external string against their declared members, so a value
    they cannot match is reported as a coercion error instead of normalizing
    onto the blank-value path. Optional forms are unwrapped, and aliases are
    expanded first; a type whose aliases cannot be resolved is reported as neither.

    Args:
        field_type: The field's type annotation

    Returns:
        True for a ``Literal[...]`` or an ``Enum`` field type
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    resolved = unwrap_optional(resolved)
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


def _masked_report_value(value: Any, field_type: TypeForm[Any]) -> Any:
    """Return a value whose ``repr`` masks the secret, for use in errors.

    A self-masking ``SecretStr``/``BaseDsn`` is returned as-is. A declared
    sensitive scalar type that has not been wrapped yet gets a ``SecretStr``
    mask so redaction matches the field's declared type. Any other sensitive
    field — an opt-in plain type, or a collection whose elements are
    ``SecretStr``/DSN values — reports the shared plain mask instead, never
    claiming a ``SecretStr`` type the field does not have.
    """
    if is_sensitive_value(value):
        return value
    if not is_sensitive_type(field_type):
        return SENSITIVE_MASK
    return SecretStr(SENSITIVE_MASK)


def _is_sensitive_field(field_info: "FieldInfo", field_type: TypeForm[Any]) -> bool:
    """True when a field's value must be masked on error/display paths.

    Delegates to the canonical ``dotenvmodel.types.is_field_sensitive``
    predicate so every masking site makes the same decision.
    """
    return is_field_sensitive(sensitive=field_info.sensitive, field_type=field_type)


def _is_empty_tuple_annotation(field_type: Any) -> bool:
    """True only for explicit ``tuple[()]`` / ``typing.Tuple[()]``, never bare ``Tuple``.

    On Python 3.12+, both unparameterized ``typing.Tuple`` and ``tuple[()]``
    report ``get_origin(...) is tuple`` and ``get_args(...) == ()``, but only
    the parameterized empty-tuple form defines an explicit ``__args__ == ()``.
    """
    return get_origin(field_type) is tuple and getattr(field_type, "__args__", None) == ()


def _declared_type_name(field_type: TypeForm[Any]) -> str:
    """Render a declared type for a diagnostic, keeping its parameters.

    ``str()`` keeps parameterized names (``list[str]``) readable in the
    message; ``GenericAlias.__name__`` degrades them to the bare origin
    (``list``).
    """
    origin = get_origin(field_type)
    return (
        str(field_type) if origin is not None else getattr(field_type, "__name__", str(field_type))
    )


def contains_path_type(field_type: TypeForm[Any]) -> bool:
    """True when a declared type holds a ``Path`` at any supported nesting depth.

    The single predicate shared by declaration validation, default
    finalization, and documentation rendering, so those consumers agree on
    which annotations a path option can reach. Alias arguments are expanded
    first. Accepts an exact ``Path``, a single-member ``Optional[...]`` around
    one, the sequence and mapping containers whose typed values it finalizes
    (``list``/``set``/``frozenset``/variadic and fixed ``tuple``/``dict``),
    and any nesting of those. It deliberately rejects everything a path
    option cannot reach: bare containers, ``tuple[()]``, ``Any``, unions with
    more than one non-``None`` member, ``Json[...]``, ``Literal``, ``Enum``,
    ``Path`` subclasses, abstract ``collections.abc`` origins, nested
    ``DotEnvConfig`` sections, and an alias it cannot expand (the load owns
    that failure).

    Args:
        field_type: The field's declared type annotation

    Returns:
        True when a ``Path`` sits at a position the loader finalizes
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    return _contains_path_resolved(resolved)


def _contains_path_resolved(node: Any) -> bool:
    """``contains_path_type`` for an annotation whose aliases are already expanded."""
    if node is Path:
        return True
    origin = get_origin(node)
    if origin is Union or origin is types.UnionType:
        members = [arg for arg in get_args(node) if arg is not type(None)]
        return len(members) == 1 and _contains_path_resolved(members[0])
    if origin in (list, set, frozenset):
        args = get_args(node)
        return len(args) == 1 and _contains_path_resolved(args[0])
    if origin is tuple:
        args = get_args(node)
        if _is_empty_tuple_annotation(node) or not args:
            return False
        if args[-1] is Ellipsis:
            return len(args) == 2 and _contains_path_resolved(args[0])
        return any(_contains_path_resolved(arg) for arg in args)
    if origin is dict:
        args = get_args(node)
        return len(args) == 2 and any(_contains_path_resolved(arg) for arg in args)
    return False


def _enforce_path_condition(
    field_name: str,
    path: Path,
    condition: Callable[[Path], bool],
    field_type: TypeForm[Any],
    env_var_name: str,
    *,
    sensitive: bool,
    failed_msg: str,
    unverified_msg: str,
) -> None:
    """Require one filesystem condition of a ``Path`` value, masking sensitive failures.

    A non-sensitive filesystem error propagates unchanged so the caller sees
    the real cause (``PermissionError`` in particular). A sensitive field has
    no safe way to report it: the path itself may be the secret, so it raises
    a masked, chain-detached `TypeCoercionError` instead.

    Args:
        field_name: Name of the field (for the diagnostic)
        path: The value being checked
        condition: The stdlib ``Path`` predicate to require (``exists``,
            ``is_file``, or ``is_dir``)
        field_type: The field's declared type, for the error
        env_var_name: Environment variable name for error messages
        sensitive: Whether the path must never appear in a diagnostic
        failed_msg: The unmet-condition diagnostic, extended with the path
            for a non-sensitive field
        unverified_msg: The diagnostic for a condition that could not be
            evaluated on a sensitive field

    Raises:
        TypeCoercionError: If the condition is not met, or could not be
            evaluated on a sensitive field.
    """
    try:
        satisfied = condition(path)
    except (OSError, RuntimeError):
        if not sensitive:
            raise
        _raise_without_context(
            TypeCoercionError(
                field_name=field_name,
                value=SENSITIVE_MASK,
                error_msg=(f"{unverified_msg}; value was redacted because the field is sensitive"),
                field_type=field_type,
                env_var_name=env_var_name,
            )
        )
    if satisfied:
        return
    error = TypeCoercionError(
        field_name=field_name,
        value=SENSITIVE_MASK if sensitive else path,
        error_msg=failed_msg if sensitive else f"{failed_msg}: {path}",
        field_type=field_type,
        env_var_name=env_var_name,
    )
    if sensitive:
        _raise_without_context(error)
    raise error


def _best_effort_path_step(
    field_name: str,
    path: Path,
    step: Callable[[Path], Path],
    *,
    sensitive: bool,
) -> Path:
    """Apply one filesystem path operation, keeping the path when it refuses.

    Expanding and resolving a path is best-effort: a value the filesystem
    cannot interpret still loads, so one unreadable path never fails a load.
    Each step keeps whatever the previous one accepted, so a refused step
    leaves the path as it stood rather than undoing work already done, and a
    sensitive field logs neither the path nor the exception text.

    Args:
        field_name: Name of the field (for the diagnostic)
        path: The path to operate on
        step: The ``Path`` operation to apply (``expanduser`` or ``resolve``)
        sensitive: Whether the path must never appear in the log

    Returns:
        The step's result, or *path* unchanged when the step raised.
    """
    try:
        return step(path)
    except (OSError, RuntimeError) as exc:
        logger.warning(
            "Failed to resolve path for field '%s' (value=%s): %s. Keeping the path as it stands.",
            field_name,
            SENSITIVE_MASK if sensitive else path,
            type(exc).__name__ if sensitive else exc,
        )
        return path


def _rebase_relative_path[PathFlavour: PurePath](
    field_name: str,
    path: PathFlavour,
    field_type: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
    *,
    base_dir: PathFlavour | None,
    sensitive: bool,
) -> PathFlavour:
    """Anchor an already-expanded relative path to the load's ``env_dir``.

    Pure lexical arithmetic on any ``PurePath`` flavour, so the caller's path
    type survives: a concrete ``Path`` under `_finalize_path()`, and
    ``PurePosixPath`` / ``PureWindowsPath`` where tests pin the cross-platform
    rules. The path is left alone when the field keeps the default
    ``resolve_relative_to="cwd"``, when it is already absolute, and when no
    base directory is available (a `load_from_dict()` load, which keeps the
    working-directory fallback).

    A drive-relative (``C:foo``) or root-relative (``\\foo``) Windows path has
    no meaning relative to a base directory, and joining it would silently
    select a different location on another platform, so it is rejected rather
    than guessed at.

    Args:
        field_name: Name of the field (for the diagnostic)
        path: The already-expanded path to rebase
        field_type: The field's declared type, for the error
        field_info: Field metadata carrying ``resolve_relative_to``
        env_var_name: Environment variable name for error messages
        base_dir: The load's resolved ``env_dir``, in the same path flavour,
            or None when the load has no ``env_dir`` context
        sensitive: Whether the path must never appear in a diagnostic

    Returns:
        The rebased path, or *path* unchanged when no rebasing applies.

    Raises:
        TypeCoercionError: If the path is drive-relative or root-relative.
    """
    if field_info.resolve_relative_to != "env_dir" or path.is_absolute():
        return path
    if path.drive or path.root:
        rejection = TypeCoercionError(
            field_name=field_name,
            value=SENSITIVE_MASK if sensitive else path,
            error_msg=(
                "Value is drive-relative or root-relative, so it cannot be resolved "
                "against the configured env_dir"
                if sensitive
                else "Value is drive-relative or root-relative, so it cannot be "
                f"resolved against the configured env_dir: {path}"
            ),
            field_type=field_type,
            env_var_name=env_var_name,
        )
        if sensitive:
            _raise_without_context(rejection)
        raise rejection
    if base_dir is None:
        return path
    return base_dir / path


def _finalize_path(
    field_name: str,
    path: Path,
    field_type: TypeForm[Any],
    field_info: "FieldInfo | None",
    env_var_name: str,
    *,
    sensitive: bool | None = None,
    base_dir: Path | None,
) -> Path:
    """Apply a ``Path`` field's resolution, anchoring, and check options.

    Shared by string coercion, typed defaults, and typed override adoption so
    every surface treats a ``Path`` value identically. A sensitive field never
    renders its path in the resolution warning or an error message, and its
    failure reports the shared mask in place of the path. The anchoring and
    the existence and kind checks live here, so they run on every surface,
    including under ``validate=False``.

    Args:
        field_name: Name of the field (for the diagnostic)
        path: The path value to finalize
        field_type: The field's declared type, for the sensitivity decision
        field_info: Field metadata carrying the path options, or None
        env_var_name: Environment variable name for error messages
        sensitive: The owning field's effective sensitivity when the caller
            already decided it (a `Path` element of a sensitive collection),
            or None to derive it from *field_type*.
        base_dir: The load's resolved ``env_dir``, used by
            ``resolve_relative_to="env_dir"``; None keeps the working
            directory as the anchor.

    Returns:
        The resolved, anchored, and/or verified path

    Raises:
        TypeCoercionError: If a relative path is drive-relative or
            root-relative, if a required path is absent or of the wrong kind,
            or if a sensitive field's filesystem check fails. Non-sensitive
            filesystem errors propagate unchanged.
    """
    if sensitive is None:
        sensitive = field_info is not None and _is_sensitive_field(field_info, field_type)
    if field_info is None:
        return path
    if field_info.resolve_path:
        path = _best_effort_path_step(field_name, path, Path.expanduser, sensitive=sensitive)
        # Anchoring runs outside the best-effort handler: a rejected Windows
        # drive-relative or root-relative path is a real failure, never a
        # warning-and-continue.
        path = _rebase_relative_path(
            field_name,
            path,
            field_type,
            field_info,
            env_var_name,
            base_dir=base_dir,
            sensitive=sensitive,
        )
        path = _best_effort_path_step(field_name, path, Path.resolve, sensitive=sensitive)
    require_file = field_info.require_file
    require_dir = field_info.require_dir
    if field_info.require_exists or require_file or require_dir:
        # The kind flags imply existence, and checking it first reports "does
        # not exist" instead of the less specific "is not a file".
        _enforce_path_condition(
            field_name,
            path,
            Path.exists,
            field_type,
            env_var_name,
            sensitive=sensitive,
            failed_msg="Path does not exist",
            unverified_msg="Path existence could not be verified",
        )
    if require_file:
        _enforce_path_condition(
            field_name,
            path,
            Path.is_file,
            field_type,
            env_var_name,
            sensitive=sensitive,
            failed_msg="Path is not a file",
            unverified_msg="Path type could not be verified",
        )
    elif require_dir:
        _enforce_path_condition(
            field_name,
            path,
            Path.is_dir,
            field_type,
            env_var_name,
            sensitive=sensitive,
            failed_msg="Path is not a directory",
            unverified_msg="Path type could not be verified",
        )
    return path


def _override_type_error(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
    error_msg: str,
) -> NoReturn:
    """Raise a typed-override rejection for one field.

    A sensitive field reports the shared mask in place of the rejected value
    and raises with both exception-chain links detached, because the value
    itself may be the secret. A non-sensitive field reports the value the
    caller passed. Messages constructed by this module never embed the value,
    so the mask is the only place a secret could have leaked from.
    """
    sensitive = _is_sensitive_field(field_info, field_type)
    error = TypeCoercionError(
        field_name=field_name,
        value=_masked_report_value(value, field_type) if sensitive else value,
        error_msg=error_msg,
        field_type=field_type,
        env_var_name=env_var_name,
    )
    if sensitive:
        _raise_without_context(error)
    raise error


def _override_mismatch_message(value: Any, declared: TypeForm[Any]) -> str:
    """Explain a typed override the field's declared type cannot accept."""
    return (
        f"override value of type {type(value).__name__} does not match the field "
        f"declared {_declared_type_name(declared)}; pass the raw string to have it "
        "coerced, or a value of the declared type"
    )


def _adopt_container_element(
    field_name: str,
    item: Any,
    element_type: TypeForm[Any],
    locator: str,
    container: Any,
    declared: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
    *,
    sensitive: bool,
    base_dir: Path | None,
) -> Any:
    """Adopt one element of a collection override, locating any failure.

    The inner diagnostic names no value, so re-reporting its message with the
    element's position keeps that guarantee while telling the caller exactly
    which element was rejected. The owning field's sensitivity is threaded in,
    so a ``Path`` element of a sensitive collection never reports its path.
    """
    try:
        return _adopt_override_value(
            field_name,
            item,
            element_type,
            field_info,
            env_var_name,
            sensitive=sensitive,
            base_dir=base_dir,
        )
    except TypeCoercionError as exc:
        _override_type_error(
            field_name,
            container,
            declared,
            field_info,
            env_var_name,
            f"Failed to adopt {locator}: {exc.error_msg}",
        )


def _adopt_override_value(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
    *,
    sensitive: bool | None = None,
    base_dir: Path | None,
) -> Any:
    """Adopt an already-typed override value for one field.

    This is the strict counterpart of `coerce_value()`: the caller built the
    value, so it must already match the declared type rather than be parsed
    or unwrapped. A ``SecretStr``/``BaseDsn`` stays wrapped, a ``bool`` never
    satisfies a numeric field, ``None`` is only valid for an ``Optional``
    field, and ``Path`` values run the shared `_finalize_path()` options.
    Parameterized collections are adopted element by element into fresh
    containers, so ``list[SecretStr]`` rejects unwrapped plaintext and the
    config never shares mutable state with the caller.

    Exact ``str`` values reach this function only as collection elements or
    mapping keys, where they must match the declared element type (a ``str``
    element is valid for ``list[str]``, never for ``list[SecretStr]``). A
    top-level override value is routed by `_process_override()` first: an exact
    ``str`` takes the raw-string pipeline in `_process_field()` instead.

    Args:
        field_name: Name of the field being overridden (for error messages)
        value: The caller's typed value
        field_type: The field's declared type annotation
        field_info: Field metadata, with the section's policies already resolved
        env_var_name: Environment variable name for error messages
        sensitive: The owning field's effective sensitivity when the caller
            already decided it (while adopting a collection element), or None
            to derive it from *field_type*.
        base_dir: The load's resolved ``env_dir``, threaded to
            `_finalize_path()` for a ``resolve_relative_to="env_dir"`` field;
            None keeps the working directory as the anchor.

    Returns:
        The value to store on the config, independent of the caller's containers.

    Raises:
        TypeCoercionError: If the value does not match the declared type.
    """
    # Override adoption reads the class's declared field map directly, so expand
    # aliases here just as `_process_field()` does before inspecting the type.
    try:
        field_type = resolve_type_aliases(field_type)
    except TypeAliasResolutionError as exc:
        _override_type_error(field_name, value, field_type, field_info, env_var_name, str(exc))
    declared = unwrap_optional(field_type)
    if sensitive is None:
        sensitive = _is_sensitive_field(field_info, field_type)
    if _is_unusable_json(declared):
        # Match `_process_field()`: an unusable declaration fails even when the
        # override needs no payload coercion (notably None for Optional[Json]).
        _override_type_error(
            field_name,
            value,
            declared,
            field_info,
            env_var_name,
            f"Unsupported type: {declared}",
        )

    if value is None:
        if is_optional_type(field_type):
            return None
        _override_type_error(
            field_name,
            value,
            field_type,
            field_info,
            env_var_name,
            "None is only a valid override for an Optional[...] field; declare the "
            "field Optional to clear it",
        )

    json_inner = _json_inner_type(declared)
    if json_inner is not _NOT_JSON:
        return _adopt_json_override(
            field_name, value, declared, json_inner, field_info, env_var_name
        )
    origin = get_origin(declared)
    if origin is Literal:
        return _adopt_literal_override(field_name, value, declared, field_info, env_var_name)
    # A bare `list`/`dict` annotation has no origin; the class itself names the
    # container its override must already be.
    container = origin if origin is not None else declared
    if container in (list, set, frozenset, tuple):
        return _adopt_sequence_override(
            field_name,
            value,
            declared,
            container,
            field_info,
            env_var_name,
            sensitive=sensitive,
            base_dir=base_dir,
        )
    if container is dict:
        return _adopt_mapping_override(
            field_name,
            value,
            declared,
            field_info,
            env_var_name,
            sensitive=sensitive,
            base_dir=base_dir,
        )
    return _adopt_declared_scalar(
        field_name,
        value,
        declared,
        field_type,
        field_info,
        env_var_name,
        sensitive=sensitive,
        base_dir=base_dir,
    )


def _adopt_json_override(
    field_name: str,
    value: Any,
    declared: TypeForm[Any],
    json_inner: Any,
    field_info: "FieldInfo",
    env_var_name: str,
) -> Any:
    """Adopt an already-parsed value for a ``Json[...]`` field.

    The declared payload shape decides which container is acceptable — a
    ``Json[dict]`` field requires a dict and a ``Json[list]`` field a list,
    matching the shape check a JSON string gets. Element types stay unchecked,
    as they do for a parsed payload, and the value is copied so the config
    never shares mutable state with the caller.
    """
    shape = (get_origin(json_inner) or json_inner) if json_inner is not None else None
    expected: str | None = None
    if shape is dict and not isinstance(value, dict):
        expected = "object (dict)"
    elif shape is list and not isinstance(value, list):
        expected = "array (list)"
    if expected is not None:
        _override_type_error(
            field_name,
            value,
            declared,
            field_info,
            env_var_name,
            f"Expected JSON {expected}, got {type(value).__name__}",
        )
    return smart_deepcopy(value)


def _adopt_literal_override(
    field_name: str,
    value: Any,
    declared: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
) -> Any:
    """Adopt a ``Literal`` member matched by its exact runtime type.

    Exact type keeps ``True`` distinct from ``1`` and an ``IntEnum`` member
    distinct from the plain ``int`` it compares equal to, so the choice is the
    one the declaration names. A sensitive ``Literal`` never renders its
    member values in the diagnostic.
    """
    allowed = get_args(declared)
    matches = [member for member in allowed if type(member) is type(value) and member == value]
    if len(matches) == 1:
        return matches[0]
    if _is_sensitive_field(field_info, declared):
        error_msg = "Value must be one of the allowed sensitive values"
    else:
        error_msg = f"Value must be one of: {', '.join(repr(member) for member in allowed)}"
    _override_type_error(field_name, value, declared, field_info, env_var_name, error_msg)


def _adopt_sequence_override(
    field_name: str,
    value: Any,
    declared: TypeForm[Any],
    container: type,
    field_info: "FieldInfo",
    env_var_name: str,
    *,
    sensitive: bool,
    base_dir: Path | None,
) -> Any:
    """Recursively adopt a sequence override into a fresh container.

    ``list[int]`` rejects a ``bool`` or a plain ``str`` element instead of
    coercing it, ``list[SecretStr]`` never accepts unwrapped plaintext, and a
    fixed-length ``tuple[int, str]`` adopts one declared type per position.
    Every element lands in a new container, so a caller mutating the input
    afterwards cannot change the config.
    """
    if not isinstance(value, container):
        _override_type_error(
            field_name,
            value,
            declared,
            field_info,
            env_var_name,
            _override_mismatch_message(value, declared),
        )
    args = get_args(declared)
    if container is tuple and (
        _is_empty_tuple_annotation(declared) or (bool(args) and args[-1] is not Ellipsis)
    ):
        if len(value) != len(args):
            _override_type_error(
                field_name,
                value,
                declared,
                field_info,
                env_var_name,
                f"a fixed-length tuple declared with {len(args)} element(s) received {len(value)}",
            )
        element_types = args
    elif not args:
        return smart_deepcopy(value)
    else:
        element_types = (args[0],) * len(value)
    adopted = [
        _adopt_container_element(
            field_name,
            item,
            element_type,
            f"{container.__name__} element at index {index}",
            value,
            declared,
            field_info,
            env_var_name,
            sensitive=sensitive,
            base_dir=base_dir,
        )
        for index, (item, element_type) in enumerate(zip(value, element_types, strict=True))
    ]
    if container is tuple:
        return tuple(adopted)
    return container(adopted)


def _adopt_mapping_override(
    field_name: str,
    value: Any,
    declared: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
    *,
    sensitive: bool,
    base_dir: Path | None,
) -> Any:
    """Recursively adopt a ``dict[K, V]`` override into a fresh dict.

    Keys and values are adopted against their declared types, so
    ``dict[str, int]`` rejects a ``"1"`` value rather than coercing it and
    ``dict[str, SecretStr]`` rejects unwrapped plaintext.
    """
    if not isinstance(value, dict):
        _override_type_error(
            field_name,
            value,
            declared,
            field_info,
            env_var_name,
            _override_mismatch_message(value, declared),
        )
    args = get_args(declared)
    if len(args) != 2:
        return smart_deepcopy(value)
    key_type, value_type = args
    adopted: dict[Any, Any] = {}
    for index, (key, item) in enumerate(value.items()):
        adopted_key = _adopt_container_element(
            field_name,
            key,
            key_type,
            f"dict key at entry {index}",
            value,
            declared,
            field_info,
            env_var_name,
            sensitive=sensitive,
            base_dir=base_dir,
        )
        adopted_value = _adopt_container_element(
            field_name,
            item,
            value_type,
            f"dict value at entry {index}",
            value,
            declared,
            field_info,
            env_var_name,
            sensitive=sensitive,
            base_dir=base_dir,
        )
        adopted[adopted_key] = adopted_value
    return adopted


def _adopt_declared_scalar(
    field_name: str,
    value: Any,
    declared: TypeForm[Any],
    field_type: TypeForm[Any],
    field_info: "FieldInfo",
    env_var_name: str,
    *,
    sensitive: bool,
    base_dir: Path | None,
) -> Any:
    """Adopt a non-container value that must already match its declared type.

    Numbers keep their exact runtime kind: a ``bool`` never satisfies an
    ``int``/``float``/``Decimal`` field (``True == 1`` would otherwise load
    silently), and an ``int`` widens to ``float``/``Decimal`` when that is the
    declared type. Nothing is parsed from a string here. ``Path`` values run
    the shared `_finalize_path()` so an override honours the same path options
    a loaded value does, with the owning field's sensitivity threaded through
    so a path element of a sensitive collection is never reported.
    """

    def reject(error_msg: str) -> NoReturn:
        _override_type_error(field_name, value, declared, field_info, env_var_name, error_msg)

    declared_name = _declared_type_name(declared)
    if type(value) is bool and declared in (int, float, Decimal):
        reject(
            f"a bool is not a valid override for the field declared {declared_name}; "
            f"pass {declared_name}(value) to convert it explicitly"
        )
    if declared is bool:
        if type(value) is bool:
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is int:
        if type(value) is int:
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is float:
        if type(value) is float:
            return value
        if type(value) is int:
            try:
                return float(value)
            except OverflowError:
                reject("integer override cannot be represented as float")
        reject(_override_mismatch_message(value, declared))
    if declared is Decimal:
        if type(value) is Decimal:
            return value
        if type(value) is int:
            return Decimal(value)
        reject(_override_mismatch_message(value, declared))
    if declared is Path:
        if isinstance(value, Path):
            return _finalize_path(
                field_name,
                value,
                field_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
            )
        reject(_override_mismatch_message(value, declared))
    if declared is str:
        if isinstance(value, str):
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is SecretStr:
        if isinstance(value, SecretStr):
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is UUID:
        if isinstance(value, UUID):
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is datetime:
        if isinstance(value, datetime):
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is date:
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        reject(_override_mismatch_message(value, declared))
    if declared is timedelta:
        if isinstance(value, timedelta):
            return value
        reject(_override_mismatch_message(value, declared))
    if inspect.isclass(declared):
        if issubclass(declared, Enum):
            if isinstance(value, declared):
                return value
            reject(_override_mismatch_message(value, declared))
        if issubclass(declared, BaseDsn):
            if isinstance(value, declared):
                return value
            reject(_override_mismatch_message(value, declared))
    reject(f"Unsupported type: {declared_name}")


def coerce_value(
    field_name: str,
    value: str | None,
    field_type: TypeForm[Any],
    env_var_name: str,
    field_info: "FieldInfo | None" = None,
    *,
    base_dir: Path | None = None,
    sensitive: bool = False,
) -> Any:
    """Coerce a string value from an environment variable to the target type.

    When to use:
        - Called automatically by `DotEnvConfig.load()` — rarely called directly
        - Call directly if you need to coerce a value outside of config loading

    Supported types:
        - Basic: `str`, `int`, `float`, `bool`, `Path`
        - Collections: `list[T]`, `set[T]`, `tuple[T, ...]`, `tuple[T1, T2, ...]`, `dict[K, V]`
        - Advanced: `UUID`, `Decimal`, `datetime`, `date`, `timedelta`
        - Special: `SecretStr`, `BaseDsn` subclasses (including `HttpUrl`,
          `PostgresDsn`, and `RedisDsn`), `Json[T]`
        - Optional: `T | None`, `Optional[T]`
        - Literal: `Literal["a", "b"]` plus non-string members matched by
          exact type (`Literal[1, 2]`, `Literal[True, False]`,
          `Literal[MyEnum.A]`, `Literal[b"x"]`). A field declared with
          `Field(case_sensitive=False)` also matches its plain-string members
          through `str.casefold()` and returns the declared spelling.
        - Aliases: `type Port = int` (and `typing_extensions.TypeAliasType`)
          behave exactly like the annotation they stand for, including inside
          collections, unions, and `Json[...]` payloads

    Args:
        field_name: Name of the field being coerced (for error messages)
        value: String value from environment variable (or None)
        field_type: Target type to coerce to
        env_var_name: Name of the environment variable (for error messages)
        field_info: Optional field metadata (used for separator, url_unquote,
            case-insensitive member matching, etc.)
        base_dir: The load's resolved ``env_dir``, used when the field declares
            ``resolve_relative_to="env_dir"``. None keeps the working
            directory as the anchor for relative paths, which is what
            `load_from_dict()` and a direct call with no load context do.
        sensitive: Whether an enclosing collection is sensitive. Recursive
            coercion sets this so a nested Path failure stays masked; the
            declared type and ``field_info`` can only tighten it.

    Returns:
        Coerced value of the target type. An empty value yields `""` for `str`,
        `False` for `bool`, `None` for Optional and other scalar types, and an
        empty collection for collection types (including `Json[list]` / `Json[dict]`,
        variadic `tuple[T, ...]`, and `tuple[()]`) — except fixed-length tuples
        (`tuple[T1, T2, ...]`), which enforce their exact element count and
        reject `""` with `TypeCoercionError`. Enum rejects an empty value that
        matches no member (a declared `""` member still matches); Literal
        accepts one only when `""` is an allowed member.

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
    sensitive = sensitive or is_field_sensitive(
        sensitive=bool(field_info and field_info.sensitive), field_type=field_type
    )
    origin = get_origin(field_type)

    # Handle Literal types first
    if origin is Literal:
        return _coerce_literal(
            field_name,
            value,
            field_type,
            env_var_name,
            case_sensitive=field_info is None or field_info.case_sensitive,
        )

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
        return coerce_value(
            field_name,
            value,
            actual_type,
            env_var_name,
            field_info,
            base_dir=base_dir,
            sensitive=sensitive,
        )

    # Handle other generic types (list, dict, set, tuple)
    if origin is not None and origin not in (Literal,):
        # This is a generic type like list[str], dict[str, str], etc.
        separator = field_info.separator if field_info else ","
        return _coerce_generic(
            field_name,
            value,
            field_type,
            origin,
            env_var_name,
            separator,
            field_info,
            base_dir=base_dir,
            sensitive=sensitive,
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
            return _finalize_path(
                field_name,
                Path(value),
                field_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
            )

        case type() if field_type is UUID:
            return coerce_uuid(value, field_name, env_var_name)

        case type() if field_type is Decimal:
            return coerce_decimal(value, field_name, env_var_name)

        case type() if field_type is datetime:
            return coerce_datetime(value, field_name, env_var_name)

        case type() if field_type is date:
            return coerce_date(value, field_name, env_var_name)

        case type() if field_type is timedelta:
            return coerce_timedelta(value, field_name, env_var_name)

        case type() if field_type is SecretStr:
            # Apply URL unquoting if requested (default: True)
            if field_info and field_info.url_unquote:
                from urllib.parse import unquote

                value = unquote(value)
            return SecretStr(value)

        case type() if issubclass(field_type, BaseDsn):
            # A DSN is a connection string, so it may carry a password in the
            # userinfo or even in the port position. A construction failure is
            # reported with the value masked and raised outside the `except`
            # block, so neither the raw value nor the original exception is
            # attached to the caller's error. `BaseDsn` rejects with
            # `ValueError`, but a subclass hook is arbitrary code, so a
            # `TypeError` from it is a rejection too: its prose must not carry
            # the value out through a traceback.
            error_msg = f"Invalid {field_type.__name__} value"
            try:
                return field_type(value)
            except (TypeError, ValueError) as e:
                if field_type in _BUILTIN_DSN_TYPES and isinstance(e, ValueError):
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
            return coerce_json(value, field_name, env_var_name, json_inner)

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


def _match_literal_members(
    allowed_values: tuple[Any, ...], value: str, *, case_sensitive: bool = True
) -> list[Any]:
    """Return every distinct declared ``Literal`` member ``value`` matches.

    An exact plain ``str`` member wins outright, so ``Literal[1, "1"]`` with
    ``"1"`` matches only ``"1"``. With *case_sensitive* False, a plain-string
    member then matches through ``str.casefold()`` and is returned as its
    canonical declared spelling; declaration-time collision rejection
    guarantees at most one such member. Only after both plain-string passes do
    the non-string members match by their own exact type (see
    :func:`_match_non_string_literal_members`).

    Args:
        allowed_values: The ``Literal`` arguments, in declaration order
        value: The raw external string
        case_sensitive: Whether plain-string members must be spelled exactly

    Returns:
        The matching members, in declaration order
    """
    for member in allowed_values:
        if type(member) is str and member == value:
            return [member]
    if not case_sensitive:
        folded_match = canonical_spelling(plain_str_members(allowed_values), value)
        if folded_match is not None:
            return [folded_match]
    return _match_non_string_literal_members(allowed_values, value)


def _coerce_literal(
    field_name: str,
    value: str | None,
    field_type: TypeForm[Any],
    env_var_name: str,
    *,
    case_sensitive: bool = True,
) -> Any:
    """Coerce a value to a ``Literal`` type.

    An exact plain ``str`` member wins first, so ``Literal[1, "1"]`` with
    ``"1"`` returns ``"1"``. When *case_sensitive* is False, a plain-string
    member then matches through ``str.casefold()`` and the canonical declared
    spelling is returned (mixed forms such as ``Literal[1, "auto"]`` keep
    their non-string members matched exactly). Non-string members are matched
    by their own exact type (see :func:`_match_literal_members`); more than one
    distinct match is ambiguous and fails closed rather than picking by
    declaration order. ``Literal[None]`` has no external spelling, so a blank
    value never becomes ``None`` here.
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
    matches = _match_literal_members(allowed_values, value, case_sensitive=case_sensitive)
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
    *,
    base_dir: Path | None = None,
    sensitive: bool = False,
) -> Any:
    """Coerce a value to a generic type (list, dict, set, tuple)."""
    sensitive = sensitive or is_field_sensitive(
        sensitive=bool(field_info and field_info.sensitive), field_type=field_type
    )
    args = get_args(field_type)

    if origin is tuple:
        return _coerce_tuple(
            field_name,
            "" if value is None else value,
            args,
            env_var_name,
            separator,
            field_info,
            field_type=field_type,
            base_dir=base_dir,
            sensitive=sensitive,
        )

    if value is None or value == "":
        # Return empty collection for generic types
        if origin is list:
            return []
        if origin is set:
            return set()
        if origin is dict:
            return {}
        return None

    if origin is list:
        return _coerce_list(
            field_name,
            value,
            args,
            env_var_name,
            separator,
            field_info,
            base_dir=base_dir,
            sensitive=sensitive,
        )

    if origin is set:
        return _coerce_set(
            field_name,
            value,
            args,
            env_var_name,
            separator,
            field_info,
            base_dir=base_dir,
            sensitive=sensitive,
        )

    if origin is dict:
        return _coerce_dict(
            field_name,
            value,
            args,
            env_var_name,
            separator,
            field_info,
            base_dir=base_dir,
            sensitive=sensitive,
        )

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
    base_dir: Path | None = None,
    sensitive: bool = False,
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
    sensitive = (
        sensitive
        or bool(field_info and field_info.sensitive)
        or contains_sensitive_type(element_type)
    )
    result = []
    for index, item in enumerate(items):
        value_free_failure: tuple[Any, str] | None = None
        try:
            coerced = coerce_value(
                field_name,
                item,
                element_type,
                env_var_name,
                field_info,
                base_dir=base_dir,
                sensitive=sensitive,
            )
            # Skip None values for non-optional types (empty items in non-str lists)
            # For list[str], empty items are preserved as ""
            # For list[int], empty items are skipped entirely
            if coerced is None and element_type is not str and not is_optional_type(element_type):
                continue
            result.append(coerced)
        except TypeCoercionError as e:
            if _is_value_free_coercion_error(e):
                # The child owns no plaintext input. Keep its safe report value
                # and a payload-free index locator, detached from every chain.
                value_free_failure = (e.value, e.error_msg)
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
        if value_free_failure is not None:
            report_value, error_msg = value_free_failure
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=report_value,
                    error_msg=(
                        f"Failed to coerce {container_type.__name__} element at index "
                        f"{index}: {error_msg}"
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
    *,
    base_dir: Path | None = None,
    sensitive: bool = False,
) -> set[Any]:
    """Coerce a separated string to a set."""
    list_result = _coerce_list(
        field_name,
        value,
        args,
        env_var_name,
        separator,
        field_info,
        container_type=set,
        base_dir=base_dir,
        sensitive=sensitive,
    )
    return set(list_result)


def _coerce_tuple(
    field_name: str,
    value: str,
    args: tuple[Any, ...],
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
    *,
    field_type: TypeForm[Any] | None = None,
    base_dir: Path | None = None,
    sensitive: bool = False,
) -> tuple[Any, ...]:
    """Coerce a separated string to a variadic, arbitrary, or fixed-length tuple.

    - ``tuple[T, ...]`` (``args == (T, Ellipsis)``): homogeneous variadic tuple,
      matching `_coerce_list()` semantics.
    - Unparameterized ``typing.Tuple`` (no explicit ``__args__``): arbitrary
      tuple of strings, matching `_coerce_list()` with no element type.
    - ``tuple[()]`` / ``typing.Tuple[()]``: fixed empty tuple — accepts only
      ``""``.
    - ``tuple[T1, T2, ...]``: fixed-length positional tuple — enforces exact
      element count and coerces each element against its positional type.
    """
    if (len(args) == 2 and args[1] is Ellipsis) or (
        not args and not _is_empty_tuple_annotation(field_type)
    ):
        list_result = _coerce_list(
            field_name,
            value,
            (args[0],) if args else (),
            env_var_name,
            separator,
            field_info,
            container_type=tuple,
            base_dir=base_dir,
            sensitive=sensitive,
        )
        return tuple(list_result)

    items = [item.strip() for item in value.split(separator)] if value else []
    effective_type: TypeForm[Any] = (
        field_type
        if field_type is not None
        else cast("TypeForm[Any]", types.GenericAlias(tuple, args) if args else tuple)
    )
    sensitive = sensitive or is_field_sensitive(
        sensitive=bool(field_info and field_info.sensitive),
        field_type=effective_type,
    )

    if len(items) != len(args):
        mismatch = TypeCoercionError(
            field_name=field_name,
            value=_REDACTED_VALUE if sensitive else value,
            error_msg=(
                f"a fixed-length tuple declared with {len(args)} element(s) received {len(items)}"
            ),
            field_type=tuple,
            env_var_name=env_var_name,
        )
        if sensitive:
            _raise_without_context(mismatch)
        raise mismatch

    result: list[Any] = []
    for index, (item, element_type) in enumerate(zip(items, args, strict=True)):
        elem_sensitive = contains_sensitive_type(element_type)
        value_free_failure: tuple[Any, str] | None = None
        redacted_element_failure = False
        coerced: Any = None
        try:
            coerced = coerce_value(
                field_name,
                item,
                element_type,
                env_var_name,
                field_info,
                base_dir=base_dir,
                sensitive=sensitive,
            )
        except TypeCoercionError as e:
            if _is_value_free_coercion_error(e):
                value_free_failure = (e.value, e.error_msg)
            elif sensitive and not elem_sensitive:
                # A non-sensitive position's error message or __cause__ could
                # quote a secret misplaced into this slot (e.g. "hunter2,5" for
                # tuple[int, SecretStr]). Redact and detach the chain.
                redacted_element_failure = True
            else:
                reported_item = SENSITIVE_MASK if sensitive else item
                raise TypeCoercionError(
                    field_name=field_name,
                    value=_REDACTED_VALUE if sensitive else value,
                    error_msg=(
                        f"Failed to coerce tuple element at index {index} "
                        f"'{reported_item}': {e.error_msg}"
                    ),
                    field_type=tuple,
                    env_var_name=env_var_name,
                ) from e

        if value_free_failure is not None:
            report_value, error_msg = value_free_failure
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=report_value,
                    error_msg=(f"Failed to coerce tuple element at index {index}: {error_msg}"),
                    field_type=tuple,
                    env_var_name=env_var_name,
                )
            )
        if redacted_element_failure:
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=_REDACTED_VALUE,
                    error_msg=(
                        f"Failed to coerce tuple element at index {index}: "
                        "value was redacted because the field is sensitive"
                    ),
                    field_type=tuple,
                    env_var_name=env_var_name,
                )
            )
        if coerced is None and element_type is not str and not is_optional_type(element_type):
            blank_error = TypeCoercionError(
                field_name=field_name,
                value=_REDACTED_VALUE if sensitive else value,
                error_msg=(
                    f"Failed to coerce tuple element at index {index}: "
                    f"empty value is not valid for {_declared_type_name(element_type)}"
                ),
                field_type=tuple,
                env_var_name=env_var_name,
            )
            if sensitive:
                _raise_without_context(blank_error)
            raise blank_error

        result.append(coerced)

    return tuple(result)


def _coerce_dict(
    field_name: str,
    value: str,
    args: tuple[type, ...],
    env_var_name: str,
    separator: str = ",",
    field_info: "FieldInfo | None" = None,
    *,
    base_dir: Path | None = None,
    sensitive: bool = False,
) -> dict[Any, Any]:
    """Coerce a separated string of key=value pairs to a dict."""
    if not value:
        return {}

    result = {}
    pairs = [pair.strip() for pair in value.split(separator)]

    key_type = args[0] if len(args) >= 1 else str
    value_type = args[1] if len(args) >= 2 else str
    sensitive = (
        sensitive
        or contains_sensitive_type(key_type)
        or contains_sensitive_type(value_type)
        or bool(field_info and field_info.sensitive)
    )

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

        value_free_failure: tuple[str, Any, str] | None = None
        redacted_pair_failure = False
        part = "key"
        try:
            coerced_key = coerce_value(
                field_name,
                key_str,
                key_type,
                env_var_name,
                field_info,
                base_dir=base_dir,
                sensitive=sensitive,
            )
            part = "value"
            coerced_val = coerce_value(
                field_name,
                val_str,
                value_type,
                env_var_name,
                field_info,
                base_dir=base_dir,
                sensitive=sensitive,
            )

            # Skip None keys (empty keys for non-str types) - this would be invalid
            if coerced_key is None and key_type is not str and not is_optional_type(key_type):
                continue  # Skip this pair

            # For values, we allow None if value_type is Optional
            result[coerced_key] = coerced_val
        except TypeCoercionError as e:
            if _is_value_free_coercion_error(e):
                # Keep the child's safe report value and a payload-free entry
                # locator (never raw key/value text), detached from every chain.
                value_free_failure = (part, e.value, e.error_msg)
            elif sensitive:
                # A non-sensitive Path position can fail beside a SecretStr.
                # Its message and cause may name the path, so keep only the
                # entry locator, exactly as fixed-tuple coercion does.
                redacted_pair_failure = True
            else:
                raise TypeCoercionError(
                    field_name=field_name,
                    value=value,
                    error_msg=f"Failed to coerce dict pair '{pair}': {e.error_msg}",
                    field_type=dict,
                    env_var_name=env_var_name,
                ) from e

        if value_free_failure is not None:
            failed_part, report_value, child_error_msg = value_free_failure
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=report_value,
                    error_msg=(
                        f"Failed to coerce dict {failed_part} at entry {entry_index}: "
                        f"{child_error_msg}"
                    ),
                    field_type=dict,
                    env_var_name=env_var_name,
                )
            )
        if redacted_pair_failure:
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=_REDACTED_VALUE,
                    error_msg=(
                        f"Failed to coerce dict {part} at entry {entry_index}: "
                        "value was redacted because the field is sensitive"
                    ),
                    field_type=dict,
                    env_var_name=env_var_name,
                )
            )

    return result
