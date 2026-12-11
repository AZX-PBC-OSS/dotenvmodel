"""Type and value formatting utilities for describe output."""

from __future__ import annotations

import collections.abc
import inspect
import io
import json
import logging
import re
import types
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin
from uuid import UUID

from dotenv import dotenv_values
from typing_extensions import TypeForm

from dotenvmodel._constants import LOGGER_NAME
from dotenvmodel._redaction import redact_url_password
from dotenvmodel._schema import is_nested_config_type, leaf_fields
from dotenvmodel._typing import (
    _is_runtime_json,
    is_optional_type,
    resolve_type_aliases,
    unwrap_type_alias,
)
from dotenvmodel.coercion import (
    _match_enum_member,
    _match_literal_members,
    is_string_like_type,
    matches_declared_member,
)
from dotenvmodel.exceptions import TypeAliasResolutionError
from dotenvmodel.fields import _MISSING, FieldInfo, _validator_name
from dotenvmodel.loading import _escape_interpolation, interpolate_value
from dotenvmodel.types import (
    _NOT_JSON,
    BaseDsn,
    SecretStr,
    _json_inner_type,
    contains_sensitive_type,
)

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig

logger = logging.getLogger(LOGGER_NAME)

# Maximum column widths to prevent unbounded table growth.
# Column 0 (ENV Variable) is intentionally uncapped so long or nested
# environment variable names stay copyable and never collide on a shared prefix.
MAX_WIDTHS = {
    1: 30,  # Type
    2: 8,  # Required
    3: 25,  # Default
    4: 40,  # Description
    5: 40,  # Constraints
}

# Truncation thresholds for different value types
TRUNCATE_THRESHOLD_SHORT = 20
TRUNCATE_THRESHOLD_MEDIUM = 25
TRUNCATE_THRESHOLD_LONG = 35

# Rendered for fields whose default_factory raised while being invoked for
# display; render_dotenv turns it into a commented placeholder line.
SET_PER_ENVIRONMENT = "<<set per environment>>"

# Type parsing hint mapping
TYPE_PARSING_HINTS = {
    "list": "comma-separated values",
    "set": "comma-separated unique values",
    "tuple": "comma-separated values",
    "dict": "comma-separated key=value pairs",
    "timedelta": "duration format (e.g., 5s, 1m, 1h, 1d, 1w, PT30M, P1D) or seconds as int",
    "UUID": "UUID string",
    "Decimal": "decimal number string",
    "Path": "file or directory path",
    "HttpUrl": "HTTP(S) URL (e.g., https://example.com)",
    "PostgresDsn": "PostgreSQL DSN (e.g., postgresql://user:pass@localhost:5432/db)",
    "RedisDsn": "Redis DSN (e.g., redis://localhost:6379/0)",
    "Json": "valid JSON string",
    "SecretStr": "sensitive string (won't be logged)",
    "datetime": "ISO 8601 datetime string",
}


@dataclass
class FieldDescription:
    """Structured representation of a field for describe output.

    Attributes:
        env_var: The environment variable name (with prefix applied)
        field_name: The Python field name, or dotted path for a nested leaf
        type_name: Human-readable type string (e.g., "list[str]")
        required: Whether the field is required
        default: Formatted default value string (e.g., "8000", "None", "-")
        description: Field description or "-" if none
        constraints: Formatted constraints string (e.g., "ge=1, le=65535")
        separator: Delimiter the field uses for collection values (default ",")
    """

    env_var: str
    field_name: str
    type_name: str
    required: bool
    default: str
    description: str
    constraints: str
    separator: str = ","


def _extract_enum_from_type(field_type: TypeForm[Any]) -> type[Enum] | None:
    """Extract enum type from a type annotation, including Union types."""
    resolved = resolve_type_aliases(field_type)
    if inspect.isclass(resolved) and issubclass(resolved, Enum):
        return resolved
    for member in _union_members(resolved):
        if inspect.isclass(member) and issubclass(member, Enum):
            return member
    return None


def format_type_name(
    field_type: TypeForm[Any],
    *,
    mask_sensitive_values: bool = False,
    mask_plain_values: bool = False,
) -> str:
    """Format a type annotation as a readable string.

    Type aliases are expanded first, so an aliased field is rendered as the
    type it stands for. *mask_sensitive_values* masks every enum member and
    ``Literal`` value. *mask_plain_values* masks only plain strings, leaving
    DSN values to their established password-redacted rendering. Both apply
    recursively while type names stay visible.

    Examples:
        int -> "int"
        list[str] -> "list[str]"
        str | None -> "str | None"
        LogLevel -> "LogLevel (debug, info, warning, error)"
    """
    return _format_type_name(
        field_type,
        expand_aliases=True,
        mask_sensitive_values=mask_sensitive_values,
        mask_plain_values=mask_plain_values,
    )


