"""Type and value formatting utilities for describe output."""

from __future__ import annotations

import collections.abc
import copy
import inspect
import io
import json
import logging
import math
import re
import sys
import types
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Union, get_args, get_origin
from uuid import UUID

from dotenv import dotenv_values
from typing_extensions import TypeForm

from dotenvmodel._constants import LOGGER_NAME, SENSITIVE_ALIAS_RESOLUTION_ERROR
from dotenvmodel._declared_members import (
    _match_enum_member,
    _match_literal_members,
    declared_disjoint_union,
    dedupe_literal_members,
)
from dotenvmodel._redaction import redact_url_password
from dotenvmodel._schema import FieldSpec, leaf_fields, resolve_nested_section
from dotenvmodel._typing import (
    _is_runtime_json,
    is_optional_type,
    resolve_type_aliases,
    unwrap_type_alias,
)
from dotenvmodel.coercion import (
    _is_empty_tuple_annotation,
    _strip_external_value,
    coerce_value,
    contains_path_type,
    is_non_finite_capable_type,
    is_string_like_type,
    is_strip_applicable_type,
    matches_declared_member,
)
from dotenvmodel.exceptions import (
    TypeAliasResolutionError,
    TypeCoercionError,
    _raise_without_context,
)
from dotenvmodel.fields import _MISSING, FieldInfo, _format_bound, _validator_name
from dotenvmodel.loading import (
    _escape_interpolation,
    _require_bool,
    _require_optional_bool,
    interpolate_value,
)
from dotenvmodel.types import (
    _NOT_JSON,
    BaseDsn,
    SecretStr,
    _format_timedelta_iso8601,
    _json_inner_type,
    _redact_choice_value,
    contains_sensitive_type,
    is_field_sensitive,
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
    6: 25,  # Example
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
    "date": "ISO 8601 date string",
}


@dataclass(frozen=True)
class FieldDescription:
    """One formatted, redacted field row for describe output.

    Built by `describe_class()` and `DotEnvConfig.describe_fields()`, and
    consumed by every renderer. Frozen so a row cannot be rewritten between
    renderings, and hashable so callers can group or cache rows safely.

    Every value is already display-ready: a sensitive field's default, choices,
    and type members are masked. A declared `example` keeps its full length;
    only the fixed-width ASCII table caps it, at render time.

    Attributes:
        env_var: For a loadable leaf row, the primary environment variable name
            (with prefix applied). For an opaque nested-section row emitted by
            `describe_fields(recursive=False)`, this is a display placeholder
            for the section rather than an environment variable `load()` reads.
        field_name: The Python field name, or dotted path for a nested leaf.
        type_name: Human-readable type string (e.g., "list[str]").
        required: Whether the field is required.
        default: Formatted default value string (e.g., "8000", "None", "-").
        description: Field description or "-" if none.
        constraints: Formatted constraints string (e.g., "ge=1, le=65535").
        separator: Delimiter the field uses for collection values (default ",").
        example: Author-declared public placeholder, or `None` when the field
            declares none. It is never truncated here, whatever `truncate`
            does to the other values: the ASCII table alone caps the rendered
            column at its width, while Markdown, HTML, JSON, and dotenv keep
            the full text, escaping only the characters their own syntax would
            otherwise interpret.
        fallback_aliases: For a loadable leaf row, the remaining env var names
            the field reads, in declaration order after the primary `env_var`.
            Empty when the field declares no fallback alias, and always empty
            on a shallow `recursive=False` nested-section placeholder row.
    """

    env_var: str
    field_name: str
    type_name: str
    required: bool
    default: str
    description: str
    constraints: str
    separator: str = ","
    example: str | None = None
    # Appended after the original fields so the example keeps its positional slot.
    fallback_aliases: tuple[str, ...] = ()

    @property
    def env_vars(self) -> tuple[str, ...]:
        """Primary and fallback env var names for a loadable leaf row.

        For a loadable leaf row, these are the schema's class-level aliases in
        declaration order (primary first): they describe what `load()` would
        read for that leaf, not which name supplied a particular loaded
        instance (see `DotEnvConfig.field_env_vars` for runtime provenance).

        For an opaque nested-section row emitted by
        `describe_fields(recursive=False)`, this returns only the single-item
        display placeholder `(self.env_var,)` rather than loadable environment
        variable names. Use `DotEnvConfig.iter_fields()` or `env_var_names()`
        when you need only loadable variables.
        """
        return (self.env_var, *self.fallback_aliases)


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
    _redact_alias_errors: bool = True,
) -> str:
    """Format a type annotation as a readable string.

    Type aliases are expanded first, so an aliased field is rendered as the
    type it stands for. *mask_sensitive_values* masks every enum member and
    ``Literal`` value. *mask_plain_values* masks only plain strings, leaving
    DSN values to their established password-redacted rendering. Both apply
    recursively while type names stay visible.

    Raises:
        TypeError: If `mask_sensitive_values` or `mask_plain_values` is not a
            `bool`.

    Examples:
        int -> "int"
        list[str] -> "list[str]"
        str | None -> "str | None"
        LogLevel -> "LogLevel (debug, info, warning, error)"
    """
    _require_bool(mask_sensitive_values, "mask_sensitive_values")
    _require_bool(mask_plain_values, "mask_plain_values")
    try:
        return _format_type_name(
            field_type,
            expand_aliases=True,
            mask_sensitive_values=mask_sensitive_values,
            mask_plain_values=mask_plain_values,
        )
    except TypeAliasResolutionError as exc:
        if not ((mask_sensitive_values or mask_plain_values) and _redact_alias_errors):
            raise
        _raise_without_context(
            TypeAliasResolutionError(
                SENSITIVE_ALIAS_RESOLUTION_ERROR,
                alias_chain=exc.alias_chain,
                is_cycle=exc.is_cycle,
            )
        )