def _format_type_name(
    field_type: TypeForm[Any],
    *,
    expand_aliases: bool,
    mask_sensitive_values: bool = False,
    mask_plain_values: bool = False,
) -> str:
    if expand_aliases:
        field_type = resolve_type_aliases(field_type)
    if field_type is type(None):
        return "None"

    if field_type is Ellipsis:
        return "..."

    if inspect.isclass(field_type) and issubclass(field_type, Enum):
        values = [
            _format_enum_member_value(
                member.value,
                mask=mask_sensitive_values,
                mask_plain_strings=mask_plain_values,
            )
            for member in field_type
        ]
        return f"{field_type.__name__} ({', '.join(values)})"

    origin = get_origin(field_type)

    if origin is types.UnionType or origin is Union:
        args = get_args(field_type)
        formatted_args = [
            _format_type_name(
                arg,
                expand_aliases=expand_aliases,
                mask_sensitive_values=mask_sensitive_values,
                mask_plain_values=mask_plain_values,
            )
            for arg in args
        ]
        if type(None) in args:
            non_none = [a for a in formatted_args if a != "None"]
            if len(non_none) == 1:
                return f"{non_none[0]} | None"
        return " | ".join(formatted_args)

    if origin is collections.abc.Callable:
        args = get_args(field_type)
        if args and len(args) == 2:
            param_types, return_type = args
            if isinstance(param_types, (list, tuple)):
                params = ", ".join(
                    _format_type_name(
                        param,
                        expand_aliases=expand_aliases,
                        mask_sensitive_values=mask_sensitive_values,
                        mask_plain_values=mask_plain_values,
                    )
                    for param in param_types
                )
            else:
                params = "..."
            ret = _format_type_name(
                return_type,
                expand_aliases=expand_aliases,
                mask_sensitive_values=mask_sensitive_values,
                mask_plain_values=mask_plain_values,
            )
            return f"Callable[[{params}], {ret}]"
        return "Callable"

    if origin is Literal and (mask_sensitive_values or mask_plain_values):
        values = [
            (
                "<secret>"
                if mask_sensitive_values
                or (mask_plain_values and isinstance(value, str) and not isinstance(value, BaseDsn))
                else str(value)
            )
            for value in get_args(field_type)
        ]
        return f"Literal[{', '.join(values)}]"

    if origin is not None:
        args = get_args(field_type)
        origin_name = getattr(origin, "__name__", str(origin))
        if args:
            arg_names = ", ".join(
                _format_type_name(
                    arg,
                    expand_aliases=expand_aliases,
                    mask_sensitive_values=mask_sensitive_values,
                    mask_plain_values=mask_plain_values,
                )
                for arg in args
            )
            return f"{origin_name}[{arg_names}]"
        return origin_name

    if _is_runtime_json(field_type):
        raw_inner = getattr(field_type, "__inner_type__", None)
        if raw_inner is not None:
            # Shallow-unwrapping failures are declaration errors and propagate.
            # Only recursive payloads that resist full expansion fall back to
            # rendering the unexpanded annotation name so interpreter-specific
            # module qualification on TypeAliasType.__str__ never leaks out.
            unwrapped_inner = unwrap_type_alias(raw_inner)
            try:
                resolved_inner = resolve_type_aliases(unwrapped_inner)
            except TypeAliasResolutionError as exc:
                if not exc.is_cycle:
                    raise
                rendered_inner = _format_type_name(
                    raw_inner,
                    expand_aliases=False,
                    mask_sensitive_values=mask_sensitive_values,
                    mask_plain_values=mask_plain_values,
                )
                return f"Json[{rendered_inner}]"
            rendered_inner = _format_type_name(
                resolved_inner,
                expand_aliases=True,
                mask_sensitive_values=mask_sensitive_values,
                mask_plain_values=mask_plain_values,
            )
            return f"Json[{rendered_inner}]"

    name = getattr(field_type, "__name__", None)
    if name is not None:
        return str(name)

    return str(field_type)


def get_type_parsing_hint(field_type: TypeForm[Any], field_info: FieldInfo | None = None) -> str:
    """Get parsing hint for a type to help developers format values."""
    field_type = resolve_type_aliases(field_type)
    origin = get_origin(field_type)

    if field_info and field_info.separator != "," and origin in (list, set, tuple, dict):
        sep = field_info.separator
        joined_shape = "key=value pairs" if origin is dict else "values"
        return f"{sep}-separated {joined_shape} (use {sep} as delimiter)"

    if origin is not None:
        origin_name = getattr(origin, "__name__", str(origin))
        if origin_name in TYPE_PARSING_HINTS:
            hint = TYPE_PARSING_HINTS[origin_name]
            if origin_name in ("list", "set", "tuple"):
                args = get_args(field_type)
                if args:
                    element_type = args[0]
                    element_name = getattr(element_type, "__name__", str(element_type))
                    if element_name == "int":
                        return f"{hint} (e.g., 1,2,3,4)"
                    elif element_name == "str":
                        return f"{hint} (e.g., value1,value2,value3)"
            return hint

    simple_name = getattr(field_type, "__name__", None)
    if simple_name and simple_name in TYPE_PARSING_HINTS:
        return TYPE_PARSING_HINTS[simple_name]

    return ""