def _format_literal_type(
    values: collections.abc.Iterable[Any],
    *,
    mask_sensitive_values: bool,
    mask_plain_values: bool,
) -> str:
    """Render one flattened ``Literal[...]`` arm for a union display."""
    rendered = [
        _render_literal_member(
            value,
            mask_sensitive_values=mask_sensitive_values,
            mask_plain_values=mask_plain_values,
        )
        for value in dedupe_literal_members(values)
    ]
    return f"Literal[{', '.join(rendered)}]"


def _literal_member_is_masked(
    member: object, *, mask_sensitive_values: bool, mask_plain_values: bool
) -> bool:
    """Whether a ``Literal`` member is replaced by the masked sentinel.

    ``mask_plain_values`` masks plain strings only, leaving a DSN member to its
    established password-redacted rendering, exactly as the single-``Literal``
    display does. Taking ``object`` keeps the value-type/formatter-type boundary
    explicit instead of narrowing the value being rendered.
    """
    return mask_sensitive_values or (
        mask_plain_values and isinstance(member, str) and not isinstance(member, BaseDsn)
    )


def _render_literal_member(
    member: Any,
    *,
    mask_sensitive_values: bool,
    mask_plain_values: bool,
) -> str:
    """Render one ``Literal`` member, masking it when the surface is sensitive."""
    if _literal_member_is_masked(
        member,
        mask_sensitive_values=mask_sensitive_values,
        mask_plain_values=mask_plain_values,
    ) or isinstance(member, SecretStr):
        return "<secret>"
    if isinstance(member, BaseDsn):
        return redact_url_password(str.__str__(member))
    # A Literal member is a value, not an annotation; rendering it through the
    # type formatter is how describe has always shown its spelling.
    return _format_type_name(
        member,
        expand_aliases=False,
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
        # A union may split its ``Literal`` sentinels across several arms
        # (``Literal["a"] | Literal["b"] | int``) and list ``None`` anywhere.
        # Render them as one scalar arm plus one flattened ``Literal[...]``, with
        # ``| None`` last, so describe output reads like the declaration's
        # normalised form.
        args = get_args(field_type)
        rendered_arms: list[str] = []
        literal_values: list[Any] = []
        literal_slot = 0
        for arg in args:
            if arg is type(None):
                continue
            if get_origin(arg) is Literal:
                if not literal_values:
                    literal_slot = len(rendered_arms)
                literal_values.extend(get_args(arg))
                continue
            rendered_arms.append(
                _format_type_name(
                    arg,
                    expand_aliases=expand_aliases,
                    mask_sensitive_values=mask_sensitive_values,
                    mask_plain_values=mask_plain_values,
                )
            )
        parts = list(rendered_arms)
        if literal_values:
            parts.insert(
                literal_slot,
                _format_literal_type(
                    literal_values,
                    mask_sensitive_values=mask_sensitive_values,
                    mask_plain_values=mask_plain_values,
                ),
            )
        if type(None) in args:
            parts.append("None")
        return " | ".join(parts)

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

    if origin is Literal:
        return _format_literal_type(
            get_args(field_type),
            mask_sensitive_values=mask_sensitive_values,
            mask_plain_values=mask_plain_values,
        )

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
        # Uses the same effective-sensitivity choice renderer as format_constraints().
        valid.extend(
            _format_choice_value(c, field_type, mask=field_info.sensitive)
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
    *,
    required_section_activation: collections.abc.Sequence[str] = (),
    include_validators: bool = True,
) -> str:
    """Format field constraints as a readable string.

    ``include_validators=False`` omits the ``validator=<name>`` entry, which
    keeps a generated document or ``.env.example`` free of internal hook names
    while every other constraint still renders.

    Raises:
        TypeError: If `truncate`, `class_strip_strings`, or
            `include_validators` is not a `bool`.
    """
    _require_bool(truncate, "truncate")
    _require_bool(class_strip_strings, "class_strip_strings")
    _require_bool(include_validators, "include_validators")
    constraints = _format_constraint_entries(
        field_info,
        truncate,
        field_type,
        class_strip_strings,
        required_section_activation=required_section_activation,
        include_validators=include_validators,
        mask_sensitive=field_info.sensitive,
    )
    return ", ".join(constraints) if constraints else "-"


def _format_constraint_entries(
    field_info: FieldInfo,
    truncate: bool,
    field_type: TypeForm[Any] | None,
    class_strip_strings: bool,
    *,
    required_section_activation: collections.abc.Sequence[str],
    include_validators: bool,
    mask_sensitive: bool,
) -> list[str]:
    """Render the field's constraint entries, one per listed rule.

    ``mask_sensitive`` is the sensitivity the field is being *displayed* under,
    which a reconciler may tighten beyond the declaration's own flag. The
    ``.env.example`` reconciliation compares two declarations' rendered
    constraints with it switched off, so masking cannot make two differing
    declarations look alike or append a ``sensitive`` marker only one declares.
    """
    if field_type is not None:
        field_type = resolve_type_aliases(field_type)
    constraints: list[str] = []

    enum_type = _extract_enum_from_type(field_type) if field_type is not None else None
    effective_sensitive = is_field_sensitive(sensitive=mask_sensitive, field_type=field_type)
    disjoint_union = declared_disjoint_union(field_type) if field_type is not None else None
    if enum_type is not None:
        values = [
            _format_enum_member_value(
                member.value,
                mask=mask_sensitive,
                mask_plain_strings=effective_sensitive,
            )
            for member in enum_type
        ]
        # An Enum scalar arm also accepts the union's Literal sentinels, so the
        # choices list has to name them or it documents fewer values than load().
        if disjoint_union is not None and disjoint_union.scalar_type is enum_type:
            values.extend(
                _format_choice_value(member, field_type, mask=mask_sensitive)
                for member in disjoint_union.literal_values
            )
        choices_str = ", ".join(values)
        if truncate and len(choices_str) > TRUNCATE_THRESHOLD_MEDIUM:
            choices_str = choices_str[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
        constraints.append(f"choices: {choices_str}")

    if field_info.ge is not None:
        constraints.append(f"ge={_format_bound(field_info.ge)}")
    if field_info.le is not None:
        constraints.append(f"le={_format_bound(field_info.le)}")
    if field_info.gt is not None:
        constraints.append(f"gt={_format_bound(field_info.gt)}")
    if field_info.lt is not None:
        constraints.append(f"lt={_format_bound(field_info.lt)}")
    if field_info.multiple_of is not None:
        constraints.append(f"multiple_of={_format_bound(field_info.multiple_of)}")

    # Class policy also constrains a non-finite number produced by JSON
    # coercion. Only Json[list]/Json[dict] enforce a container root; bare and
    # other scalar Json annotations can produce a float even when their inner
    # annotation is not numeric. Explicit Field(finite=...) remains invalid on
    # every Json wrapper.
    finite_capable = field_type is not None and (
        is_non_finite_capable_type(field_type)
        or any(
            (json_inner := _json_inner_type(member)) is not _NOT_JSON
            and (get_origin(json_inner) or json_inner) not in (list, dict)
            for member in _union_members(field_type)
        )
    )
    if field_info.finite and finite_capable:
        constraints.append("finite")

    # The declaration guard pins reject_blank=True to exact str/SecretStr
    # annotations, so the flag can only appear where loading applies it; it is
    # rendered bare, immediately before min_length, to mirror the runtime
    # evaluation order in validation._validate_string().
    if field_info.reject_blank:
        constraints.append("reject_blank")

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
    # A disjoint union follows its scalar arm here, matching the metaclass guard:
    # a StrEnum/str-mixing Enum scalar accepts these affixes, while
    # ``is_string_like_type(DisjointLiteralUnion)`` itself stays False.
    is_string_like = field_type is None or is_string_like_type(field_type)
    if not is_string_like and disjoint_union is not None:
        is_string_like = is_string_like_type(disjoint_union.scalar_type)

    if is_string_like:
        if field_info.starts_with is not None:
            constraints.append(f"starts_with={field_info.starts_with!r}")
        if field_info.ends_with is not None:
            constraints.append(f"ends_with={field_info.ends_with!r}")

    if field_info.choices is not None:
        choices_str = ", ".join(
            _format_choice_value(choice, field_type, mask=mask_sensitive)
            for choice in field_info.choices
        )
        if truncate and len(choices_str) > TRUNCATE_THRESHOLD_MEDIUM:
            choices_str = choices_str[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
        constraints.append(f"choices=[{choices_str}]")

    # Case-insensitive matching is a property of the declared member list, not
    # of the value, so it renders next to the choices it applies to (and on a
    # Literal field, whose type column names the members).
    if not field_info.case_sensitive:
        constraints.append("case_insensitive")

    if field_info.min_items is not None:
        constraints.append(f"min_items={field_info.min_items}")
    if field_info.max_items is not None:
        constraints.append(f"max_items={field_info.max_items}")

    if field_info.uuid_version is not None:
        constraints.append(f"uuid_version={field_info.uuid_version}")

    if field_info.separator != ",":
        constraints.append(f"separator={field_info.separator!r}")

    # Collection parsing drops blank items before coercion, so the option
    # belongs beside the separator it acts on.
    if field_info.drop_empty:
        constraints.append("drop_empty")

    constraints.extend(_path_option_entries(field_info, field_type))

    # The primary name is the `env_var` column; fallbacks are documented here
    # so describe() and generated `.env.example` comments name every alias.
    if field_info.fallback_aliases:
        constraints.append(f"fallback_aliases={', '.join(field_info.fallback_aliases)}")

    # Effective strip mode: field-level overrides class-level inheritance.
    # strip=None inherits class_strip_strings; strip=False explicitly disables.
    effective_strip = field_info.strip if field_info.strip is not None else class_strip_strings
    strip_applies = field_type is None or is_strip_applicable_type(field_type)

    if strip_applies:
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
        is_nested_config = field_type is not None and resolve_nested_section(field_type) is not None

        if not is_nested_config and not field_info.interpolate:
            constraints.append(f"interpolate={field_info.interpolate}")
        if not field_info.url_unquote and _url_unquote_applies_to(field_type):
            constraints.append(f"url_unquote={field_info.url_unquote}")

    if field_info.validator is not None and include_validators:
        constraints.append(f"validator={_validator_name(field_info.validator)}")

    if mask_sensitive:
        constraints.append("sensitive")

    for section_path in required_section_activation:
        constraints.append(f"activates required section '{section_path}'")

    return constraints


def _path_option_entries(field_info: FieldInfo, field_type: TypeForm[Any] | None) -> list[str]:
    """Render the non-default Path options an annotation can put to use.

    Only options that change what a load does are listed: the two resolution
    choices when they differ from their defaults, and one existence or kind
    requirement, with `require_exists` omitted when `require_file` or
    `require_dir` already implies it. ``field_type`` may be omitted by a direct
    `format_constraints()` caller, which has no annotation to gate on; a known
    non-path annotation reaches none of these options, so it renders none.
    """
    if field_type is not None and not contains_path_type(field_type):
        return []
    entries: list[str] = []
    if not field_info.resolve_path:
        entries.append("resolve_path=False")
    if field_info.resolve_relative_to != "cwd":
        entries.append(f"resolve_relative_to={field_info.resolve_relative_to!r}")
    if field_info.require_file:
        entries.append("require_file=True")
    elif field_info.require_dir:
        entries.append("require_dir=True")
    elif field_info.require_exists:
        entries.append("require_exists=True")
    return entries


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
    field_type: TypeForm[Any] | None = None,
    *,
    mask: bool = False,
) -> str:
    """Render a ``choices`` entry for display or examples, masking sensitive values.

    Delegates redaction to ``dotenvmodel.types._redact_choice_value`` so
    ``sensitive=True`` fields, non-DSN sensitive types (including ``SecretStr``
    and sensitive collections/enums), and DSN URL passwords follow one unified
    effective-sensitivity contract across display and example outputs.
    """
    redacted = _redact_choice_value(
        choice,
        sensitive=mask,
        field_type=field_type,
        mask_plain_type_sensitive=True,
    )
    value = redacted.value if isinstance(redacted, Enum) else redacted
    return _format_enum_member_value(value)


class _ShadowedLiteralDefault(Exception):
    """A ``Literal`` or ``Enum`` default's rendering would reload as a different value.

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
    field_info: FieldInfo,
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
    ``datetime``, ``date``, ``Decimal``, ``UUID``) and UTF-8-decodes Literal bytes so
    the joined value parses back; ``interpolate`` controls reference escaping
    for those bytes. Display rendering keeps ``str(item)``. ``field_info``
    supplies the element type's matching and interpolation rules to the
    round-trip check, so an item of a disjoint union is judged as on load.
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
            _default_needs_placeholder(
                field_type, rendered, item, field_info=field_info, collection_item=True
            )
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


def _is_collection_type(field_type: TypeForm[Any]) -> bool:
    """Whether *field_type* declares a bare or parameterized collection or tuple."""
    members = _union_members(field_type)
    return len(members) == 1 and (get_origin(members[0]) or members[0]) in (
        list,
        set,
        frozenset,
        tuple,
        dict,
    )


def _collection_arguments(field_type: TypeForm[Any]) -> tuple[Any, ...]:
    """Return the element/key/value annotations from an optionally wrapped collection."""
    members = _union_members(field_type)
    return get_args(members[0]) if len(members) == 1 else ()


def _fixed_tuple_element_types(field_type: TypeForm[Any]) -> tuple[Any, ...] | None:
    """Return positional element types for a fixed-length ``tuple`` annotation, else ``None``.

    Returns ``()`` for ``tuple[()]``, the positional type arguments for
    ``tuple[T1, T2, ...]``, and ``None`` for variadic ``tuple[T, ...]``,
    unparameterized ``tuple``/``typing.Tuple``, or any non-``tuple`` collection
    such as ``list[int]`` or ``set[int]``.
    """
    members = _union_members(field_type)
    if len(members) != 1:
        return None
    declared = members[0]
    if get_origin(declared) is not tuple:
        return None
    if _is_empty_tuple_annotation(declared):
        return ()
    args = get_args(declared)
    if args and args[-1] is not Ellipsis:
        return args
    return None


def _typed_default_shape_mismatch(field_type: TypeForm[Any], value: object) -> bool:
    """Whether a typed default's shape cannot belong to its declaration.

    A scalar disjoint union cannot hold a collection, Path, or sensitive-wrapper
    default. Conversely, a collection with Literal/Enum elements must receive
    that container type, not a tuple-for-list or None default that its generated
    line would reload as another shape. String defaults are excluded because an
    ordinary load coerces them into the declared type before validation.
    """
    if declared_disjoint_union(field_type) is not None and isinstance(
        value, (list, set, frozenset, tuple, dict, Path, SecretStr, BaseDsn)
    ):
        return True
    if isinstance(value, str):
        return False
    members = _union_members(field_type)
    if len(members) != 1:
        return False
    declared = members[0]
    container = get_origin(declared) or declared
    if container not in (list, set, frozenset, tuple, dict) or type(value) is container:
        return False
    return any(
        arg is not Ellipsis and _has_literal_or_enum_type(arg)
        for arg in _collection_arguments(field_type)
    )


def _collection_argument(field_type: TypeForm[Any], index: int) -> Any:
    """Return one element/key/value annotation from an optionally wrapped collection."""
    args = _collection_arguments(field_type)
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
    case_sensitive: bool = True,
) -> bool:
    """Whether a rendered ``Literal`` or ``Enum`` default would reload as a different value.

    Use the coercer's matchers so exact-string precedence, multi-type
    ambiguity, and ``Enum`` value/name resolution are judged exactly as they
    are on load, and reject unquoted spellings dotenv would rewrite. A
    collection item has no top-level blank-default fallback, an empty rendered
    item collapses into an empty collection before item coercion, and an
    ``Optional`` field maps an empty string to ``None`` before member matching.

    A ``DisjointLiteralUnion``'s rendered value that matches no declared member
    belongs to its scalar arm, so it is left for
    `_scalar_default_needs_placeholder` to verify rather than reported here. A
    union's ``Literal`` arms are flattened into one member list first, so
    ``Literal["a"] | Literal["b"]`` matches like the combined declaration.
    """
    scalar_arm_owns_unmatched = declared_disjoint_union(field_type) is not None
    literal_values: list[Any] = []
    enum_types: list[type[Enum]] = []
    for union_member in _union_members(field_type):
        if get_origin(union_member) is Literal:
            literal_values.extend(get_args(union_member))
        elif inspect.isclass(union_member) and issubclass(union_member, Enum):
            enum_types.append(union_member)

    if literal_values:
        if (collection_item or is_optional_type(field_type)) and rendered == "":
            # A wholly empty line means an empty collection or Optional None.
            return True
        if not dotenv_quoted and _unquoted_dotenv_value_is_lossy(rendered):
            return True
        matches = _match_literal_members(
            tuple(literal_values), rendered, case_sensitive=case_sensitive
        )
        if len(matches) > 1:
            return True
        if not matches:
            if not scalar_arm_owns_unmatched:
                return True
        else:
            matched = matches[0]
            same_value = matched == value
            if not case_sensitive and type(matched) is str and type(value) is str:
                same_value = matched.casefold() == value.casefold()
            if type(matched) is not type(value) or not same_value:
                return True

    for enum_type in enum_types:
        if (collection_item or is_optional_type(field_type)) and rendered == "":
            return True
        if not dotenv_quoted and _unquoted_dotenv_value_is_lossy(rendered):
            return True
        matched = _match_enum_member(enum_type, rendered)
        if matched is None and scalar_arm_owns_unmatched:
            continue
        if isinstance(value, enum_type):
            expected: Enum | None = value
        elif isinstance(value, str):
            expected = _match_enum_member(enum_type, value)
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


def _loaded_value_matches(loaded: object, expected: object) -> bool:
    """Compare a reloaded default with the value the declaration resolves to.

    ``float``/``Decimal`` NaN spellings compare equal to themselves so a NaN
    default round-trips instead of becoming a placeholder, and the NaN test runs
    before ``==`` because ``Decimal``'s equality raises ``InvalidOperation`` for
    a signaling NaN. Typed defaults stay verbatim on an ordinary load, so the
    runtime types must match too: numeric equality alone would hide a real type
    change (``True == 1``, ``1 == 1.0``, ``Decimal("1.5") == 1.5``).
    """
    if type(loaded) is not type(expected):
        return False
    if (
        isinstance(loaded, float)
        and isinstance(expected, float)
        and (math.isnan(loaded) or math.isnan(expected))
    ):
        return math.isnan(loaded) and math.isnan(expected)
    if (
        isinstance(loaded, Decimal)
        and isinstance(expected, Decimal)
        and (loaded.is_nan() or expected.is_nan())
    ):
        return loaded.is_nan() and expected.is_nan()
    return loaded == expected


def _scalar_default_needs_placeholder(
    field_type: TypeForm[Any],
    rendered: str,
    value: object,
    *,
    field_info: FieldInfo,
    collection_item: bool = False,
    dotenv_quoted: bool = False,
) -> bool:
    """Whether a ``DisjointLiteralUnion`` scalar default reloads as something else.

    A scalar arm's rendered wire form is not a declared member, so the only
    honest check is the loader's own: parse the value line the way
    ``read_env_files()`` does and coerce it with the same ``coerce_value()`` the
    field pipeline uses, then compare it with the declaration's resolved default
    (a top-level string default is resolved through the literal-first path first;
    typed collection items stay verbatim). ``field_info`` supplies the matching
    mode (``case_sensitive``), effective arm-aware stripping, and interpolation,
    so the verdict cannot disagree with a real load. A quoted literal default
    has already been verified by its JSON quoting and is skipped.
    """
    union = declared_disjoint_union(field_type)
    if union is None or dotenv_quoted:
        return False
    if collection_item and rendered == "":
        return True
    parsed = _dotenv_roundtrip_value(rendered, interpolate=field_info.interpolate)
    if parsed is None:
        return True
    if not collection_item:
        strip_mode = field_info.strip if field_info.strip is not None else False
        parsed = _strip_external_value(
            parsed,
            union,
            strip_mode,
            case_sensitive=field_info.case_sensitive,
        )
    try:
        loaded = coerce_value("default", parsed, field_type, "DEFAULT", field_info)
        expected = (
            coerce_value("default", value, field_type, "DEFAULT", field_info)
            if isinstance(value, str) and not collection_item
            else value
        )
    except TypeCoercionError:
        return True
    return not _loaded_value_matches(loaded, expected)


def _default_needs_placeholder(
    field_type: TypeForm[Any],
    rendered: str,
    value: object,
    *,
    field_info: FieldInfo,
    collection_item: bool = False,
    dotenv_quoted: bool = False,
) -> bool:
    """Whether a rendered dotenv default would reload as a different value.

    Member identity is checked first for ``Literal``/``Enum`` declarations; a
    ``DisjointLiteralUnion`` value that matches no member is then verified
    against its scalar arm by round-tripping the rendered line through the
    loader's coercion. Plain annotations have neither and always answer False.
    """
    if _member_default_needs_placeholder(
        field_type,
        rendered,
        value,
        collection_item=collection_item,
        dotenv_quoted=dotenv_quoted,
        case_sensitive=field_info.case_sensitive,
    ):
        return True
    return _scalar_default_needs_placeholder(
        field_type,
        rendered,
        value,
        field_info=field_info,
        collection_item=collection_item,
        dotenv_quoted=dotenv_quoted,
    )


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
        or _default_needs_placeholder(
            field_type,
            reloaded,
            value,
            field_info=field_info,
            dotenv_quoted=True,
        )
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


def _format_dotenv_scalar(value: object) -> str | None:
    """Render a scalar in the wire form ``coerce_value`` reads back from a `.env` file.

    Returns ``None`` for any other value so callers fall through to their
    display rendering. A ``date`` is checked after ``datetime`` because a
    ``datetime`` is also a ``date``: the timestamp keeps its full ISO-8601
    spelling, and a calendar date renders as ``YYYY-MM-DD``.
    """
    if isinstance(value, timedelta):
        return _format_timedelta_iso8601(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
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


def _drop_empty_loses_rendered_items(field_info: FieldInfo, rendered_items: list[str]) -> bool:
    """Whether a ``drop_empty`` load would keep fewer items than the default.

    A rendered blank segment (``["a", ""]`` joins to ``"a,"``) reads back as
    a trailing separator, which ``drop_empty`` removes. Emitting that line would
    document a default shorter than the one the class actually declares, so the
    field uses the ``SET_PER_ENVIRONMENT`` placeholder instead. Only the
    rendered text is judged: an item rendered with quotes is blank-free text
    that reloads as its value.
    """
    return field_info.drop_empty and any(not item.strip() for item in rendered_items)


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
    ``timedelta``/``datetime``/``date``/``Decimal``/``UUID``, which applies top-level
    and to collection items and ``dict`` keys and values). ``Path``,
    ``Literal`` ``str``, and ``Literal`` ``bytes`` defaults escape ``${``
    when interpolation is active, and JSON-quote dotenv-significant characters;
    a ``Literal`` default uses the placeholder when its finished rendering
    would not round-trip to the same loaded value.
    """
    # Before-hooks transform generated external values but never declared
    # defaults. Rendering cannot run arbitrary hooks to predict that transform,
    # so no default on a before-hook-bearing field is safely reusable.
    if dotenv and field_info.before_validators:
        return SET_PER_ENVIRONMENT
    if dotenv and _typed_default_shape_mismatch(field_type, value):
        return SET_PER_ENVIRONMENT

    if value is None:
        # render_dotenv turns a None default into an empty value. A declared
        # blank member would capture that line, and a non-Optional collection
        # or tuple either reloads an empty container or fails fixed-tuple arity.
        if (
            dotenv
            and not is_optional_type(field_type)
            and (matches_declared_member(field_type, "") or _is_collection_type(field_type))
        ):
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
        if dotenv and _default_needs_placeholder(
            field_type, rendered, value, field_info=field_info
        ):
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
        if dotenv and isinstance(value, tuple):
            fixed_types = _fixed_tuple_element_types(field_type)
            if fixed_types:
                return SET_PER_ENVIRONMENT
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
        if dotenv and _default_needs_placeholder(field_type, value, value, field_info=field_info):
            return SET_PER_ENVIRONMENT
        if truncate and len(value) > TRUNCATE_THRESHOLD_SHORT:
            return value[: TRUNCATE_THRESHOLD_SHORT - 3] + "..."
        return value

    if isinstance(value, bool):
        rendered = str(value)
        if dotenv and _default_needs_placeholder(
            field_type, rendered, value, field_info=field_info
        ):
            return SET_PER_ENVIRONMENT
        return rendered

    if isinstance(value, (int, float)):
        rendered = str(value)
        if dotenv and _default_needs_placeholder(
            field_type, rendered, value, field_info=field_info
        ):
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
        rendered = _bounded(formatted, truncate)
        if _default_needs_placeholder(field_type, rendered, value, field_info=field_info):
            return SET_PER_ENVIRONMENT
        return rendered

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
        item_types = (item_type,) * len(value)
        if isinstance(value, tuple):
            fixed_types = _fixed_tuple_element_types(field_type)
            if fixed_types is not None:
                if len(fixed_types) == len(value):
                    item_types = fixed_types
                elif dotenv:
                    return SET_PER_ENVIRONMENT
        rendered_items = [
            _render_collection_item(
                item,
                dotenv=dotenv,
                interpolate=field_info.interpolate,
                field_type=item_type,
                field_info=field_info,
                separator=field_info.separator,
            )
            for item, item_type in zip(value, item_types, strict=True)
        ]
        if dotenv and _drop_empty_loses_rendered_items(field_info, rendered_items):
            return SET_PER_ENVIRONMENT
        joined = field_info.separator.join(rendered_items)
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
                field_info=field_info,
                separator=field_info.separator,
            )
            for item in value
        )
        if dotenv and _drop_empty_loses_rendered_items(field_info, items):
            return SET_PER_ENVIRONMENT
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
            f"{_render_collection_item(k, dotenv=dotenv, interpolate=field_info.interpolate, field_type=key_type, field_info=field_info, separator=field_info.separator, is_dict_key=True)}"
            f"={_render_collection_item(v, dotenv=dotenv, interpolate=field_info.interpolate, field_type=value_type, field_info=field_info, separator=field_info.separator)}"
            for k, v in value.items()
        )
        if dotenv and _unquoted_dotenv_value_is_lossy(joined):
            return SET_PER_ENVIRONMENT
        return _bounded(joined, truncate)

    repr_str = repr(value)
    if dotenv and _default_needs_placeholder(field_type, repr_str, value, field_info=field_info):
        return SET_PER_ENVIRONMENT
    if truncate and len(repr_str) > TRUNCATE_THRESHOLD_MEDIUM:
        return repr_str[: TRUNCATE_THRESHOLD_MEDIUM - 3] + "..."
    return repr_str