def generate_constraint_examples(
    field_type: TypeForm[Any], field_info: FieldInfo
) -> dict[str, list[str]]:
    """Generate valid and invalid examples for field constraints."""
    field_type = resolve_type_aliases(field_type)
    valid: list[str] = []
    invalid: list[str] = []

    type_name = getattr(field_type, "__name__", str(field_type))
    origin = get_origin(field_type)
    if origin:
        type_name = getattr(origin, "__name__", str(origin))

    if (
        field_info.ge is not None
        or field_info.le is not None
        or field_info.gt is not None
        or field_info.lt is not None
    ) and type_name in ("int", "float"):
        lower_raw = field_info.ge if field_info.ge is not None else field_info.gt
        upper_raw = field_info.le if field_info.le is not None else field_info.lt
        lower = Decimal(str(lower_raw)) if lower_raw is not None else None
        upper = Decimal(str(upper_raw)) if upper_raw is not None else None

        if lower is not None and upper is not None:
            mid = int((lower + upper) // 2) if type_name == "int" else (lower + upper) / 2
            valid.extend([str(lower_raw), str(mid), str(upper_raw)])
            invalid.append(f"{lower - 1} (too small)")
            invalid.append(f"{upper + 1} (too large)")
        elif lower is not None:
            valid.extend([str(lower_raw), str(lower + 10)])
            invalid.append(f"{lower - 1} (too small)")
        elif upper is not None:
            valid.extend([str(upper - 10), str(upper_raw)])
            invalid.append(f"{upper + 1} (too large)")

        invalid.append(f"abc (not a {type_name})")

    if field_info.min_length is not None or field_info.max_length is not None:
        min_len = field_info.min_length or 0
        max_len = field_info.max_length or 100

        if field_info.min_length and field_info.max_length:
            valid.append(f"{'x' * min_len} ({min_len} chars)")
            mid_len = (min_len + max_len) // 2
            valid.append(f"{'x' * mid_len} ({mid_len} chars)")
            valid.append(f"{'x' * max_len} ({max_len} chars)")
            if min_len > 0:
                invalid.append(f"{'x' * (min_len - 1)} (too short)")
            invalid.append(f"{'x' * (max_len + 1)} (too long)")
        elif field_info.min_length:
            valid.append(f"{'x' * min_len} (minimum length)")
            valid.append(f"{'x' * (min_len + 5)}")
            if min_len > 0:
                invalid.append(f"{'x' * (min_len - 1)} (too short)")
        elif field_info.max_length:
            valid.append(f"{'x' * (max_len // 2)}")
            valid.append(f"{'x' * max_len} (maximum length)")
            invalid.append(f"{'x' * (max_len + 1)} (too long)")

    if field_info.choices is not None:
        # The same masking contract format_constraints applies: an explicit
        # sensitive flag hides every choice, and a secret-bearing enum hides
        # its plain string members too.
        mask_plain_values = _mask_plain_enum_values(field_type)
        valid.extend(
            _format_choice_value(
                c,
                field_type,
                mask=field_info.sensitive,
                mask_plain_strings=mask_plain_values,
            )
            for c in field_info.choices[:3]
        )
        if len(field_info.choices) > 0:
            invalid.append("invalid_choice (not in allowed choices)")

    if field_info.min_items is not None or field_info.max_items is not None:
        min_items = field_info.min_items or 0
        max_items = field_info.max_items or 10

        if field_info.min_items and field_info.max_items:
            valid.append(f"{','.join(['item'] * min_items)} ({min_items} items)")
            valid.append(f"{','.join(['item'] * max_items)} ({max_items} items)")
            if min_items > 0:
                invalid.append(f"{','.join(['item'] * (min_items - 1))} (too few items)")
            invalid.append(f"{','.join(['item'] * (max_items + 1))} (too many items)")
        elif field_info.min_items:
            valid.append(f"{','.join(['item'] * min_items)} (minimum)")
            if min_items > 0:
                invalid.append(f"{','.join(['item'] * (min_items - 1))} (too few)")
        elif field_info.max_items:
            valid.append(f"{','.join(['item'] * max_items)} (maximum)")
            invalid.append(f"{','.join(['item'] * (max_items + 1))} (too many)")

    return {"valid": valid, "invalid": invalid}


def format_constraints(
    field_info: FieldInfo,
    truncate: bool = True,
    field_type: TypeForm[Any] | None = None,
    class_strip_strings: bool = False,
) -> str:
    """Format field constraints as a readable string."""
    if field_type is not None:
        field_type = resolve_type_aliases(field_type)
    constraints: list[str] = []

    enum_type = _extract_enum_from_type(field_type) if field_type is not None else None
    mask_plain_values = field_type is not None and _mask_plain_enum_values(field_type)
    if enum_type is not None:
        values = [
            _format_enum_member_value(
                member.value,
                mask=field_info.sensitive,
                mask_plain_strings=mask_plain_values,
            )
            for member in enum_type
        ]
        choices_str = ", ".join(values)
        if truncate and len(choices_str) > TRUNCATE_THRESHOLD_MEDIUM:
            choices_str = choices_str[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
        constraints.append(f"choices: {choices_str}")

    if field_info.ge is not None:
        constraints.append(f"ge={field_info.ge}")
    if field_info.le is not None:
        constraints.append(f"le={field_info.le}")
    if field_info.gt is not None:
        constraints.append(f"gt={field_info.gt}")
    if field_info.lt is not None:
        constraints.append(f"lt={field_info.lt}")

    if field_info.min_length is not None:
        constraints.append(f"min_length={field_info.min_length}")
    if field_info.max_length is not None:
        constraints.append(f"max_length={field_info.max_length}")
    if field_info.regex is not None:
        pattern = field_info.regex
        if truncate and len(pattern) > TRUNCATE_THRESHOLD_SHORT:
            pattern = pattern[: TRUNCATE_THRESHOLD_SHORT - 3] + "..."
        constraints.append(f"regex={pattern}")

    # String-only constraints: only render for string-like types (or when
    # field_type is unknown, i.e. direct calls without field_type — preserves
    # backward compatibility for unit tests that call format_constraints directly).
    is_string_like = field_type is None or is_string_like_type(field_type)

    if is_string_like:
        if field_info.starts_with is not None:
            constraints.append(f"starts_with={field_info.starts_with!r}")
        if field_info.ends_with is not None:
            constraints.append(f"ends_with={field_info.ends_with!r}")

    if field_info.choices is not None:
        choices_str = ", ".join(
            _format_choice_value(
                choice,
                field_type,
                mask=field_info.sensitive,
                mask_plain_strings=mask_plain_values,
            )
            for choice in field_info.choices
        )
        if truncate and len(choices_str) > TRUNCATE_THRESHOLD_MEDIUM:
            choices_str = choices_str[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
        constraints.append(f"choices=[{choices_str}]")

    if field_info.min_items is not None:
        constraints.append(f"min_items={field_info.min_items}")
    if field_info.max_items is not None:
        constraints.append(f"max_items={field_info.max_items}")

    if field_info.uuid_version is not None:
        constraints.append(f"uuid_version={field_info.uuid_version}")

    if field_info.separator != ",":
        constraints.append(f"separator={field_info.separator!r}")

    # Effective strip mode: field-level overrides class-level inheritance.
    # strip=None inherits class_strip_strings; strip=False explicitly disables.
    effective_strip = field_info.strip if field_info.strip is not None else class_strip_strings

    if is_string_like:
        if effective_strip is True:
            constraints.append("strip")
        elif isinstance(effective_strip, str):
            constraints.append(f"strip({effective_strip!r})")
        elif isinstance(effective_strip, re.Pattern):
            constraints.append(f"strip({effective_strip.pattern!r})")

    # Value-fidelity opt-outs change how the written text is read. Render
    # them only where loading applies them: nested configs resolve their own
    # fields, and URL decoding applies to SecretStr values and collections.
    if not field_info.interpolate or not field_info.url_unquote:
        is_nested_config = field_type is not None and is_nested_config_type(field_type)

        if not is_nested_config and not field_info.interpolate:
            constraints.append(f"interpolate={field_info.interpolate}")
        if not field_info.url_unquote and _url_unquote_applies_to(field_type):
            constraints.append(f"url_unquote={field_info.url_unquote}")

    if field_info.validator is not None:
        constraints.append(f"validator={_validator_name(field_info.validator)}")

    if field_info.sensitive:
        constraints.append("sensitive")

    return ", ".join(constraints) if constraints else "-"


def _union_members(field_type: TypeForm[Any] | types.UnionType) -> list[Any]:
    """Return the non-None members of an Optional/Union, else ``[field_type]``.

    Handles multi-member unions (``PostgresDsn | RedisDsn | None``) so a DSN or
    SecretStr anywhere in the union is still recognised for redaction. Aliases
    are expanded first, so an aliased union is inspected as the union it
    stands for.
    """
    field_type = resolve_type_aliases(field_type)
    origin = get_origin(field_type)
    if origin is types.UnionType or origin is Union:
        return [a for a in get_args(field_type) if a is not type(None)]
    return [field_type]


def _is_type_in_union(field_type: TypeForm[Any] | types.UnionType, target: type) -> bool:
    """True if any member of ``field_type`` is a subclass of ``target``."""
    return any(isinstance(m, type) and issubclass(m, target) for m in _union_members(field_type))


def _mask_plain_enum_values(field_type: TypeForm[Any]) -> bool:
    """Whether plain strings of a secret-bearing enum annotation need masking."""
    field_type = resolve_type_aliases(field_type)
    if inspect.isclass(field_type) and issubclass(field_type, Enum):
        return contains_sensitive_type(field_type)

    origin = get_origin(field_type)
    args = get_args(field_type)
    if origin is Annotated:
        return _mask_plain_enum_values(args[0])
    if origin is Literal:
        return any(isinstance(value, Enum) for value in args) and contains_sensitive_type(
            field_type
        )
    if origin is types.UnionType or origin is Union:
        return any(_mask_plain_enum_values(member) for member in args)
    return False


def _url_unquote_applies_to(field_type: TypeForm[Any] | types.UnionType | None) -> bool:
    """Whether coercion applies ``url_unquote`` to this type or its elements."""
    if field_type is None:
        # Direct format_constraints() callers historically omit the type.
        return True

    for member in _union_members(field_type):
        if member is SecretStr:
            return True
        if get_origin(member) in (list, set, tuple, dict) and any(
            _url_unquote_applies_to(arg) for arg in get_args(member)
        ):
            return True
    return False


def _is_json_typed(field_type: TypeForm[Any] | types.UnionType) -> bool:
    """True if any member of ``field_type`` is a runtime ``Json[...]`` type.

    Uses the same detection ``coerce_value`` does so example rendering matches
    what it parses.
    """
    return any(_json_inner_type(m) is not _NOT_JSON for m in _union_members(field_type))


def _format_enum_member_value(
    value: object, *, mask: bool = False, mask_plain_strings: bool = False
) -> str:
    """Render an Enum member's value for display, masking sensitive values.

    ``str(member.value)`` on a ``SecretStr`` shows asterisks (not the
    ``<secret>`` sentinel) and on a ``BaseDsn`` shows the raw connection
    string with its password, so sensitive member values are handled here
    once, shared by the type-name, constraints, and default renderers.
    """
    if mask:
        return "<secret>"
    if isinstance(value, SecretStr):
        return "<secret>"
    if isinstance(value, BaseDsn):
        return redact_url_password(str.__str__(value))
    if mask_plain_strings and isinstance(value, str):
        return "<secret>"
    return str(value)


def _format_choice_value(
    choice: object,
    field_type: TypeForm[Any] | types.UnionType | None = None,
    *,
    mask: bool = False,
    mask_plain_strings: bool = False,
) -> str:
    """Render a ``choices`` entry for display or examples, masking sensitive values.

    Unwraps ``Enum`` members, masks ``SecretStr`` instances and sensitive
    collection values, redacts ``BaseDsn`` instances, and redacts plain-string
    choices when ``field_type`` includes a ``BaseDsn`` member so credentials
    embedded in choice URLs never leak.
    """
    if mask:
        return "<secret>"
    value = choice.value if isinstance(choice, Enum) else choice
    if (
        isinstance(value, (list, tuple, set, frozenset, collections.abc.Mapping))
        and field_type is not None
        and any(contains_sensitive_type(member) for member in _union_members(field_type))
    ):
        # Element annotations do not make an already-plain runtime value safe
        # to stringify: the collection can contain the exact plaintext that
        # iter_sensitive_values() extracts. Mask the whole choice instead.
        return "<secret>"
    if mask_plain_strings and isinstance(value, str) and not isinstance(value, BaseDsn):
        return "<secret>"
    if (
        isinstance(value, str)
        and not isinstance(value, BaseDsn)
        and field_type is not None
        and _is_type_in_union(field_type, BaseDsn)
    ):
        return redact_url_password(value)
    return _format_enum_member_value(value)


class _ShadowedLiteralDefault(Exception):
    """A ``Literal`` or ``Enum`` default's rendered spelling would not reload as that member.

    Exact ``str`` precedence, an ambiguous multi-type match, a blank
    non-string member, or dotenv-significant syntax can capture or rewrite the
    spelling. The whole field renders as ``SET_PER_ENVIRONMENT`` rather than
    emitting a plausible wrong value. Collection items are rendered inside a
    joined generator, where one fragment cannot substitute the field's
    placeholder, so the item renderer signals it out to ``format_default``.
    This is a documented rendering result rather than a failure, and is caught
    before the never-crash handler so it does not log a warning.
    """


def _render_collection_item(
    item: object,
    *,
    dotenv: bool = False,
    interpolate: bool,
    field_type: TypeForm[Any] | None = None,
    separator: str | None = None,
    is_dict_key: bool = False,
) -> str:
    """Render a collection item, unwrapping ``Enum`` members to their values.

    ``str(Color.RED)`` is ``"Color.RED"``, which fails coercion when the
    rendered example is uncommented; the member's value round-trips. The
    ``Enum`` check comes first because a mixed-in enum (``(timedelta, Enum)``,
    ``(datetime, Enum)``) is also an instance of its scalar base, and
    ``_coerce_enum`` matches ``str(member.value)`` rather than the scalar's
    ``.env`` wire form.

    Sensitive instances mask by value, not just by annotation: loosely
    typed annotations (bare ``list``, ``list[object]``, ``dict[str, object]``)
    are invisible to the type-based ``contains_sensitive_type`` check, and
    ``str()`` on them prints the secret — a ``SecretStr`` shows
    ``********``-asterisks that would round-trip as literal asterisk strings,
    and a ``BaseDsn`` prints its password verbatim.

    ``dotenv`` selects the wire form for scalar items (``timedelta``,
    ``datetime``, ``Decimal``, ``UUID``) and UTF-8-decodes Literal bytes so
    the joined value parses back; ``interpolate`` controls reference escaping
    for those bytes. Display rendering keeps ``str(item)``.
    """
    if isinstance(item, Enum):
        rendered = _format_enum_member_value(item.value)
    elif isinstance(item, SecretStr):
        rendered = "<secret>"
    elif isinstance(item, BaseDsn):
        rendered = redact_url_password(str.__str__(item))
    elif dotenv and isinstance(item, bytes):
        rendered = item.decode("utf-8")
    elif dotenv and (formatted := _format_dotenv_scalar(item)) is not None:
        rendered = formatted
    else:
        rendered = str(item)

    if (
        dotenv
        and field_type is not None
        and _has_literal_or_enum_type(field_type)
        and not isinstance(item, (SecretStr, BaseDsn))
        and (
            _member_default_needs_placeholder(field_type, rendered, item, collection_item=True)
            or (separator is not None and separator in rendered)
            or (is_dict_key and "=" in rendered)
            or rendered != rendered.strip()
            or (not isinstance(item, bytes) and interpolate and "${" in rendered)
        )
    ):
        # Let format_default() replace the whole collection, not one joined
        # fragment, with its established non-loadable-default placeholder.
        raise _ShadowedLiteralDefault
    if dotenv and isinstance(item, bytes) and interpolate:
        rendered = _escape_interpolation(rendered)
    return rendered


def _collection_argument(field_type: TypeForm[Any], index: int) -> Any:
    """Return one element/key/value annotation from an optionally wrapped collection."""
    members = _union_members(field_type)
    args = get_args(members[0]) if len(members) == 1 else ()
    return args[index] if len(args) > index else None


def _has_literal_type(field_type: TypeForm[Any] | None) -> bool:
    """Whether *field_type* (or any non-None union member) is a ``Literal[...]``."""
    if field_type is None:
        return False
    return any(get_origin(member) is Literal for member in _union_members(field_type))


def _has_literal_or_enum_type(field_type: TypeForm[Any] | None) -> bool:
    """Whether *field_type* (or any non-None union member) is a ``Literal[...]`` or ``Enum``."""
    if field_type is None:
        return False
    return any(
        get_origin(member) is Literal or (inspect.isclass(member) and issubclass(member, Enum))
        for member in _union_members(field_type)
    )


def _dotenv_roundtrip_value(rendered_line_value: str, *, interpolate: bool) -> str | None:
    """Parse one ``.env`` value line the way ``read_env_files()`` does.

    Returns ``None`` when ``python-dotenv`` raises or yields no string value
    for the line.
    """
    try:
        parsed = dotenv_values(
            stream=io.StringIO(f"VALUE={rendered_line_value}\n"),
            interpolate=False,
        )
    except ValueError:
        return None
    raw = parsed.get("VALUE")
    if raw is None:
        return None
    return interpolate_value(raw, {}) if interpolate else raw


def _unquoted_dotenv_value_is_lossy(rendered: str) -> bool:
    """Whether python-dotenv would rewrite an unquoted value.

    Check the actual parser rather than duplicating its quoting, whitespace,
    and comment rules. Unquoted defaults that dotenv would trim or parse as
    quotes/comments must use the placeholder rather than risk losing data or
    reloading as a different declared member.
    """
    return _dotenv_roundtrip_value(rendered, interpolate=False) != rendered


def _member_default_needs_placeholder(
    field_type: TypeForm[Any],
    rendered: str,
    value: object,
    *,
    collection_item: bool = False,
    dotenv_quoted: bool = False,
) -> bool:
    """Whether a rendered ``Literal`` or ``Enum`` default would not reload as the same member.

    Use the coercer's matchers so exact-string precedence, multi-type
    ambiguity, and ``Enum`` value/name resolution are judged exactly as they
    are on load, and reject unquoted spellings dotenv would rewrite. A
    collection item has no top-level blank-default fallback, an empty rendered
    item collapses into an empty collection before item coercion, and an
    ``Optional`` field maps an empty string to ``None`` before member matching.
    """
    for union_member in _union_members(field_type):
        if get_origin(union_member) is Literal:
            if (collection_item or is_optional_type(field_type)) and rendered == "":
                # A wholly empty line means an empty collection or Optional None.
                return True
            if not dotenv_quoted and _unquoted_dotenv_value_is_lossy(rendered):
                return True
            matches = _match_literal_members(get_args(union_member), rendered)
            if len(matches) != 1:
                return True
            matched = matches[0]
            if type(matched) is not type(value) or matched != value:
                return True
        elif inspect.isclass(union_member) and issubclass(union_member, Enum):
            if (collection_item or is_optional_type(field_type)) and rendered == "":
                return True
            if not dotenv_quoted and _unquoted_dotenv_value_is_lossy(rendered):
                return True
            matched = _match_enum_member(union_member, rendered)
            if isinstance(value, union_member):
                expected: Enum | None = value
            elif isinstance(value, str):
                expected = _match_enum_member(union_member, value)
            else:
                return True
            if (
                matched is None
                or expected is None
                or type(matched) is not type(expected)
                or matched != expected
            ):
                return True
    return False


def _render_quoted_dotenv_literal(
    field_type: TypeForm[Any],
    rendered: str,
    value: object,
    *,
    field_info: FieldInfo,
    truncate: bool,
) -> str:
    """JSON-quote and round-trip verify a ``Literal`` ``str`` or ``bytes`` default."""
    candidate = _escape_interpolation(rendered) if field_info.interpolate else rendered
    quoted = json.dumps(_bounded(candidate, truncate), ensure_ascii=False)
    reloaded = _dotenv_roundtrip_value(quoted, interpolate=field_info.interpolate)
    if (
        reloaded is None
        or reloaded != rendered
        or _member_default_needs_placeholder(field_type, reloaded, value, dotenv_quoted=True)
    ):
        return SET_PER_ENVIRONMENT
    return quoted


def _bounded(rendered: str, truncate: bool) -> str:
    """Cap a rendered default at ``TRUNCATE_THRESHOLD_MEDIUM`` when truncating.

    Truncated display formats (table, markdown) bound collection renders
    the way the repr path always has. The dotenv format opts out by default;
    explicitly forcing truncation can make an example incomplete.
    """
    if truncate and len(rendered) > TRUNCATE_THRESHOLD_MEDIUM:
        return rendered[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
    return rendered


def _format_timedelta_iso8601(value: timedelta) -> str:
    """Render a ``timedelta`` as the ISO-8601 duration ``parse_timedelta`` reads back.

    Decomposes the value with integer divmod on total microseconds, never
    ``total_seconds()``: that returns a float and rounds away the microsecond
    at the ``timedelta.max`` boundary. ``timedelta`` normalises itself to whole
    days, seconds, and microseconds, so a negative value is a leading ``-`` on
    the absolute total, which the ISO parser negates after parsing. Days are
    the largest unit emitted — the value is already normalised to days, so
    weeks would add nothing — and the ``T`` section is omitted when it would be
    empty (``P2D``).
    """
    total_us = ((value.days * 86_400) + value.seconds) * 1_000_000 + value.microseconds
    if total_us == 0:
        return "PT0S"

    sign = "-" if total_us < 0 else ""
    days, remainder = divmod(abs(total_us), 86_400_000_000)
    hours, remainder = divmod(remainder, 3_600_000_000)
    minutes, remainder = divmod(remainder, 60_000_000)
    seconds, microseconds = divmod(remainder, 1_000_000)

    time_parts: list[str] = []
    if hours:
        time_parts.append(f"{hours}H")
    if minutes:
        time_parts.append(f"{minutes}M")
    if seconds or microseconds:
        # Trailing zeros in the fractional part carry no information, and the
        # parser accepts any number of fraction digits.
        fraction = f".{microseconds:06d}".rstrip("0") if microseconds else ""
        time_parts.append(f"{seconds}{fraction}S")

    date_part = f"{days}D" if days else ""
    time_part = f"T{''.join(time_parts)}" if time_parts else ""
    return f"{sign}P{date_part}{time_part}"


def _format_dotenv_scalar(value: object) -> str | None:
    """Render a scalar in the wire form ``coerce_value`` reads back from a `.env` file.

    Returns ``None`` for any other value so callers fall through to their
    display rendering. A bare ``datetime.date`` is deliberately excluded: it is
    not a ``datetime``, and loading has no ``date`` branch to coerce the result.
    """
    if isinstance(value, timedelta):
        return _format_timedelta_iso8601(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        # str() keeps precision, exponent notation, and the special values
        # (``Infinity``/``NaN``/``-0.00``) that coerce_decimal accepts.
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    return None


def _is_empty_default(value: object) -> bool:
    """True when a default value is exactly empty, so it carries no secret material.

    Emptiness is exact (``== ""``, never ``.strip()``): a whitespace-only
    string still carries secret material and must stay masked. The checks
    are type-guarded rather than a bare ``value == ""`` so an exotic
    ``__eq__`` cannot crash rendering, and custom ``str`` subclasses or
    ``StrEnum`` members are never inadvertently unmasked.
    """
    if isinstance(value, SecretStr):
        return value.get_secret_value() == ""
    if type(value) is str:
        return value == ""
    return isinstance(value, (list, set, frozenset, tuple, dict)) and not value


def _render_default_value(
    value: Any,
    field_info: FieldInfo,
    field_type: TypeForm[Any],
    truncate: bool,
    *,
    dotenv: bool,
) -> str:
    """Render a default value in the format dotenvmodel itself parses back.

    Split out from ``format_default`` so the whole rendering pipeline can
    be guarded by its never-crash handler. ``dotenv`` selects the ``.env``
    file form rather than the display form (see the ``Path`` branch and the
    non-``Json[...]`` scalar branch for
    ``timedelta``/``datetime``/``Decimal``/``UUID``, which applies top-level
    and to collection items and ``dict`` keys and values). ``Path``,
    ``Literal`` ``str``, and ``Literal`` ``bytes`` defaults escape ``${``
    when interpolation is active, and JSON-quote dotenv-significant characters;
    a ``Literal`` default whose finished rendering would not round-trip back
    to the exact declared member uses the placeholder instead.
    """
    if value is None:
        # render_dotenv turns a None default into an empty value. A declared
        # blank member would capture that line instead of reaching the default.
        if dotenv and not is_optional_type(field_type) and matches_declared_member(field_type, ""):
            return SET_PER_ENVIRONMENT
        return "None"

    # An opt-in sensitive field never renders secret material, whatever form
    # the default takes (scalar, collection, Enum member). The `<secret>`
    # sentinel is the describe-side convention shared with SecretStr/DSN
    # defaults and drives the `.env.example` placeholder line. An exactly
    # empty default ("", empty SecretStr, or an empty collection) carries
    # no secret material, so it falls through and renders like any other
    # empty default of its type.
    if field_info.sensitive and not _is_empty_default(value):
        return "<secret>"

    if isinstance(value, Enum):
        member_value = value.value
        # An Enum wrapping a SecretStr/DSN bypasses the scalar redaction
        # checks below (str(member.value) prints the raw secret); mask it here.
        if isinstance(member_value, SecretStr):
            return "<secret>"
        if isinstance(member_value, BaseDsn):
            # Match the scalar DSN default render: password redacted, bounded
            # before surrounding quotes so forced truncation stays parseable.
            return f'"{_bounded(_format_enum_member_value(member_value), truncate)}"'
        if isinstance(member_value, str) and contains_sensitive_type(field_type):
            # A mixed enum's plain string members are sensitive too: the
            # schema marks the enum secret-bearing, and extraction yields
            # whichever plain member the instance holds.
            return "<secret>"
        rendered = str(member_value)
        if dotenv and _member_default_needs_placeholder(field_type, rendered, value):
            return SET_PER_ENVIRONMENT
        return _bounded(rendered, truncate)

    # Recognise DSN/SecretStr even inside an Optional/multi-member Union
    # (e.g. `PostgresDsn | RedisDsn | None`) or when held by a loosely typed
    # annotation (e.g. `str`/`object`), matching `_render_collection_item`.
    if _is_type_in_union(field_type, SecretStr) or isinstance(value, SecretStr):
        # An empty SecretStr default carries no secret material; anything
        # else (including whitespace-only) stays masked.
        if _is_empty_default(value):
            return '""'
        return "<secret>"

    # DSN defaults may embed credentials; redact the password before bounding
    # and add surrounding quotes afterwards so truncated dotenv lines stay valid.
    if isinstance(value, BaseDsn) or (
        _is_type_in_union(field_type, BaseDsn) and isinstance(value, str)
    ):
        return f'"{_bounded(redact_url_password(str.__str__(value)), truncate)}"'

    if _is_json_typed(field_type) and isinstance(value, (list, dict)):
        return _bounded(json.dumps(value), truncate)

    # Empty collections reveal nothing; "" (which parses back as an empty
    # collection) must win over the sensitive-collection mask below. This
    # sits after the Json branch so an empty Json default keeps its "[]".
    if isinstance(value, (list, set, frozenset, tuple, dict)) and not value:
        return ""

    # Sensitive collections (list[SecretStr], set[BaseDsn],
    # dict[str, SecretStr], Optional[...], nested generics) mask wholesale:
    # element-wise rendering would leak each secret.
    if contains_sensitive_type(field_type):
        return "<secret>"

    if dotenv and isinstance(value, bytes) and _has_literal_type(field_type):
        # Literal bytes compare against the environment's UTF-8 encoding, so
        # repr(value) ("b'x'") is not a loadable example. JSON quoting keeps
        # dotenv-significant characters intact; undecodable bytes use the
        # standard rendering-failure placeholder via format_default().
        rendered = value.decode("utf-8")
        return _render_quoted_dotenv_literal(
            field_type, rendered, value, field_info=field_info, truncate=truncate
        )

    if isinstance(value, str):
        if is_string_like_type(field_type):
            if dotenv and _has_literal_type(field_type):
                # String-like Literal defaults use JSON quoting and `${`
                # escaping so embedded quotes, escapes, newlines, and `${VAR}`
                # round-trip back to the exact declared member.
                return _render_quoted_dotenv_literal(
                    field_type, value, value, field_info=field_info, truncate=truncate
                )
            # Str-typed fields keep the quoted rendering (pinned behavior).
            if truncate and len(value) > TRUNCATE_THRESHOLD_SHORT:
                return f'"{value[: TRUNCATE_THRESHOLD_SHORT - 3]}..."'
            return f'"{value}"'
        # A str default for a non-str field is coerced at load (e.g.
        # list[str] splits it on the separator); quoting it would corrupt
        # the round trip (['"a', 'b"']), so render it unquoted.
        if dotenv and _member_default_needs_placeholder(field_type, value, value):
            return SET_PER_ENVIRONMENT
        if truncate and len(value) > TRUNCATE_THRESHOLD_SHORT:
            return value[: TRUNCATE_THRESHOLD_SHORT - 3] + "..."
        return value

    if isinstance(value, bool):
        rendered = str(value)
        if dotenv and _member_default_needs_placeholder(field_type, rendered, value):
            return SET_PER_ENVIRONMENT
        return rendered

    if isinstance(value, (int, float)):
        rendered = str(value)
        if dotenv and _member_default_needs_placeholder(field_type, rendered, value):
            return SET_PER_ENVIRONMENT
        return rendered

    # Scalar types whose repr/str is not what the .env parser accepts get their
    # wire form only for dotenv output. Json[...] is excluded so a Json[Decimal]
    # default never emits a bare number that json.loads would reload as float.
    if (
        dotenv
        and not _is_json_typed(field_type)
        and (formatted := _format_dotenv_scalar(value)) is not None
    ):
        return _bounded(formatted, truncate)

    if isinstance(value, timedelta):
        return str(value)

    if isinstance(value, Path):
        # Display formats annotate the type: `Path('/data')`. A `.env` file
        # needs the value an uncommented line can load back, so the dotenv
        # form is the plain path string. Two adjustments keep it literal:
        # a `${` in the path would be interpolated on reload, so the
        # doubled-brace escape is emitted; and dotenv-significant
        # characters (quotes, `#`, line breaks, surrounding whitespace) are
        # JSON-quoted so the parser returns them as data.
        path = str(value)
        if dotenv:
            rendered = _escape_interpolation(path) if field_info.interpolate else path
            path = _bounded(rendered, truncate)
            if path != path.strip() or any(char in path for char in ('"', "'", "#", "\n", "\r")):
                return json.dumps(path, ensure_ascii=False)
            return path
        return _bounded(f"Path({path!r})", truncate)

    # Collections render exactly as _coerce_list/_coerce_dict parse them
    # back; empty collections render as an empty value (not "[]", which
    # would parse back as a list containing the string "[]"). Enum items
    # unwrap to their values so the joined output parses back.
    if isinstance(value, (list, tuple)):
        item_type = _collection_argument(field_type, 0)
        joined = field_info.separator.join(
            _render_collection_item(
                item,
                dotenv=dotenv,
                interpolate=field_info.interpolate,
                field_type=item_type,
                separator=field_info.separator,
            )
            for item in value
        )
        if dotenv and _unquoted_dotenv_value_is_lossy(joined):
            return SET_PER_ENVIRONMENT
        return _bounded(joined, truncate)

    if isinstance(value, (set, frozenset)):
        # Hash order varies with PYTHONHASHSEED; sort the rendered strings
        # so .env.example output is deterministic (no diff churn).
        item_type = _collection_argument(field_type, 0)
        items = sorted(
            _render_collection_item(
                item,
                dotenv=dotenv,
                interpolate=field_info.interpolate,
                field_type=item_type,
                separator=field_info.separator,
            )
            for item in value
        )
        joined = field_info.separator.join(items)
        if dotenv and _unquoted_dotenv_value_is_lossy(joined):
            return SET_PER_ENVIRONMENT
        return _bounded(joined, truncate)

    # Keys route through the same item renderer as values: ``dict`` keys are
    # rendered in either mode so an ``Enum`` key unwraps and a sensitive key
    # (``BaseDsn``/``SecretStr``) masks instead of printing its secret.
    if isinstance(value, dict):
        key_type = _collection_argument(field_type, 0)
        value_type = _collection_argument(field_type, 1)
        joined = field_info.separator.join(
            f"{_render_collection_item(k, dotenv=dotenv, interpolate=field_info.interpolate, field_type=key_type, separator=field_info.separator, is_dict_key=True)}"
            f"={_render_collection_item(v, dotenv=dotenv, interpolate=field_info.interpolate, field_type=value_type, separator=field_info.separator)}"
            for k, v in value.items()
        )
        if dotenv and _unquoted_dotenv_value_is_lossy(joined):
            return SET_PER_ENVIRONMENT
        return _bounded(joined, truncate)

    repr_str = repr(value)
    if truncate and len(repr_str) > TRUNCATE_THRESHOLD_MEDIUM:
        return repr_str[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
    return repr_str


def format_default(
    field_info: FieldInfo,
    field_type: TypeForm[Any],
    truncate: bool | None = None,
    *,
    dotenv: bool = False,
) -> str:
    """Format a field's default value for display.

    Renders values in the format dotenvmodel itself parses so generated
    ``.env.example`` files round-trip: ``list``/``set``/``tuple`` defaults
    are joined with the field's ``separator``, ``dict`` defaults as
    ``key=value`` pairs, and ``Json[...]`` fields as JSON. A
    ``default_factory`` is invoked once to render its result. Rendering
    never crashes: a factory that raises, or a value that fails to render
    (e.g. a non-serializable ``Json[...]`` default), logs a warning and
    returns the ``SET_PER_ENVIRONMENT`` placeholder instead. Warnings
    carry the exception type only — messages can embed secret values. A
    ``Literal``, ``Enum``, or unquoted collection default whose rendered
    spelling would not reload as the same value (see ``_ShadowedLiteralDefault``),
    or a non-Optional ``Enum`` ``None`` default with an empty member, renders
    the same placeholder with no warning: it is the documented output, not a
    failure.
    When ``truncate`` is ``None`` (the default), it resolves to ``not dotenv``
    so dotenv output defaults to full values while display output truncates.
    When truncating, joined/JSON/DSN/Path renders are capped at
    ``TRUNCATE_THRESHOLD_MEDIUM``. With ``dotenv`` true, a ``Path`` default
    renders as its path string instead of ``Path(...)``, quoted when dotenv
    syntax requires it, and outside ``Json[...]`` fields a
    ``timedelta``/``datetime``/``Decimal``/``UUID`` default renders in the
    wire form ``coerce_value`` reads back (ISO-8601
    duration, ISO-8601 timestamp, plain decimal, canonical UUID) —
    top-level and as collection items and ``dict`` keys and values.
    """
    if field_info.default is _MISSING and field_info.default_factory is None:
        return "-"

    effective_truncate = (not dotenv) if truncate is None else truncate

    if field_info.default_factory is not None:
        factory = field_info.default_factory
        try:
            value = factory()
        except Exception as exc:
            # Log the exception type only: messages can embed secret values.
            logger.warning(
                "default_factory %s raised while rendering an example value "
                "(%s); rendering the '%s' placeholder instead",
                _validator_name(factory),
                type(exc).__name__,
                SET_PER_ENVIRONMENT,
            )
            return SET_PER_ENVIRONMENT
    else:
        value = field_info.default

    try:
        return _render_default_value(
            value, field_info, field_type, effective_truncate, dotenv=dotenv
        )
    except _ShadowedLiteralDefault:
        # The documented placeholder for a default that cannot be written as a
        # loadable line; not a rendering failure, so it does not warn.
        return SET_PER_ENVIRONMENT
    except Exception as exc:
        # The rendering pipeline must never crash generation (a broken
        # repr, an unserializable Json default, an exotic __str__). Log
        # the exception type only: messages can embed secret values.
        logger.warning(
            "rendering a default value failed (%s); rendering the '%s' placeholder instead",
            type(exc).__name__,
            SET_PER_ENVIRONMENT,
        )
        return SET_PER_ENVIRONMENT


def describe_class(
    config_cls: type[DotEnvConfig],
    truncate: bool | None = None,
    *,
    recursive: bool = True,
    dotenv: bool = False,
) -> tuple[str, str, list[FieldDescription]]:
    """Extract field descriptions from a config class.

    Args:
        config_cls: The class to describe.
        truncate: Whether to truncate long values, descriptions, and
            constraints. ``None`` (the default) resolves to ``not dotenv``, so
            ``dotenv=True`` defaults to untruncated output matching public
            dotenv rendering while display callers keep truncation enabled.
        recursive: Whether to descend into nested `DotEnvConfig` fields. When
            true, leaves are flattened with dotted `field_name` paths and the
            nested field itself is not rendered as a row.
        dotenv: Render values for a `.env` file rather than for display. The
            `Path` branch and the scalar branch for non-`Json[...]`
            `timedelta`/`datetime`/`Decimal`/`UUID` defaults — top-level and for
            collection items and `dict` keys and values — change shape (see
            `_render_default_value`). `Path`, `Literal` `str`, and `Literal`
            `bytes` defaults escape `${`; other defaults containing it are
            emitted unescaped, so an uncommented line interpolates them on
            reload unless the default is a plain literal `str` — the one kind
            `load()` interpolates too.

    Returns:
        Tuple of (class_name, env_prefix, list of FieldDescription)
    """
    effective_truncate = (not dotenv) if truncate is None else truncate
    class_name = config_cls.__name__
    prefix = getattr(config_cls, "env_prefix", "")
    fields: list[FieldDescription] = []

    for leaf in leaf_fields(config_cls, recursive=recursive, include_nested_sections=True):
        # The walk resolves the tri-state options against the owning section's
        # policies — the ones the loader resolves for the same class — so
        # defaults and constraints reflect the effective values even for
        # nested config sections.
        field_info = leaf.field_info
        default_str = format_default(
            field_info,
            leaf.field_type,
            truncate=effective_truncate,
            dotenv=dotenv,
        )
        constraints_str = format_constraints(
            field_info,
            truncate=effective_truncate,
            field_type=leaf.field_type,
            class_strip_strings=leaf.strip_strings,
        )
        description = field_info.description or "-"

        if effective_truncate and len(description) > TRUNCATE_THRESHOLD_LONG:
            description = description[: TRUNCATE_THRESHOLD_LONG - 3] + "..."

        fields.append(
            FieldDescription(
                env_var=leaf.env_var,
                field_name=leaf.dotted_name,
                type_name=format_type_name(
                    leaf.field_type,
                    mask_sensitive_values=field_info.sensitive,
                    mask_plain_values=contains_sensitive_type(leaf.field_type),
                ),
                required=field_info.required,
                default=default_str,
                description=description,
                constraints=constraints_str,
                separator=field_info.separator,
            )
        )

    return class_name, prefix, fields