# Returned by ``_invoke_default_factory`` when the factory raised. Rendering
# maps it to ``SET_PER_ENVIRONMENT``; the exception message never travels
# further because it can embed secret values.
_FACTORY_FAILED = object()


def _invoke_default_factory(factory: collections.abc.Callable[[], Any]) -> object:
    """Invoke a field's ``default_factory`` once, logging a failure by type only."""
    try:
        return factory()
    except Exception as exc:
        logger.warning(
            "default_factory %s raised while rendering an example value "
            "(%s); rendering the '%s' placeholder instead",
            _validator_name(factory),
            type(exc).__name__,
            SET_PER_ENVIRONMENT,
        )
        return _FACTORY_FAILED


def _render_default(
    value: object,
    field_info: FieldInfo,
    field_type: TypeForm[Any],
    truncate: bool,
    *,
    dotenv: bool,
) -> str:
    """Render an already-resolved default value, never crashing generation."""
    try:
        return _render_default_value(value, field_info, field_type, truncate, dotenv=dotenv)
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
    ``timedelta``/``datetime``/``date``/``Decimal``/``UUID`` default renders in the
    wire form ``coerce_value`` reads back (ISO-8601
    duration, ISO-8601 timestamp or calendar date, plain decimal, canonical UUID) —
    top-level and as collection items and ``dict`` keys and values.

    Raises:
        TypeError: If `truncate` is neither a `bool` nor `None`, or `dotenv`
            is not a `bool`. Validated before `default_factory` is invoked.
    """
    _require_optional_bool(truncate, "truncate")
    _require_bool(dotenv, "dotenv")
    if field_info.default is _MISSING and field_info.default_factory is None:
        return "-"

    effective_truncate = (not dotenv) if truncate is None else truncate

    if field_info.default_factory is not None:
        value = _invoke_default_factory(field_info.default_factory)
        if value is _FACTORY_FAILED:
            return SET_PER_ENVIRONMENT
    else:
        value = field_info.default

    return _render_default(value, field_info, field_type, effective_truncate, dotenv=dotenv)


def _own_annotation_names(cls: type[Any]) -> collections.abc.Collection[str]:
    """Return annotation names declared directly on *cls* without evaluating them."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return annotationlib.get_annotations(cls, format=annotationlib.Format.STRING)
    return inspect.get_annotations(cls)


def _declaring_owner(section_cls: type[DotEnvConfig], field_name: str) -> type[Any]:
    """Return the most-derived class in *section_cls*'s MRO that declares *field_name*.

    Subclasses inheriting a field from a shared base resolve to that base class
    so a single declaration's ``default_factory`` runs once across the document,
    while a subclass that overrides the field receives its own identity.
    """
    for cls in section_cls.__mro__:
        fields = cls.__dict__.get("_fields")
        if (
            isinstance(fields, collections.abc.Mapping)
            and field_name in fields
            and field_name in _own_annotation_names(cls)
        ):
            return cls
    return section_cls


def _format_leaf_default(
    spec: FieldSpec,
    field_info: FieldInfo,
    *,
    truncate: bool,
    dotenv: bool,
    factory_cache: collections.abc.MutableMapping[tuple[type, str], object],
) -> str:
    """Render one leaf's default, invoking a declaration's ``default_factory`` at most once.

    *field_info* may carry a reconciled sensitivity override; *spec* keeps the
    declaration identity the cache is keyed by (the declaring owner class plus
    field name) and supplies the section's effective strip policy to the
    round-trip check. Two config roots that nest the same section or inherit
    the same base field therefore share one factory result instead of running
    a nondeterministic factory twice and conflicting over the two values.
    """
    resolved = copy.copy(field_info)
    if resolved.strip is None:
        resolved.strip = spec.strip_strings
    field_info = resolved

    factory = field_info.default_factory
    if factory is None:
        return format_default(field_info, spec.field_type, truncate=truncate, dotenv=dotenv)

    cache_key = (_declaring_owner(spec.section_cls, spec.field_name), spec.field_name)
    if cache_key not in factory_cache:
        factory_cache[cache_key] = _invoke_default_factory(factory)
    value = factory_cache[cache_key]
    if value is _FACTORY_FAILED:
        return SET_PER_ENVIRONMENT

    # Render the cached value as an ordinary default so every masking,
    # quoting, and round-trip rule applies exactly as it does to a literal.
    resolved = copy.copy(field_info)
    resolved.default = value
    resolved.default_factory = None
    return format_default(resolved, spec.field_type, truncate=truncate, dotenv=dotenv)


@dataclass(frozen=True, slots=True)
class _DescribedLeaf:
    """One rendered field together with the declaration it was rendered from.

    ``FieldDescription`` stays the public display shape. Reconciling shared
    environment variables needs the structured declaration too — the expanded
    type, ordered fallback aliases, effective sensitivity, and owning class —
    so `.env.example` generation keeps both ends together.
    """

    spec: FieldSpec
    description: FieldDescription


def _describe_leaf(
    spec: FieldSpec,
    *,
    truncate: bool,
    dotenv: bool,
    include_validators: bool,
    factory_cache: collections.abc.MutableMapping[tuple[type, str], object],
    sensitive: bool | None = None,
) -> FieldDescription:
    """Render one leaf, optionally under reconciled sensitivity.

    ``sensitive`` masks the default, choices, ``Enum`` members, and ``Literal``
    values from birth, so a plain declaration tightened by a sensitive sibling
    never renders its secret material first.
    """
    field_info = spec.field_info
    if sensitive is not None and sensitive != field_info.sensitive:
        field_info = copy.copy(field_info)
        field_info.sensitive = sensitive

    effective_sensitive = is_field_sensitive(
        sensitive=field_info.sensitive, field_type=spec.field_type
    )
    description = field_info.description or "-"
    if truncate and len(description) > TRUNCATE_THRESHOLD_LONG:
        description = description[: TRUNCATE_THRESHOLD_LONG - 3] + "..."

    return FieldDescription(
        env_var=spec.env_var,
        field_name=spec.dotted_name,
        type_name=format_type_name(
            spec.field_type,
            mask_sensitive_values=field_info.sensitive,
            mask_plain_values=effective_sensitive,
            # Preserve the established actionable alias diagnostic when
            # sensitivity comes only from an unresolved declared type.
            _redact_alias_errors=field_info.sensitive,
        ),
        required=spec.required,
        default=_format_leaf_default(
            spec, field_info, truncate=truncate, dotenv=dotenv, factory_cache=factory_cache
        ),
        description=description,
        constraints=format_constraints(
            field_info,
            truncate=truncate,
            field_type=spec.field_type,
            class_strip_strings=spec.strip_strings,
            required_section_activation=spec.required_section_activation,
            include_validators=include_validators,
        ),
        separator=field_info.separator,
        fallback_aliases=spec.env_vars[1:],
        example=field_info.example,
    )


def _describe_class_leaves(
    config_cls: type[DotEnvConfig],
    truncate: bool | None = None,
    *,
    recursive: bool = True,
    dotenv: bool = False,
    include_validators: bool = True,
    factory_cache: collections.abc.MutableMapping[tuple[type, str], object] | None = None,
    redact_alias_env_vars: collections.abc.Container[str] = frozenset(),
) -> tuple[str, str, list[_DescribedLeaf]]:
    """Extract every rendered leaf of *config_cls* with its declaration.

    The single schema extraction behind every renderer, so describe output and
    `.env.example` generation cannot disagree about a field. ``factory_cache``
    is shared across the calls of one ``generate_env_example()`` run, so a
    `default_factory` reached through two config roots is invoked once. When it
    is omitted, each occurrence is evaluated independently for ``describe()``.

    Returns:
        Tuple of (class_name, env_prefix, list of `_DescribedLeaf`)
    """
    effective_truncate = (not dotenv) if truncate is None else truncate
    leaves = [
        _DescribedLeaf(
            spec=spec,
            description=_describe_leaf(
                spec,
                truncate=effective_truncate,
                dotenv=dotenv,
                include_validators=include_validators,
                factory_cache={} if factory_cache is None else factory_cache,
            ),
        )
        for spec in leaf_fields(
            config_cls,
            recursive=recursive,
            include_nested_sections=True,
            redact_alias_env_vars=redact_alias_env_vars,
        )
    ]
    return config_cls.__name__, getattr(config_cls, "env_prefix", ""), leaves


def describe_class(
    config_cls: type[DotEnvConfig],
    truncate: bool | None = None,
    *,
    recursive: bool = True,
    dotenv: bool = False,
    include_validators: bool = True,
) -> tuple[str, str, list[FieldDescription]]:
    """Extract field descriptions from a config class.

    The public display shape of `_describe_class_leaves()`, which also keeps
    each leaf's structured declaration for `.env.example` reconciliation.

    A declared ``Field(example=...)`` is never part of value truncation: it
    stays full in this result and in every renderer, and only the ASCII table
    caps the column it renders into.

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
            `timedelta`/`datetime`/`date`/`Decimal`/`UUID` defaults — top-level and for
            collection items and `dict` keys and values — change shape (see
            `_render_default_value`). `Path`, `Literal` `str`, and `Literal`
            `bytes` defaults escape `${`; other defaults containing it are
            emitted unescaped, so an uncommented line interpolates them on
            reload unless the default is a plain literal `str` — the one kind
            `load()` interpolates too.
        include_validators: Whether `validator=<name>` entries appear in the
            constraints string. `False` hides internal hook names.

    Returns:
        Tuple of (class_name, env_prefix, list of FieldDescription)

    Raises:
        TypeError: If `truncate` is neither a `bool` nor `None`, or
            `recursive`, `dotenv`, or `include_validators` is not a `bool`.
            Validated before any schema walk or `default_factory` call.
    """
    _require_optional_bool(truncate, "truncate")
    _require_bool(recursive, "recursive")
    _require_bool(dotenv, "dotenv")
    _require_bool(include_validators, "include_validators")
    class_name, prefix, leaves = _describe_class_leaves(
        config_cls,
        truncate,
        recursive=recursive,
        dotenv=dotenv,
        include_validators=include_validators,
    )
    return class_name, prefix, [leaf.description for leaf in leaves]
